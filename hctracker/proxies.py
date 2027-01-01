"""Proxy parsing, provider interleaving, and automatic sticky-session generation."""

from __future__ import annotations

import random
import re
import string
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

_ALNUM = string.ascii_lowercase + string.digits

# Supported sticky-session username conventions:
#   LegionProxy: <base>_session-<id>_sesstime-<minutes>
#   FunProxies:  <base>-s-<id>-ttl-<seconds>
_LEGION_STICKY_RE = re.compile(r"^(?P<base>.+?)_session-[A-Za-z0-9]+(?:_sesstime-(?P<mins>\d+))?$")
_FUN_STICKY_RE = re.compile(r"^(?P<base>.+?)-s-[A-Za-z0-9]+(?:-ttl-(?P<secs>\d+))?$")

DEFAULT_FUN_TTL_SECONDS = 600
DEFAULT_LEGION_MINUTES = 1440


def _rand_id(length: int = 8) -> str:
    return "".join(random.choices(_ALNUM, k=length))


def proxy_host_key(url: str) -> str:
    """Return a secret-free `host:port` identifier for grouping/cooldowns."""
    try:
        parsed = urlsplit(str(url or "").strip())
        host = (parsed.hostname or "").lower()
        port = str(parsed.port or "")
        return f"{host}:{port}" if port else host
    except Exception:
        return ""


def proxy_ttl_seconds(url: str) -> float | None:
    """Return sticky session lifetime in seconds when recognizable, else None."""
    try:
        parsed = urlsplit(str(url or "").strip())
        user = unquote(parsed.username or "")
    except Exception:
        return None
    if not user:
        return None
    m_fun = _FUN_STICKY_RE.match(user)
    if m_fun:
        secs = int(m_fun.group("secs") or DEFAULT_FUN_TTL_SECONDS)
        return float(max(30, secs))
    m_leg = _LEGION_STICKY_RE.match(user)
    if m_leg:
        mins = int(m_leg.group("mins") or DEFAULT_LEGION_MINUTES)
        return float(max(60, mins * 60))
    return None


def is_sticky_proxy(url: str) -> bool:
    return proxy_ttl_seconds(url) is not None


def _rebuild_with_user(parsed: Any, new_user: str) -> str:
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc_host = f"{host}:{parsed.port}" if parsed.port else host
    u_enc = quote(new_user, safe="-_")
    if parsed.password is not None:
        p_enc = quote(unquote(parsed.password), safe="")
        auth = f"{u_enc}:{p_enc}"
    else:
        auth = u_enc
    return urlunsplit((parsed.scheme, f"{auth}@{netloc_host}", parsed.path or "", parsed.query or "", ""))


def _sticky_base_key(url: str) -> tuple[str, str, str] | None:
    """Identify `(provider, base_user, host_key)` for mintable rotating or sticky URLs."""
    try:
        parsed = urlsplit(str(url or "").strip())
    except Exception:
        return None
    if not parsed.hostname or not parsed.username:
        return None
    user = unquote(parsed.username)
    hkey = proxy_host_key(url)
    m_fun = _FUN_STICKY_RE.match(user)
    if m_fun:
        return ("fun", m_fun.group("base"), hkey)
    m_leg = _LEGION_STICKY_RE.match(user)
    if m_leg:
        return ("legion", m_leg.group("base"), hkey)
    host_l = (parsed.hostname or "").lower()
    if "funproxies" in user.lower() or hkey == "5.230.154.177:7070":
        return ("fun", user, hkey)
    if "legionproxy" in host_l:
        return ("legion", user, hkey)
    return None


def mint_sticky_proxy(url: str) -> str | None:
    """Generate a fresh sticky-session proxy URL from a sticky or rotating URL."""
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except Exception:
        return None
    if not parsed.hostname or not parsed.username:
        return None
    user = unquote(parsed.username)

    m_fun = _FUN_STICKY_RE.match(user)
    if m_fun:
        ttl = int(m_fun.group("secs") or DEFAULT_FUN_TTL_SECONDS)
        new_user = f"{m_fun.group('base')}-s-{_rand_id(8)}-ttl-{ttl}"
        return _rebuild_with_user(parsed, new_user)

    m_leg = _LEGION_STICKY_RE.match(user)
    if m_leg:
        mins = int(m_leg.group("mins") or DEFAULT_LEGION_MINUTES)
        new_user = f"{m_leg.group('base')}_session-{_rand_id(10)}_sesstime-{mins}"
        return _rebuild_with_user(parsed, new_user)

    spec = _sticky_base_key(raw)
    if spec is None:
        return None
    provider, base, _ = spec
    if provider == "fun":
        new_user = f"{base}-s-{_rand_id(8)}-ttl-{DEFAULT_FUN_TTL_SECONDS}"
        return _rebuild_with_user(parsed, new_user)
    if provider == "legion":
        new_user = f"{base}_session-{_rand_id(10)}_sesstime-{DEFAULT_LEGION_MINUTES}"
        return _rebuild_with_user(parsed, new_user)
    return None


def refresh_sticky_proxy(url: str) -> str:
    """Replace an existing sticky session token with a fresh one; pass rotating URLs through."""
    if not is_sticky_proxy(url):
        return url
    return mint_sticky_proxy(url) or url


def interleave_proxies(urls: list[str]) -> list[str]:
    """Interleave proxy URLs fairly across distinct `host:port` providers."""
    if len(urls) <= 1:
        return list(urls)
    buckets: dict[str, list[str]] = {}
    order: list[str] = []
    for url in urls:
        key = proxy_host_key(url) or url
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(url)
    if len(order) <= 1:
        return list(urls)
    out: list[str] = []
    idx = 0
    while True:
        added = False
        for key in order:
            bucket = buckets[key]
            if idx < len(bucket):
                out.append(bucket[idx])
                added = True
        if not added:
            break
        idx += 1
    return out


def expand_proxy_pool(urls: list[str], *, auto_sticky_count: int = 25) -> list[str]:
    """Deduplicate proxies, top up sparse rotating bases with sticky sessions, and interleave hosts."""
    seen: set[str] = set()
    clean: list[str] = []
    for item in urls:
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            clean.append(val)

    if auto_sticky_count > 0:
        sticky_counts: dict[tuple[str, str, str], int] = {}
        rotating_bases: list[tuple[tuple[str, str, str], str]] = []
        for u in clean:
            spec = _sticky_base_key(u)
            if spec is None:
                continue
            if is_sticky_proxy(u):
                sticky_counts[spec] = sticky_counts.get(spec, 0) + 1
            else:
                rotating_bases.append((spec, u))

        for spec, rot_url in rotating_bases:
            have = sticky_counts.get(spec, 0)
            need = max(0, auto_sticky_count - have)
            for _ in range(need):
                gen = mint_sticky_proxy(rot_url)
                if gen and gen not in seen:
                    seen.add(gen)
                    clean.append(gen)

    return interleave_proxies(clean)
