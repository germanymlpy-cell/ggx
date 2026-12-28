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


class HCaptchaClient:
    def __init__(self, settings: Settings, hsw: HswWorker) -> None:
        self.settings = settings
        self.hsw = hsw
        self._version: str | None = settings.hcaptcha_version.strip() or None
        self._version_fetched_at: float = 0.0
        self._version_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._runtime: dict[str, _Runtime] = {t.sitekey: _Runtime() for t in settings.targets}
        self._proxy_index = 0

    # ── version ──────────────────────────────────────────────────────────
    def get_version(self, force: bool = False) -> str:
        with self._version_lock:
            now = time.time()
            fresh = self._version and (now - self._version_fetched_at) < VERSION_TTL_SECONDS
            if fresh and not force:
                return self._version  # type: ignore[return-value]
            if self.settings.hcaptcha_version.strip() and not force:
                self._version = self.settings.hcaptcha_version.strip()
                self._version_fetched_at = now
                return self._version
            try:
                resp = requests.get(
                    "https://hcaptcha.com/1/api.js?render=explicit",
                    headers={"User-Agent": UA},
                    timeout=10,
                )
                versions = re.findall(r"v1/([A-Za-z0-9]+)/static", resp.text or "")
                if versions:
                    self._version = versions[0]
                    self._version_fetched_at = now
                    return self._version
            except Exception as exc:
                log.warning("could not fetch hCaptcha version: %s", exc)
            if not self._version:
                self._version = FALLBACK_VERSION
            self._version_fetched_at = now
            return self._version

    async def ensure_version(self) -> str:
        return await asyncio.to_thread(self.get_version)

    def cached_version(self) -> str:
        return self._version or ""

    # ── runtime stats ────────────────────────────────────────────────────
    def cooldown_remaining(self, sitekey: str) -> float:
        with self._stats_lock:
            rt = self._runtime.get(sitekey)
            if not rt:
                return 0.0
            return max(0.0, rt.cooldown_until - time.time())

    def runtime_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._stats_lock:
            now = time.time()
            out: dict[str, dict[str, Any]] = {}
            for key, rt in self._runtime.items():
                d = rt.as_dict()
                d["cooldown_remaining"] = round(max(0.0, rt.cooldown_until - now), 1)
                out[key] = d
            return out

    def _mark(self, target: TargetSpec, result: FetchResult) -> None:
        now = time.time()
        with self._stats_lock:
            rt = self._runtime.setdefault(target.sitekey, _Runtime())
            rt.attempts += 1
            if result.status == "challenge":
                rt.challenges += 1
                rt.last_success_at = now
                rt.consecutive_rate_limits = 0
                rt.cooldown_until = 0.0
            elif result.status == "autopass":
                rt.autopass += 1
                rt.last_success_at = now
                rt.consecutive_rate_limits = 0
                rt.cooldown_until = 0.0
            elif result.status == "no_challenge":
                rt.no_challenge += 1
                rt.consecutive_rate_limits = 0
                rt.cooldown_until = 0.0
            elif result.status == "rate_limited":
                rt.rate_limited += 1
                rt.consecutive_rate_limits += 1
                delay = min(180.0, 15.0 * (2 ** (rt.consecutive_rate_limits - 1))) + random.uniform(0, 4)
                rt.cooldown_until = now + delay
                rt.last_error = result.error or "HTTP 429"
                rt.last_error_at = now
                log.warning("rate limited on %s (%s); cooling down %.0fs", target.sitekey, target.host, delay)
            else:
                rt.errors += 1
                rt.last_error = result.error or result.status
                rt.last_error_at = now
                # Small penalty so a dead host does not spin the loop.
                if result.http_status and result.http_status >= 500:
                    rt.consecutive_rate_limits = max(rt.consecutive_rate_limits, 1)
                    rt.cooldown_until = max(rt.cooldown_until, now + 5.0)

    def _next_proxy(self) -> str | None:
        proxies = self.settings.proxy_urls
        if not proxies:
            return None
        with self._stats_lock:
            self._proxy_index = (self._proxy_index + 1) % len(proxies)
            return proxies[self._proxy_index]

    def _new_session(self, proxy: str | None) -> tls_client.Session:
        session = tls_client.Session(client_identifier="chrome_131", random_tls_extension_order=True)
        pd = _proxy_dict(proxy)
        if pd:
            session.proxies = pd
        return session

    # ── sync fetch (called in a thread via fetch_async) ──────────────────
    def fetch(self, target: TargetSpec) -> FetchResult:
        t0 = time.time()
        result: FetchResult
        proxy: str | None = None
        try:
            proxy = self._next_proxy()
            result = self._fetch_inner(target, proxy)
        except Exception as exc:
            log.debug("fetch error for %s: %r", target.sitekey, exc)
            result = FetchResult(status="error", error=f"{type(exc).__name__}: {exc}", proxy=proxy)
        result.elapsed = round(time.time() - t0, 3)
        if result.proxy is None:
            result.proxy = proxy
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
