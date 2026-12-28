"""Deterministic variant fingerprints for hCaptcha challenges.

hCaptcha frequently reuses the same question text for challenges that are not
the same task at all: different answer sets, different interaction shape
(shape_type / min-max shapes), different number of task images, or a different
number of drag entities per task. Treating those as one family would make
"model can solve" decisions wrong and would silently skip new task formats.

A variant signature is built ONLY from stable structural fields of the raw
payload, so the same kind of challenge always hashes to the same variant key
(no fuzzy/random part: identical structure => identical key, different
structure => different key, deterministically).

Included fields:
  request_type, is_video (vlas), shape_type, min/max shapes per image,
  min/max points, normalized restricted answer set, number of task images,
  per-task drag entity counts, presence of requester_restricted_answer_set.

Excluded fields (vary between two fetches of the SAME challenge kind):
  image URLs / image bytes / image hashes, task keys, entity UUIDs and coords,
  tolerance, random tokens, translations.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from .normalize import canonicalize_question, clean_question

VARIANT_DESCRIPTOR_MAX = 180


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_answer_set(raw: Any) -> list[str]:
    """Return a stable list like ['default'] or ['cat=Cat', 'dog=Dog']."""
    if not isinstance(raw, dict) or not raw:
        return []
    items: list[str] = []
    for key in sorted(raw.keys(), key=lambda k: str(k)):
        label = raw[key]
        text = ""
        if isinstance(label, dict):
            text = str(label.get("en") or next((v for v in label.values() if v), "") or "")
        elif isinstance(label, str):
            text = label
        text = clean_question(text)
        key_s = str(key).strip().lower()
        if text and canonicalize_question(text) != key_s:
            items.append(f"{key_s}={clean_question(text)}")
        else:
            items.append(key_s)
    return items


def build_variant_signature(challenge: Any) -> dict[str, Any]:
    """Build the structural signature dict for a Challenge (or raw payload)."""
    payload = challenge.payload if hasattr(challenge, "payload") else challenge
    if not isinstance(payload, dict):
        payload = {}
    rc = payload.get("request_config") if isinstance(payload.get("request_config"), dict) else {}
    tasklist = payload.get("tasklist") if isinstance(payload.get("tasklist"), list) else []
    entity_counts: list[int] = []
    for task in tasklist[:64]:
        if isinstance(task, dict):
            ents = task.get("entities")
            entity_counts.append(len(ents) if isinstance(ents, list) else 0)
    has_answer_set = isinstance(payload.get("requester_restricted_answer_set"), dict) and bool(
        payload.get("requester_restricted_answer_set")
    )
    request_type = str(getattr(challenge, "request_type", None) or payload.get("request_type") or "")
    is_video = bool(getattr(challenge, "is_video", False) or rc.get("vlas"))
    sig: dict[str, Any] = {
        "rt": request_type,
        "v": 1 if is_video else 0,
        "shape": str(rc.get("shape_type") or ""),
        "min_shapes": _as_int(rc.get("min_shapes_per_image")),
        "max_shapes": _as_int(rc.get("max_shapes_per_image")),
        "min_points": _as_int(rc.get("min_points")),
        "max_points": _as_int(rc.get("max_points")),
        "answers": _normalize_answer_set(payload.get("requester_restricted_answer_set")),
        "has_answers": has_answer_set,
        "tasks": len(tasklist),
        "ents": entity_counts,
    }
    return sig


def variant_key_from_signature(sig: dict[str, Any]) -> str:
    raw = json.dumps(sig, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return "var_" + hashlib.sha1(raw).hexdigest()[:16]


def describe_variant(sig: dict[str, Any]) -> str:
    """Compact human-readable description, e.g. 'point · 1–3 shapes · 2 images · answers=default'."""
    parts: list[str] = []
    shape = sig.get("shape") or ("video" if sig.get("v") else "freeform")
    parts.append(str(shape))
    mn, mx = sig.get("min_shapes"), sig.get("max_shapes")
    if mn is not None or mx is not None:
        if mn == mx and mn is not None:
            parts.append(f"{mn} shape(s)")
        else:
            parts.append(f"{mn if mn is not None else '?'}–{mx if mx is not None else '?'} shapes")
    minp, maxp = sig.get("min_points"), sig.get("max_points")
    if minp is not None or maxp is not None:
        parts.append(f"{minp if minp is not None else '?'}–{maxp if maxp is not None else '?'} points")
    tasks = int(sig.get("tasks") or 0)
    parts.append(f"{tasks} image{'s' if tasks != 1 else ''}")
    ents = list(sig.get("ents") or [])
    if any(ents):
        uniq = sorted(set(ents))
        if len(uniq) == 1:
            parts.append(f"{uniq[0]} drag entit{'y' if uniq[0] == 1 else 'ies'}/image")
        else:
            parts.append(f"entities/image {uniq[0]}–{uniq[-1]}")
    answers = list(sig.get("answers") or [])
    if answers and answers != ["default"]:
        shown = ", ".join(a.split("=")[-1] for a in answers[:4])
        more = f" +{len(answers) - 4}" if len(answers) > 4 else ""
        parts.append(f"answers: {shown}{more}")
    elif answers:
        parts.append("answers: default")
    text = " · ".join(parts)
    if len(text) > VARIANT_DESCRIPTOR_MAX:
        text = text[: VARIANT_DESCRIPTOR_MAX - 1] + "…"
    return text


@dataclass
class VariantInfo:
    key: str
    signature: dict[str, Any] = field(default_factory=dict)
    descriptor: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "signature": self.signature, "descriptor": self.descriptor}


def build_variant(challenge: Any) -> VariantInfo:
    sig = build_variant_signature(challenge)
    return VariantInfo(
        key=variant_key_from_signature(sig),
        signature=sig,
        descriptor=describe_variant(sig),
    )
