"""In-memory, secret-safe live terminal log feed for `/terminal` and `/api/terminal`."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import threading
import time
from typing import Any

from .normalize import type_short

TERMINAL_FILTERS = ("all", "questions", "tracker", "collect", "review", "errors")

_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@\"']+@)([^\s\"']*)")
_USERPASS_HOST_RE = re.compile(r"\b([A-Za-z0-9._-]+:[A-Za-z0-9._~!$&'()*+,;=-]+)@([A-Za-z0-9.-]+:\d+)")
_SOCKS_URL_RE = re.compile(r"socks[45]h?://[^\s\"']+")
_WS_RE = re.compile(r"\s+")

_KIND_TO_FILTERS: dict[str, tuple[str, ...]] = {
    "tracker_q": ("all", "questions", "tracker"),
    "collect_q": ("all", "questions", "collect"),
    "review_q": ("all", "questions", "review"),
    "tracker": ("all", "tracker"),
    "collect": ("all", "collect"),
    "review": ("all", "review"),
    "error": ("all", "errors"),
    "system": ("all",),
}


def sanitize_terminal_text(text: Any, *, max_len: int = 180) -> str:
    """Normalize whitespace and strip any credentials or raw proxy URLs."""
    s = _WS_RE.sub(" ", str(text if text is not None else "")).strip()
    if not s:
        return ""
    s = _URL_CREDS_RE.sub("[proxy]", s)
    s = _USERPASS_HOST_RE.sub(r"***@\2", s)
    s = _SOCKS_URL_RE.sub("[proxy]", s)
    if len(s) > max_len:
        return s[: max(0, max_len - 1)] + "…"
    return s


def _short_kind(request_type: str, is_video: bool) -> str:
    short = type_short(request_type or "", is_video)
    if short == "drag & drop":
        return "drag"
    if short == "video":
        return "video"
    if short == "area select":
        return "area"
    if request_type == "image_label_binary":
        return "bin"
    return (request_type or "other")[:5]


def normalize_filter(name: str | None) -> str:
    val = str(name or "all").strip().lower()
    return val if val in TERMINAL_FILTERS else "all"


@dataclass
class TerminalEntry:
    seq: int
    ts: float
    kind: str
    tag: str
    message: str
    count: int = 1

    def matches(self, filter_name: str) -> bool:
        fname = normalize_filter(filter_name)
        return fname in _KIND_TO_FILTERS.get(self.kind, ("all",))

    def format_line(self) -> str:
        stamp = datetime.fromtimestamp(self.ts, tz=timezone.utc).strftime("%H:%M:%S")
        tag = f"{self.tag[:4].upper():<4}"
        suffix = f" (×{self.count})" if self.count > 1 else ""
        return f"{stamp} [{tag}] {self.message}{suffix}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "time_utc": datetime.fromtimestamp(self.ts, tz=timezone.utc).strftime("%H:%M:%S"),
            "kind": self.kind,
            "tag": self.tag,
            "message": self.message,
            "count": self.count,
            "line": self.format_line(),
        }


class TerminalFeed:
    """Thread-safe bounded activity feed with instant async waiter notifications."""

    def __init__(self, max_entries: int = 300) -> None:
        self.max_entries = max(20, int(max_entries))
        self._lock = threading.Lock()
        self._entries: deque[TerminalEntry] = deque(maxlen=self.max_entries)
        self._seq: int = 0
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    def _notify_waiters_locked(self) -> None:
        stale: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        for loop, ev in self._waiters:
            if loop.is_closed():
                stale.append((loop, ev))
                continue
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                stale.append((loop, ev))
        for item in stale:
            self._waiters.discard(item)

    def emit(
        self,
        kind: str,
        tag: str,
        message: str,
        *,
        collapse: bool = True,
    ) -> TerminalEntry:
        clean = sanitize_terminal_text(message)
        if not clean:
            clean = "-"
        now = time.time()
        clean_tag = str(tag or "LOG").strip().upper()[:4] or "LOG"
        with self._lock:
            self._seq += 1
            seq = self._seq
            if collapse and self._entries:
                prev = self._entries[-1]
                if prev.kind == kind and prev.tag == clean_tag and prev.message == clean:
                    prev.count += 1
                    prev.ts = now
                    prev.seq = seq
                    self._notify_waiters_locked()
                    return prev
            entry = TerminalEntry(
                seq=seq,
                ts=now,
                kind=kind,
                tag=clean_tag,
                message=clean,
                count=1,
            )
            self._entries.append(entry)
            self._notify_waiters_locked()
            return entry

    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def clear(self) -> int:
        with self._lock:
            self._entries.clear()
            self._seq += 1
            self._notify_waiters_locked()
            return self._seq

    def snapshot(
        self,
        *,
        filter_name: str = "all",
        since_seq: int = 0,
        limit: int = 24,
    ) -> dict[str, Any]:
        fname = normalize_filter(filter_name)
        lim = max(1, min(100, int(limit)))
        with self._lock:
            all_entries = list(self._entries)
            seq = self._seq
        visible = [e for e in all_entries if e.seq > since_seq and e.matches(fname)]
        err_n = sum(1 for e in all_entries if e.seq > since_seq and e.kind == "error")
        q_n = sum(1 for e in all_entries if e.seq > since_seq and e.kind.endswith("_q"))
        tail = visible[-lim:]
        return {
            "seq": seq,
            "filter": fname,
            "total": sum(1 for e in all_entries if e.seq > since_seq),
            "matched": len(visible),
            "errors": err_n,
            "questions": q_n,
            "entries": tail,
        }

    def format_entries(
        self,
        entries: list[TerminalEntry],
        *,
        max_chars: int = 3300,
    ) -> str:
        if not entries:
            return ""
        lines = [e.format_line() for e in entries]
        kept: list[str] = []
        used = 0
        # Keep the newest lines that comfortably fit inside Discord embed limits.
        for line in reversed(lines):
            add = len(line) + (1 if kept else 0)
            if kept and used + add > max_chars:
                break
            if not kept and len(line) > max_chars:
                kept.append(line[: max_chars - 1] + "…")
                used = len(kept[-1])
                break
            kept.append(line)
            used += add
        kept.reverse()
        if len(kept) < len(lines):
            marker = f"… {len(lines) - len(kept)} earlier line(s) trimmed …"
            if used + len(marker) + 1 <= max_chars:
                kept.insert(0, marker)
        return "\n".join(kept)

    async def wait_for_update(self, last_seq: int, timeout: float = 4.0) -> int:
        if self.latest_seq() > last_seq:
            return self.latest_seq()
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        waiter = (loop, ev)
        with self._lock:
            if self._seq > last_seq:
                return self._seq
            self._waiters.add(waiter)
        try:
            try:
                await asyncio.wait_for(ev.wait(), timeout=max(0.1, float(timeout)))
            except asyncio.TimeoutError:
                pass
            return self.latest_seq()
        finally:
            with self._lock:
                self._waiters.discard(waiter)


terminal_feed = TerminalFeed()


def emit_terminal(
    kind: str,
    tag: str,
    message: str,
    *,
    collapse: bool = True,
) -> TerminalEntry:
    return terminal_feed.emit(kind, tag, message, collapse=collapse)


def emit_question(
    kind: str,
    tag: str,
    request_type: str,
    is_video: bool,
    source: str,
    question: str,
    *,
    note: str = "",
) -> TerminalEntry:
    kind_s = _short_kind(request_type, is_video)
    src = sanitize_terminal_text(source, max_len=28) or "target"
    q_txt = sanitize_terminal_text(question, max_len=92) or "(no prompt)"
    msg = f"[{kind_s:<5}] {src} · {q_txt}"
    if note:
        msg += f" ({sanitize_terminal_text(note, max_len=36)})"
    return terminal_feed.emit(kind, tag, msg, collapse=True)
