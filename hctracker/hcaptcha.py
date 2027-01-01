"""Async-friendly hCaptcha HTTP flow using tls_client + the HSW worker.

Flow per challenge:
  1. GET  api2.hcaptcha.com/checksiteconfig  -> {features, c:{type:"hsw", req:<JWT>}}
  2. Solve HSW JWT with the persistent Playwright worker
  3. POST api.hcaptcha.com/getcaptcha/<sitekey> with motionData, n, c
  4. If hCaptcha replies success:false + new c.req -> solve again and retry once
  5. Auto-pass responses (pass / generated_pass_UUID) are returned as "autopass"
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests
import tls_client

from .config import Settings, TargetSpec
from .hsw_worker import HswWorker
from .models import Challenge, FetchResult, build_challenge
from .motion import SEC_CH_UA, UA, generate_motion_data
from .normalize import is_allowed_type
from .proxies import is_sticky_proxy, proxy_host_key, proxy_ttl_seconds, refresh_sticky_proxy
from .terminal import emit_terminal

log = logging.getLogger("hctracker.hcaptcha")

# Fallback only; the live value is fetched from https://hcaptcha.com/1/api.js
# and cached. Can be pinned with HCAPTCHA_VERSION.
FALLBACK_VERSION = "e1bb21152518b434fb80779c3a38262d90abcbeb"
VERSION_TTL_SECONDS = 3 * 3600


def _headers(content_type: str = "application/json; charset=utf-8") -> dict[str, str]:
    return {
        "Host": "hcaptcha.com",
        "Connection": "keep-alive",
        "sec-ch-ua": SEC_CH_UA,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "User-Agent": UA,
        "Accept": "application/json",
        "Content-Type": content_type,
        "Origin": "https://newassets.hcaptcha.com",
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Referer": "https://newassets.hcaptcha.com/",
        "Accept-Language": "en-US,en;q=0.9",
    }


def _proxy_dict(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    raw = proxy.strip()
    if not raw:
        return None
    if "://" in raw:
        url = raw
    else:
        scheme = "socks5" if "socks" in raw.lower() else "http"
        url = f"{scheme}://{raw}"
    return {"http": url, "https": url}


@dataclass
class _Runtime:
    attempts: int = 0
    challenges: int = 0
    autopass: int = 0
    no_challenge: int = 0
    rate_limited: int = 0
    errors: int = 0
    last_error: str | None = None
    last_error_at: float | None = None
    last_success_at: float | None = None
    cooldown_until: float = 0.0
    consecutive_rate_limits: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "challenges": self.challenges,
            "autopass": self.autopass,
            "no_challenge": self.no_challenge,
            "rate_limited": self.rate_limited,
            "errors": self.errors,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
            "last_success_at": self.last_success_at,
            "cooldown_until": self.cooldown_until,
            "consecutive_rate_limits": self.consecutive_rate_limits,
        }


class _SharedState:
    """Version cache, cooldown/runtime stats and proxy cursor shared by clones.

    Parallel fetch workers are lightweight `HCaptchaClient` clones that share
    this state, so a 429 cooldown set by one worker immediately pauses the
    target for every other worker and proxy rotation is deterministic across
    the whole process.
    """

    def __init__(self, settings: Settings) -> None:
        self.version: str | None = settings.hcaptcha_version.strip() or None
        self.version_fetched_at: float = 0.0
        self.version_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.runtime: dict[str, _Runtime] = {t.sitekey: _Runtime() for t in settings.targets}
        self.proxy_index = 0
        # Mutable proxy list so sticky sessions expiring on TTL or errors can
        # rotate cleanly in place. Never expose URLs/credentials in logs/status.
        self.proxies: list[str] = list(settings.proxy_urls)
        self.proxy_index_by_url: dict[str, int] = {}
        now = time.time()
        self.proxy_minted_at: dict[int, float] = {}
        self.host_counts: dict[str, int] = {}
        for idx, url in enumerate(self.proxies):
            self.proxy_index_by_url.setdefault(url, idx)
            self.proxy_minted_at[idx] = now
            hk = proxy_host_key(url)
            if hk:
                self.host_counts[hk] = self.host_counts.get(hk, 0) + 1
        self.proxy_cooldown: dict[int, float] = {}
        self.proxy_failures: dict[int, int] = {}
        self.proxy_successes: dict[int, int] = {}
        self.host_failures: dict[str, int] = {}
        self.host_cooldown: dict[str, float] = {}
        # Next allowed request start per sitekey so parallel workers space
        # requests to the same target while different targets run in parallel.
        self.target_next: dict[str, float] = {}


class HCaptchaClient:
    def __init__(self, settings: Settings, hsw: HswWorker, shared: _SharedState | None = None) -> None:
        self.settings = settings
        self.hsw = hsw
        self._shared = shared or _SharedState(settings)

    def clone(self) -> "HCaptchaClient":
        """Lightweight extra fetch worker sharing version cache/stats/cooldowns."""
        return HCaptchaClient(self.settings, self.hsw, shared=self._shared)

    # ── version ──────────────────────────────────────────────────────────
    def get_version(self, force: bool = False) -> str:
        shared = self._shared
        with shared.version_lock:
            now = time.time()
            fresh = shared.version and (now - shared.version_fetched_at) < VERSION_TTL_SECONDS
            if fresh and not force:
                return shared.version  # type: ignore[return-value]
            if self.settings.hcaptcha_version.strip() and not force:
                shared.version = self.settings.hcaptcha_version.strip()
                shared.version_fetched_at = now
                return shared.version
            try:
                resp = requests.get(
                    "https://hcaptcha.com/1/api.js?render=explicit",
                    headers={"User-Agent": UA},
                    timeout=10,
                )
                versions = re.findall(r"v1/([A-Za-z0-9]+)/static", resp.text or "")
                if versions:
                    shared.version = versions[0]
                    shared.version_fetched_at = now
                    emit_terminal("system", "API", f"hCaptcha version {shared.version[:12]}")
                    return shared.version
            except Exception as exc:
                log.warning("could not fetch hCaptcha version: %s", exc)
            if not shared.version:
                shared.version = FALLBACK_VERSION
            shared.version_fetched_at = now
            return shared.version

    async def ensure_version(self) -> str:
        return await asyncio.to_thread(self.get_version)

    def cached_version(self) -> str:
        return self._shared.version or ""

    # ── runtime stats ────────────────────────────────────────────────────
    def cooldown_remaining(self, sitekey: str) -> float:
        with self._shared.stats_lock:
            rt = self._shared.runtime.get(sitekey)
            if not rt:
                return 0.0
            return max(0.0, rt.cooldown_until - time.time())

    def runtime_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._shared.stats_lock:
            now = time.time()
            out: dict[str, dict[str, Any]] = {}
            for key, rt in self._shared.runtime.items():
                d = rt.as_dict()
                d["cooldown_remaining"] = round(max(0.0, rt.cooldown_until - now), 1)
                out[key] = d
            return out

    def _mark(self, target: TargetSpec, result: FetchResult) -> None:
        now = time.time()
        with self._shared.stats_lock:
            rt = self._shared.runtime.setdefault(target.sitekey, _Runtime())
            rt.attempts += 1
            if result.status == "challenge":
                rt.challenges += 1
                rt.last_success_at = now
                rt.consecutive_rate_limits = 0
                rt.cooldown_until = 0.0
                rt.last_error = None
            elif result.status == "autopass":
                rt.autopass += 1
                rt.last_success_at = now
                rt.consecutive_rate_limits = 0
                rt.cooldown_until = 0.0
                rt.last_error = None
            elif result.status == "no_challenge":
                rt.no_challenge += 1
                rt.consecutive_rate_limits = 0
                rt.cooldown_until = 0.0
                rt.last_error = None
            elif result.status == "rate_limited":
                rt.rate_limited += 1
                rt.consecutive_rate_limits += 1
                delay = min(180.0, 15.0 * (2 ** (rt.consecutive_rate_limits - 1))) + random.uniform(0, 4)
                rt.cooldown_until = now + delay
                rt.last_error = result.error or "HTTP 429"
                rt.last_error_at = now
                log.warning("rate limited on %s (%s); cooling down %.0fs", target.sitekey, target.host, delay)
                emit_terminal("error", "429", f"{target.label or target.host} ({target.host}) 429 cooldown {delay:.0f}s")
            else:
                rt.errors += 1
                rt.last_error = result.error or result.status
                rt.last_error_at = now
                emit_terminal("error", "ERR", f"{target.label or target.host}: {rt.last_error[:110]}")
                # Small penalty so a dead host does not spin the loop.
                if result.http_status and result.http_status >= 500:
                    rt.consecutive_rate_limits = max(rt.consecutive_rate_limits, 1)
                    rt.cooldown_until = max(rt.cooldown_until, now + 5.0)

    def _rotate_sticky_slot_locked(self, shared: _SharedState, idx: int, now: float) -> str:
        """Mint a fresh sticky session token for slot `idx` if applicable."""
        old_url = shared.proxies[idx]
        new_url = refresh_sticky_proxy(old_url)
        if new_url != old_url:
            shared.proxy_index_by_url.pop(old_url, None)
            shared.proxies[idx] = new_url
            shared.proxy_index_by_url[new_url] = idx
        shared.proxy_minted_at[idx] = now
        return new_url

    def _next_proxy(self) -> str | None:
        shared = self._shared
        proxies = shared.proxies
        if not proxies:
            return None
        now = time.time()
        with shared.stats_lock:
            n = len(proxies)
            start = shared.proxy_index
            fallback_idx: int | None = None
            fallback_until: float | None = None
            # Start after the previous index (round-robin) and skip any proxy
            # (or provider host) currently in cooldown.
            for step in range(1, n + 1):
                idx = (start + step) % n
                url = proxies[idx]
                hkey = proxy_host_key(url)
                until = max(
                    shared.proxy_cooldown.get(idx, 0.0),
                    shared.host_cooldown.get(hkey, 0.0) if hkey else 0.0,
                )
                if until <= now:
                    ttl = proxy_ttl_seconds(url)
                    if ttl is not None and (now - shared.proxy_minted_at.get(idx, now)) >= ttl * 0.8:
                        url = self._rotate_sticky_slot_locked(shared, idx, now)
                    shared.proxy_index = idx
                    return url
                if fallback_until is None or until < fallback_until:
                    fallback_until = until
                    fallback_idx = idx
            # Every proxy is cooling down: use the one that recovers soonest.
            assert fallback_idx is not None
            url = proxies[fallback_idx]
            ttl = proxy_ttl_seconds(url)
            if ttl is not None and (now - shared.proxy_minted_at.get(fallback_idx, now)) >= ttl * 0.8:
                url = self._rotate_sticky_slot_locked(shared, fallback_idx, now)
            shared.proxy_index = fallback_idx
            log.debug(
                "all %d proxy(ies) cooling down; using #%d (ready in %.0fs)",
                n, fallback_idx + 1, max(0.0, (fallback_until or now) - now),
            )
            return url

    def _mark_proxy(
        self, proxy: str | None, result: FetchResult | None, *, network_error: bool = False
    ) -> None:
        """Update per-proxy health/cooldown without logging proxy credentials."""
        if not proxy:
            return
        shared = self._shared
        status = result.status if result is not None else "error"
        failed = (
            network_error
            or status == "rate_limited"
            or status in ("config_failed", "http_error", "bad_json")
        )
        now = time.time()
        with shared.stats_lock:
            idx = shared.proxy_index_by_url.get(proxy)
            if idx is None:
                return
            hkey = proxy_host_key(proxy)
            total_proxies = len(shared.proxies)
            if failed:
                fails = shared.proxy_failures.get(idx, 0) + 1
                shared.proxy_failures[idx] = fails
                base = max(1, int(self.settings.proxy_cooldown_seconds))
                cap = max(base, int(self.settings.proxy_max_cooldown_seconds))
                delay = min(cap, base * (2 ** (fails - 1)))
                shared.proxy_cooldown[idx] = now + delay
                if is_sticky_proxy(proxy):
                    self._rotate_sticky_slot_locked(shared, idx, now)

                reason = "network error" if network_error else status
                if status == "http_error" and result is not None and result.http_status:
                    reason = f"HTTP {result.http_status}"
                log.info(
                    "proxy #%d of %d cooling down %.0fs after %s (fail streak %d)",
                    idx + 1, total_proxies, delay, reason, fails,
                )
                emit_terminal(
                    "error",
                    "NET",
                    f"Proxy #{idx + 1}/{total_proxies} cooling {delay:.0f}s ({reason})",
                )

                # If an entire proxy provider host fails repeatedly across entries,
                # cool down the host temporarily so healthy providers handle traffic.
                if hkey and (network_error or status in ("config_failed", "http_error")):
                    hf = shared.host_failures.get(hkey, 0) + 1
                    shared.host_failures[hkey] = hf
                    multi_host = len(shared.host_counts) > 1
                    if hf >= 5 and (multi_host or shared.host_counts.get(hkey, 1) > 1):
                        h_delay = min(cap, base * (2 ** max(0, (hf // 5) - 1)))
                        prev_until = shared.host_cooldown.get(hkey, 0.0)
                        shared.host_cooldown[hkey] = now + h_delay
                        if prev_until <= now:
                            log.warning(
                                "proxy provider %s cooling down %.0fs after %d consecutive errors",
                                hkey, h_delay, hf,
                            )
                            emit_terminal(
                                "error",
                                "NET",
                                f"Provider {hkey} cooling {h_delay:.0f}s ({hf} consecutive errors)",
                            )
            elif status in ("challenge", "autopass", "no_challenge"):
                shared.proxy_failures.pop(idx, None)
                shared.proxy_cooldown.pop(idx, None)
                shared.proxy_successes[idx] = shared.proxy_successes.get(idx, 0) + 1
                if hkey:
                    shared.host_failures.pop(hkey, None)
                    shared.host_cooldown.pop(hkey, None)
            # Other statuses (e.g. HSW solve errors) neither penalise nor reset a proxy.

    def proxy_snapshot(self) -> dict[str, Any]:
        """Secret-free proxy pool health summary for /status and the dashboard."""
        shared = self._shared
        n = len(shared.proxies)
        now = time.time()
        with shared.stats_lock:
            cooling = 0
            soonest = 0.0
            for idx in range(n):
                url = shared.proxies[idx]
                hkey = proxy_host_key(url)
                until = max(
                    shared.proxy_cooldown.get(idx, 0.0),
                    shared.host_cooldown.get(hkey, 0.0) if hkey else 0.0,
                )
                if until > now:
                    cooling += 1
                    rem = until - now
                    if soonest == 0.0 or rem < soonest:
                        soonest = rem
            return {
                "total": n,
                "cooling_down": cooling,
                "soonest_ready_seconds": round(soonest, 1),
                "failures": sum(shared.proxy_failures.values()),
                "successes": sum(shared.proxy_successes.values()),
                "providers": len(shared.host_counts),
            }

    def _pace_target(self, target: TargetSpec) -> None:
        """Reserve the next request slot for a target (shared by all clones).

        Parallel workers can fetch different sitekeys at the same time, but
        requests to the *same* sitekey are spaced by
        HCAPTCHA_MIN_DELAY..HCAPTCHA_MAX_DELAY, so concurrency does not
        multiply the per-target request rate.
        """
        lo = max(0.0, self.settings.hcaptcha_min_delay)
        hi = max(lo, self.settings.hcaptcha_max_delay)
        if hi <= 0:
            return
        shared = self._shared
        while True:
            now = time.time()
            with shared.stats_lock:
                nxt = shared.target_next.get(target.sitekey, 0.0)
                if nxt <= now:
                    shared.target_next[target.sitekey] = now + random.uniform(lo, hi)
                    return
                wait = nxt - now
            time.sleep(min(max(wait, 0.005), 0.5))

    def _new_session(self, proxy: str | None) -> tls_client.Session:
        session = tls_client.Session(client_identifier="chrome_131", random_tls_extension_order=True)
        session.timeout_seconds = max(5, int(round(self.settings.hcaptcha_timeout)))
        pd = _proxy_dict(proxy)
        if pd:
            session.proxies = pd
        return session

    # ── sync fetch (called in a thread via fetch_async) ──────────────────
    def fetch(self, target: TargetSpec) -> FetchResult:
        t0 = time.time()
        result: FetchResult = FetchResult(status="error", error="no attempt made")
        max_tries = 2 if len(self.settings.proxy_urls) >= 2 else 1
        for attempt in range(max_tries):
            proxy: str | None = None
            network_error = False
            if attempt == 0:
                self._pace_target(target)
            try:
                proxy = self._next_proxy()
                result = self._fetch_inner(target, proxy)
            except Exception as exc:
                network_error = True
                log.debug("fetch error for %s: %r", target.sitekey, exc)
                result = FetchResult(status="error", error=f"{type(exc).__name__}: {exc}", proxy=proxy)
            if result.proxy is None:
                result.proxy = proxy
            self._mark_proxy(proxy, result, network_error=network_error)
            transient = network_error or result.status in ("config_failed", "http_error", "bad_json")
            if not transient or attempt + 1 >= max_tries:
                break
            log.debug("retrying %s after %s", target.sitekey, result.error or result.status)
            pidx = self._shared.proxy_index_by_url.get(proxy) if proxy else None
            p_lbl = f"proxy #{pidx + 1}" if pidx is not None else "connection"
            emit_terminal(
                "error",
                "NET",
                f"{target.label or target.host} {p_lbl} dropped ({(result.error or result.status)[:60]}) -> retry",
            )
        result.elapsed = round(time.time() - t0, 3)
        self._mark(target, result)
        return result

    async def fetch_async(self, target: TargetSpec) -> FetchResult:
        return await asyncio.to_thread(self.fetch, target)

    def _fetch_inner(self, target: TargetSpec, proxy: str | None) -> FetchResult:
        version = self.get_version()
        session = self._new_session(proxy)
        try:
            # 1. checksiteconfig
            cfg_url = (
                f"https://api2.hcaptcha.com/checksiteconfig?v={version}"
                f"&host={target.host}&sitekey={target.sitekey}&sc=1&swa=1&spst=1"
            )
            resp = session.get(cfg_url, headers=_headers())
            if resp.status_code == 429:
                return FetchResult(status="rate_limited", error="checksiteconfig HTTP 429", http_status=429, proxy=proxy)
            if resp.status_code != 200:
                return FetchResult(
                    status="config_failed",
                    error=f"checksiteconfig HTTP {resp.status_code}",
                    http_status=resp.status_code,
                    proxy=proxy,
                )
            try:
                siteconfig = resp.json()
            except Exception:
                return FetchResult(status="config_failed", error="checksiteconfig returned non-JSON", http_status=resp.status_code)
            if not isinstance(siteconfig, dict):
                return FetchResult(status="config_failed", error="checksiteconfig returned unexpected payload")
            c_data = siteconfig.get("c")
            if not isinstance(c_data, dict) or not c_data.get("req"):
                return FetchResult(status="config_failed", error="checksiteconfig missing c.req", http_status=resp.status_code)

            # 2. HSW solve
            try:
                hsw_token = self.hsw.solve(str(c_data["req"]), timeout=min(30.0, self.settings.hcaptcha_timeout + 5))
            except Exception as exc:
                return FetchResult(status="error", error=f"HSW solve failed: {exc}", proxy=proxy)

            # 3. getcaptcha
            body = self._build_body(version, target, c_data, hsw_token)
            data, post = self._post_captcha(session, target, body)
            if post is not None:
                return post

            # 4. preflight retry once with a fresh HSW token + fresh motion
            if isinstance(data, dict) and data.get("success") is False:
                new_c = data.get("c")
                if isinstance(new_c, dict) and new_c.get("req"):
                    try:
                        hsw_token2 = self.hsw.solve(str(new_c["req"]), timeout=min(30.0, self.settings.hcaptcha_timeout + 5))
                    except Exception as exc:
                        return FetchResult(status="error", error=f"preflight HSW solve failed: {exc}", proxy=proxy)
                    body = self._build_body(version, target, new_c, hsw_token2)
                    data, post = self._post_captcha(session, target, body)
                    if post is not None:
                        return post
                    if isinstance(data, dict) and data.get("success") is False:
                        return FetchResult(
                            status="preflight_failed",
                            error=str(data.get("error-codes") or data.get("pass") or "preflight rejected")[:200],
                            proxy=proxy,
                        )
                else:
                    return FetchResult(
                        status="preflight_failed",
                        error=str(data.get("error-codes") or "challenge rejected")[:200],
                        proxy=proxy,
                    )

            if not isinstance(data, dict):
                return FetchResult(status="error", error="getcaptcha returned unexpected payload", proxy=proxy)

            # 5. auto-pass
            if data.get("pass") or data.get("generated_pass_UUID"):
                return FetchResult(status="autopass", proxy=proxy)

            challenge = build_challenge(data, target, fetched_at=time.time())
            if challenge is None:
                return FetchResult(status="no_challenge", proxy=proxy)
            return FetchResult(status="challenge", challenge=challenge, proxy=proxy)
        finally:
            try:
                session.close()
            except Exception:
                pass

    def _build_body(self, version: str, target: TargetSpec, c_data: dict[str, Any], hsw_token: str) -> dict[str, str]:
        motion = generate_motion_data(target.host)
        return {
            "v": version,
            "sitekey": target.sitekey,
            "host": target.host,
            "hl": "en-US",
            "motionData": json.dumps(motion, separators=(",", ":")),
            "n": hsw_token,
            "c": json.dumps(c_data, separators=(",", ":")),
        }

    def _post_captcha(
        self, session: tls_client.Session, target: TargetSpec, body: dict[str, str]
    ) -> tuple[dict[str, Any] | None, FetchResult | None]:
        resp = session.post(
            f"https://api.hcaptcha.com/getcaptcha/{target.sitekey}",
            data=body,
            headers=_headers("application/x-www-form-urlencoded"),
        )
        if resp.status_code == 429:
            return None, FetchResult(status="rate_limited", error="getcaptcha HTTP 429", http_status=429)
        if resp.status_code != 200:
            return None, FetchResult(
                status="http_error",
                error=f"getcaptcha HTTP {resp.status_code}",
                http_status=resp.status_code,
            )
        try:
            data = resp.json()
        except Exception:
            return None, FetchResult(status="bad_json", error="getcaptcha returned non-JSON", http_status=200)
        if not isinstance(data, dict):
            return None, FetchResult(status="bad_json", error="getcaptcha returned unexpected JSON", http_status=200)
        if data.get("success") is False and data.get("c") is None:
            # Could be doc-type challenge / rejected without preflight info.
            return data, None
        return data, None


# Re-exported for convenience in tests / CLI.
is_allowed = is_allowed_type
