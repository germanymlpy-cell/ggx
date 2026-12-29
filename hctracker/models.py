"""Shared data models."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .normalize import (
    canonicalize_question,
    challenge_fingerprint,
    clean_question,
    kind_from,
    type_display,
    type_short,
)


@dataclass
class Challenge:
    """A single fetched hCaptcha challenge payload, cleaned for use."""

    request_type: str
    is_video: bool
    question: str
    raw_question: str
    canonical: str
    kind: str
    payload: dict[str, Any]
    sitekey: str
    host: str
    target_label: str
    fetched_at: float
    task_count: int
    fingerprint: str

    @property
    def type_short(self) -> str:
        return type_short(self.request_type, self.is_video)

    @property
    def type_display(self) -> str:
        return type_display(self.request_type, self.is_video)

    def source(self) -> dict[str, str]:
        return {
            "sitekey": self.sitekey,
            "host": self.host,
            "label": self.target_label,
        }


@dataclass
class FetchResult:
    """Outcome of one attempt to fetch a challenge."""

    status: str
    challenge: Challenge | None = None
    error: str | None = None
    http_status: int | None = None
    proxy: str | None = None
    elapsed: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "challenge" and self.challenge is not None


def build_challenge(payload: dict[str, Any], target: Any, fetched_at: float) -> Challenge | None:
    """Build a Challenge from a raw getcaptcha payload, or None if unusable."""
    if not isinstance(payload, dict):
        return None
    request_type = payload.get("request_type")
    if not request_type or not isinstance(request_type, str):
        return None
    tasklist = payload.get("tasklist")
    if not isinstance(tasklist, list) or not tasklist:
        return None

    raw_q = ""
    rq = payload.get("requester_question")
    if isinstance(rq, dict):
        raw_q = str(rq.get("en") or next(iter(rq.values()), "") or "")
    elif isinstance(rq, str):
        raw_q = rq

    question = clean_question(raw_q) or "(no question text)"
    canonical = canonicalize_question(raw_q) or "(no question text)"
    config = payload.get("request_config") if isinstance(payload.get("request_config"), dict) else {}
    is_video = bool(config.get("vlas"))
    kind = kind_from(request_type, is_video)
    return Challenge(
        request_type=request_type,
        is_video=is_video,
        question=question,
        raw_question=raw_q,
        canonical=canonical,
        kind=kind,
        payload=payload,
        sitekey=getattr(target, "sitekey", ""),
        host=getattr(target, "host", ""),
        target_label=getattr(target, "label", ""),
        fetched_at=fetched_at,
        task_count=len(tasklist),
        fingerprint=challenge_fingerprint(canonical, is_video),
    )


@dataclass
class CollectedTask:
    """One accepted challenge stored in a job temp directory."""

    index: int
    kind: str
    request_type: str
    is_video: bool
    question: str
    canonical: str
    sitekey: str
    host: str
    target_label: str
    task_dir: str  # relative to job dir, e.g. "image_label_area_select/task_1798481151718_794"
    files: list[dict[str, Any]] = field(default_factory=list)  # [{"name": ..., "bytes": ..., "role": ...}]
    total_bytes: int = 0
    task_entries: list[dict[str, Any]] = field(default_factory=list)  # per tasklist item metadata
    variant_key: str = ""
    variant_descriptor: str = ""
    reference_match: dict[str, Any] | None = None

    def to_metadata(self) -> dict[str, Any]:
        meta = {
            "id": f"task_{self.index:04d}",
            "index": self.index,
            "question": self.question,
            "type": type_short(self.request_type, self.is_video),
            "request_type": self.request_type,
            "is_video": self.is_video,
            "kind": self.kind,
            "variant_key": self.variant_key,
            "variant": self.variant_descriptor,
            "captured_from": {
                "sitekey": self.sitekey,
                "host": self.host,
                "label": self.target_label,
            },
            "bytes": self.total_bytes,
            "files": self.files,
            "tasklist": self.task_entries,
        }
        if self.reference_match:
            meta["reference_match"] = self.reference_match
        return meta
