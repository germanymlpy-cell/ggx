"""Batch collector: scrape tasks, package per-question ZIP parts + previews, deliver, delete.

Quotas:
  * Every collection targets ONE question family (fuzzy matched by question
    text across formats). Per question the defaults are 60 tasks for normal
    questions (drag & drop + still area select) and 10 tasks for video questions.
  * Mixed batches are not produced: each question gets its own ZIP(s) that
    contain only files for that question, each packaged with its own info.json
    and preview. A batch can still contain GIF/video yields from the same
    question when `vlas=true` is served for it.
  * `total`, `drag_drop_cap` and `video_cap` remain as explicit overrides for
    advanced callers; defaults follow the per-kind quotas above.

Only two hCaptcha challenge types are collected:
  * image_drag_drop
  * image_label_area_select (still images and vlas=true videos)
image_label_binary and unknown types are ignored.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import shutil
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import Settings, TargetSpec
from .hcaptcha import HCaptchaClient
from .hsw_worker import HswWorker
from .imghash import CompressedReference, compress_reference
from .media import DownloadedChallenge, MediaDownloader
from .models import Challenge, CollectedTask
from .normalize import (
    canonicalize_question,
    is_allowed_type,
    kind_label,
    question_similarity,
    type_short,
)
from .preview import Tile, compose_task_image, make_contact_sheet
from .storage import (
    MATCH_THRESHOLD,
    SOLVABLE_POLICIES,
    BaseStorage,
    family_match_keys,
    match_family_in_list,
    policy_skips_family,
)
from .terminal import emit_question, emit_terminal
from .variants import build_variant

log = logging.getLogger("hctracker.collector")

KIND_ORDER = ("drag_drop", "video", "area_select")
MAX_TASKS_PER_CHALLENGE = 16  # matches MediaDownloader tasklist slice


DEFAULT_QUESTION_TOTAL = 60
DEFAULT_VIDEO_TOTAL = 10
DEFAULT_DRAG_CAP = 60
DEFAULT_VIDEO_CAP = 10
MAX_TOTAL_PER_JOB = 300


def question_is_video(family: dict[str, Any] | None) -> bool:
    """True when a stored question family is a video-only challenge."""
    if not family:
        return False
    if bool(family.get("is_video")) or family.get("kind") == "video":
        return True
    variants = family.get("variants")
    if isinstance(variants, dict) and variants:
        votes = [
            bool((v or {}).get("signature", {}).get("v"))
            for v in variants.values()
            if isinstance(v, dict)
        ]
        if votes and all(votes):
            return True
    return False


def question_quota(
    family: dict[str, Any] | None,
    *,
    default: int = DEFAULT_QUESTION_TOTAL,
    video_default: int = DEFAULT_VIDEO_TOTAL,
) -> int:
    """60 tasks per normal question, 10 tasks per video question."""
    return int(video_default) if question_is_video(family) else int(default)


def quota_for_question(
    question: str,
    families: list[dict[str, Any]],
    *,
    family_id: str | None = None,
    default: int = DEFAULT_QUESTION_TOTAL,
    video_default: int = DEFAULT_VIDEO_TOTAL,
) -> tuple[int, dict[str, Any] | None]:
    """Resolve a question to its stored family (if any) and default quota.

    A question counts as video only when every stored format family matching
    the text is video. If the same prompt also exists as a still/drag format,
    the normal quota (60) applies and the video cap still limits video tasks.
    """
    hint = None
    if family_id:
        hint = next((f for f in families if f.get("id") == family_id), None)
    if hint is not None:
        return question_quota(hint, default=default, video_default=video_default), hint
    if not (question or "").strip():
        return int(default), None
    matcher = QuestionMatcher(question, families)
    matched = matcher.matched_families
    if not matched:
        return int(default), None
    is_video = all(question_is_video(f) for f in matched)
    return (int(video_default) if is_video else int(default)), matcher.family


@dataclass
class CollectRequest:
    # `question` is required for every collection: one question per job/ZIP.
    # `total=None` resolves automatically to 60 tasks for a normal question and
    # 10 tasks for a video question; an explicit int is honored as-is.
    question: str | None = None
    total: int | None = None
    sitekey: str | None = None
    drag_drop_cap: int | None = None
    video_cap: int | None = None
    max_attempts: int | None = None
    time_limit: float | None = None
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    origin: str = "command"  # command | button | auto | batch | scrap | cli | setup
    requested_by: str | None = None
    channel_id: str | None = None
    # Explicit target override (used by /scrap when sitekey and/or host are given).
    targets: list[TargetSpec] | None = None
    # Optional family id (batch jobs): anchors matching + display text to one family.
    family_id: str | None = None
    # Solvable-policy handling: force=True bypasses SOLVABLE_POLICY for this job.
    force: bool = False
    policy: str | None = None
    # Optional user reference image (raw bytes) -> compressed and matched perceptually.
    reference_bytes: bytes | None = None
    reference_name: str | None = None
    # Number of concurrent fetch workers (1 = plain, 2 = one extra scraper, ...).
    parallel_workers: int = 1
    extra_clients: list[HCaptchaClient] = field(default_factory=list)

    def effective_total(self) -> int:
        raw = DEFAULT_QUESTION_TOTAL if self.total is None else int(self.total)
        return max(1, min(raw, MAX_TOTAL_PER_JOB))

    def effective_caps(self) -> tuple[int, int]:
        """Per-kind limits for this job: (drag_drop cap, video cap).

        Defaults: 60 non-video (drag & drop / still area select) and 10 video
        tasks per question; explicit caller caps still win.
        """
        drag = DEFAULT_DRAG_CAP if self.drag_drop_cap is None else max(0, int(self.drag_drop_cap))
        video = DEFAULT_VIDEO_CAP if self.video_cap is None else max(0, int(self.video_cap))
        return drag, video

    def requested_quota(self, is_video_question: bool = False) -> int:
        """Default task target for one question: 10 for video questions, else 60."""
        if self.total is None:
            return DEFAULT_VIDEO_TOTAL if is_video_question else DEFAULT_QUESTION_TOTAL
        return self.effective_total()


@dataclass
class JobProgress:
    job_id: str
    phase: str = "starting"
    total: int = 60
    accepted: int = 0
    counts: dict[str, int] = field(default_factory=lambda: {"drag_drop": 0, "video": 0, "area_select": 0})
    attempts: int = 0
    max_attempts: int = 0
    autopass: int = 0
    no_challenge: int = 0
    ignored_type: int = 0
    skipped_caps: int = 0
    skipped_question: int = 0
    skipped_size: int = 0
    skipped_policy: int = 0
    download_failed: int = 0
    rate_limited: int = 0
    errors: int = 0
    bytes_downloaded: int = 0
    reference_used: bool = False
    reference_checked: int = 0
    reference_rejected: int = 0
    reference_matches: int = 0
    policy: str = "skip_solvable"
    workers: int = 1
    question: str | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    elapsed: float = 0.0
    current_target: str | None = None
    parts: int = 0
    zip_bytes: int = 0
    message: str = ""
    targets: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "phase": self.phase,
            "total": self.total,
            "accepted": self.accepted,
            "counts": dict(self.counts),
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "autopass": self.autopass,
            "no_challenge": self.no_challenge,
            "ignored_type": self.ignored_type,
            "skipped_caps": self.skipped_caps,
            "skipped_question": self.skipped_question,
            "skipped_size": self.skipped_size,
            "skipped_policy": self.skipped_policy,
            "download_failed": self.download_failed,
            "rate_limited": self.rate_limited,
            "errors": self.errors,
            "bytes_downloaded": self.bytes_downloaded,
            "reference_used": self.reference_used,
            "reference_checked": self.reference_checked,
            "reference_rejected": self.reference_rejected,
            "reference_matches": self.reference_matches,
            "policy": self.policy,
            "workers": self.workers,
            "question": self.question,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed": self.elapsed,
            "current_target": self.current_target,
            "parts": self.parts,
            "zip_bytes": self.zip_bytes,
            "message": self.message,
            "targets": list(self.targets),
        }


@dataclass
class ZipPart:
    index: int
    path: Path
    size_bytes: int
    task_ids: list[int]
    task_count: int


@dataclass
class BatchArtifacts:
    job_id: str
    job_dir: Path
    request: CollectRequest
    tasks: list[CollectedTask]
    parts: list[ZipPart]
    preview_path: Path | None
    messages: list[dict[str, Any]]
    progress: dict[str, Any]
    skipped_tasks: int = 0
    reference_summary: dict[str, Any] | None = None

    @property
    def total_bytes(self) -> int:
        return sum(p.size_bytes for p in self.parts)

    def cleanup(self) -> None:
        shutil.rmtree(self.job_dir, ignore_errors=True)

    def summary_record(self, status: str, channel_id: str | None = None) -> dict[str, Any]:
        counts = count_kinds(self.tasks)
        return {
            "id": self.job_id,
            "created_at": self.progress.get("started_at"),
            "finished_at": time.time(),
            "status": status,
            "question": self.request.question,
            "total_requested": self.request.effective_total(),
            "collected": len(self.tasks),
            "counts": counts,
            "attempts": self.progress.get("attempts", 0),
            "parts": len(self.parts),
            "zip_bytes": self.total_bytes,
            "origin": self.request.origin,
            "requested_by": self.request.requested_by,
            "channel_id": channel_id or self.request.channel_id,
            "skipped_policy": self.progress.get("skipped_policy", 0),
            "reference": bool(self.reference_summary),
            "sitekey": self.request.sitekey,
            "targets": self.progress.get("targets") or [],
        }


class QuestionMatcher:
    """Decides whether a fetched challenge belongs to the requested question.

    Matching is done on the question TEXT across ALL formats and variants
    (drag & drop, area select, video) so "same question, different format"
    challenges are all found. Solvability policy is evaluated separately per
    challenge/variant in the collector.
    """

    def __init__(self, question: str, families: list[dict[str, Any]]) -> None:
        self.question = question.strip()
        self.q_canon = canonicalize_question(question)
        self.matched_families: list[dict[str, Any]] = []
        self.family: dict[str, Any] | None = None
        self.match_score = 0.0
        self.keys: list[str] = []
        if not self.q_canon:
            return
        seen_keys: set[str] = set()
        best_fam: dict[str, Any] | None = None
        best_score = 0.0
        for fam in families:
            fam_best = 0.0
            for key in family_match_keys(fam):
                if not key:
                    continue
                score = question_similarity(self.q_canon, key)
                hit = score >= MATCH_THRESHOLD or (
                    len(key) >= 14 and len(self.q_canon) >= 8 and (key in self.q_canon or self.q_canon in key)
                )
                if hit:
                    if score < MATCH_THRESHOLD:
                        score = MATCH_THRESHOLD
                    if key not in seen_keys:
                        seen_keys.add(key)
                        self.keys.append(key)
                    fam_best = max(fam_best, score)
            if fam_best >= MATCH_THRESHOLD:
                self.matched_families.append(fam)
                if fam_best > best_score:
                    best_fam, best_score = fam, fam_best
        if self.q_canon not in seen_keys:
            self.keys.append(self.q_canon)
        self.family = best_fam
        self.match_score = best_score

    def matches(self, canonical: str, request_type: str | None = None, is_video: bool | None = None) -> bool:
        if not self.question:
            return True
        if not canonical or not self.keys:
            return False
        best = max(question_similarity(canonical, key) for key in self.keys)
        if best >= MATCH_THRESHOLD:
            return True
        for key in self.keys:
            if len(key) >= 14 and (key in canonical or canonical in key):
                return True
        return False


def resolve_challenge_family(
    families: list[dict[str, Any]], challenge: Challenge
) -> dict[str, Any] | None:
    """Find the stored family (same format bucket) for a freshly fetched challenge."""
    fam, _score = match_family_in_list(families, challenge.request_type, challenge.is_video, challenge.canonical)
    return fam


# ── packing helpers ──────────────────────────────────────────────────────


def count_kinds(tasks: list[CollectedTask]) -> dict[str, int]:
    counts = {k: 0 for k in KIND_ORDER}
    for task in tasks:
        counts[task.kind] = counts.get(task.kind, 0) + 1
    return counts


def counts_line(counts: dict[str, int]) -> str:
    parts = []
    labels = {"drag_drop": "drag & drop", "video": "video", "area_select": "area select"}
    for kind in KIND_ORDER:
        n = int(counts.get(kind, 0))
        if n:
            parts.append(f"{labels[kind]} {n}")
    for kind, n in counts.items():
        if kind not in KIND_ORDER and n:
            parts.append(f"{kind} {n}")
    return " · ".join(parts) if parts else "no tasks"


def types_string(tasks: list[CollectedTask]) -> str:
    seen: list[str] = []
    order = {"drag_drop": 0, "video": 1, "area_select": 2}
    ordered = sorted(tasks, key=lambda t: order.get(t.kind, 9))
    for task in ordered:
        label = type_short(task.request_type, task.is_video)
        if label not in seen:
            seen.append(label)
    return " + ".join(seen) if seen else "none"


def _task_disk_bytes(job_dir: Path, task: CollectedTask) -> int:
    total = 0
    tdir = job_dir / task.task_dir
    for f in task.files:
        try:
            total += (tdir / f["name"]).stat().st_size
        except OSError:
            pass
    return total


def _task_estimate(job_dir: Path, task: CollectedTask) -> int:
    # bytes + local/central zip headers + info.json overhead
    return _task_disk_bytes(job_dir, task) + 256 + 128 * max(1, len(task.files))


def progress_bar(done: int, total: int, width: int = 14) -> str:
    if total <= 0:
        return "▱" * width
    ratio = max(0.0, min(1.0, float(done) / float(total)))
    filled = int(round(ratio * width))
    return "▰" * filled + "▱" * (width - filled)


def _zip_name(job_dir: Path, part_no: int, total_parts: int) -> str:
    return f"hcaptcha_{_batch_id_hint(job_dir)}_part{part_no:02d}of{total_parts:02d}.zip"


def pack_tasks_into_zips(
    job_dir: Path,
    tasks: list[CollectedTask],
    *,
    upload_limit_bytes: int,
    max_parts: int,
    build_info: Callable[[list[CollectedTask], list[list[CollectedTask]], int, int], dict[str, Any]] | None = None,
) -> tuple[list[ZipPart], list[CollectedTask], int]:
    """Greedily pack tasks into ZIP parts <= upload_limit_bytes.

    Writes each challenge directory (`<request_type>/task_<ms>_<suffix>/`)
    directly into the ZIP so extracting merges cleanly into `dataset/`.
    Returns (parts, included_tasks, skipped_count).
    """
    if not tasks:
        return [], [], 0
    reserve = 16 * 1024
    budget = max(250_000, int(upload_limit_bytes) - reserve)
    zips_dir = job_dir / "zips"
    zips_dir.mkdir(parents=True, exist_ok=True)

    skipped = 0
    groups: list[list[CollectedTask]] = []
    current: list[CollectedTask] = []
    current_size = 0
    for task in tasks:
        est = _task_estimate(job_dir, task)
        if est > budget:
            log.warning("task %s too large for one ZIP part (%s bytes); skipping", task.index, est)
            skipped += 1
            continue
        if current and current_size + est > budget:
            groups.append(current)
            current, current_size = [], 0
        current.append(task)
        current_size += est
    if current:
        groups.append(current)

    if len(groups) > max_parts:
        dropped = groups[max_parts:]
        skipped += sum(len(g) for g in dropped)
        groups = groups[:max_parts]

    # Write zips; if an actual ZIP somehow exceeds the limit, move its last task
    # to the next part and retry (rare, estimate is conservative).
    for _attempt in range(len(tasks) + 3):
        for old in zips_dir.glob("*.zip"):
            try:
                old.unlink()
            except OSError:
                pass
        if not groups:
            return [], [], skipped
        parts: list[ZipPart] = []
        included = [t for g in groups for t in g]
        total_parts = len(groups)
        oversized_index: int | None = None
        for gi, group in enumerate(groups):
            part_no = gi + 1
            path = zips_dir / _zip_name(job_dir, part_no, total_parts)
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
                for task in group:
                    tdir = job_dir / task.task_dir
                    for f in task.files:
                        src = tdir / f["name"]
                        if not src.is_file():
                            continue
                        arcname = f"{task.task_dir}/{f['name']}"
                        zf.write(src, arcname=arcname)
                if build_info is not None:
                    info = build_info(included, groups, part_no, total_parts)
                    info_bytes = json.dumps(info, ensure_ascii=False, indent=2).encode("utf-8")
                    zf.writestr("info.json", info_bytes)
            size = path.stat().st_size
            parts.append(ZipPart(index=part_no, path=path, size_bytes=size, task_ids=[t.index for t in group], task_count=len(group)))
            if size > upload_limit_bytes:
                oversized_index = gi
                break
        if oversized_index is None:
            return parts, included, skipped
        # Fix oversized part: move last task to the next group (or drop if single).
        gi = oversized_index
        for p in parts[gi:]:
            try:
                p.path.unlink()
            except OSError:
                pass
        group = groups[gi]
        if len(group) <= 1:
            skipped += len(group)
            groups.pop(gi)
        else:
            moved = group.pop()
            if gi + 1 < len(groups):
                groups[gi + 1].insert(0, moved)
            else:
                groups.append([moved])
        if len(groups) > max_parts:
            dropped = groups[max_parts:]
            skipped += sum(len(g) for g in dropped)
            groups = groups[:max_parts]
    # Last resort: give up packing leftovers; return what fits on disk (should not happen).
    parts = []
    total_parts = len(groups)
    for gi, group in enumerate(groups):
        path = zips_dir / _zip_name(job_dir, gi + 1, total_parts)
        if path.is_file() and path.stat().st_size <= upload_limit_bytes:
            parts.append(ZipPart(index=gi + 1, path=path, size_bytes=path.stat().st_size, task_ids=[t.index for t in group], task_count=len(group)))
    return parts, [t for g in groups for t in g], skipped


def _safe_slug(value: str) -> str:
    return "".join(ch for ch in str(value) if ch.isalnum() or ch in "-_")[:32] or "batch"


def _batch_id_hint(job_dir: Path) -> str:
    return _safe_slug(job_dir.name)


# ── preview helpers ──────────────────────────────────────────────────────


def _select_preview_tasks(tasks: list[CollectedTask], max_tiles: int = 12) -> list[CollectedTask]:
    if len(tasks) <= max_tiles:
        return list(tasks)
    picked: list[CollectedTask] = []
    for kind, quota in (("drag_drop", 5), ("video", 3), ("area_select", 4)):
        picked.extend([t for t in tasks if t.kind == kind][:quota])
    if len(picked) < max_tiles:
        for task in tasks:
            if task not in picked:
                picked.append(task)
            if len(picked) >= max_tiles:
                break
    return sorted(picked[:max_tiles], key=lambda t: t.index)


def build_batch_preview(
    job_dir: Path,
    tasks: list[CollectedTask],
    header_lines: list[str],
    hsw: HswWorker | None,
    out_path: Path,
) -> bytes:
    tiles: list[Tile] = []
    for task in _select_preview_tasks(tasks):
        tdir = job_dir / task.task_dir
        image: Any = None
        badge = kind_label(task.kind).upper()
        if task.kind == "video" and hsw is not None and task.task_entries:
            entry = next((e for e in task.task_entries if e.get("bg_file")), None)
            if entry:
                try:
                    video_bytes = (tdir / entry["bg_file"]).read_bytes()
                    if len(video_bytes) <= 4_500_000:
                        frame = hsw.extract_video_frame(video_bytes, seek=0.35)
                        if frame:
                            image = frame
                except Exception as exc:
                    log.debug("video preview frame failed: %s", exc)
        if image is None and task.task_entries:
            entry = next((e for e in task.task_entries if e.get("bg_file")), None)
            if entry and not entry.get("bg_file", "").endswith((".webm", ".mp4")):
                try:
                    image = compose_task_image(tdir, entry)
                except Exception as exc:
                    log.debug("task preview compose failed: %s", exc)
        tiles.append(Tile(image=image, badge=badge, label=f"#{task.index:03d}"))
    try:
        data = make_contact_sheet(header_lines, tiles, cols=4, max_tiles=12)
    except Exception as exc:
        log.warning("preview render failed (%s); falling back to header card", exc)
        data = make_contact_sheet(header_lines, [], cols=4)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return data


# ── message composition ──────────────────────────────────────────────────

COLOR_COLLECT_DONE = 0x22C55E  # green — full collection delivered
COLOR_COLLECT_PARTIAL = 0xF59E0B  # amber — stopped before the quota
COLOR_COLLECT_EMPTY = 0xEF4444  # red — nothing collected
COLOR_COLLECT_ZIPS = 0x0EA5E9  # sky — extra ZIP part messages


def _clip_text(value: Any, limit: int = 1024) -> str:
    s = str(value if value is not None else "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _sites_line(site_counts: dict[str, int]) -> str:
    ordered = sorted(site_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    if not ordered:
        return "(none)"
    if len(ordered) == 1:
        return ordered[0][0]
    return ", ".join(f"{sk} ({n})" for sk, n in ordered)


def _truncate_content(lines: list[str], limit: int = 1900) -> str:
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    # Drop/trim the longest bullet-looking lines first, then hard truncate.
    out = list(lines)
    while len("\n".join(out)) > limit and len(out) > 6:
        candidates = [i for i, line in enumerate(out) if line.startswith("  • ")]
        if not candidates:
            break
        longest = max(candidates, key=lambda i: len(out[i]))
        out.pop(longest)
        if not any(line.startswith("  • ") for line in out):
            break
    text = "\n".join(out)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def reference_line(reference_summary: dict[str, Any]) -> str:
    w, h = reference_summary.get("width"), reference_summary.get("height")
    comp = reference_summary.get("compressed_bytes", 0)
    orig = reference_summary.get("original_bytes", 0)
    return (
        f"reference: image match — compressed to {w}×{h} JPEG, {comp / 1024:.1f} KB"
        + (f" (from {orig / 1024:.1f} KB)" if orig else "")
        + f", sha256 {str(reference_summary.get('sha256', ''))[:16]}…"
    )


def compose_messages(
    request: CollectRequest,
    progress: dict[str, Any],
    tasks: list[CollectedTask],
    parts: list[ZipPart],
    preview_path: Path | None,
    skipped_tasks: int = 0,
    reference_summary: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build Discord message payloads (content fallback + polished embed + file paths)."""
    total_requested = request.effective_total()
    if not tasks:
        q_line = request.question or "(no question given)"
        attempts_line = (
            f"attempts: {progress.get('attempts', 0)} · autopass {progress.get('autopass', 0)} · "
            f"no-challenge {progress.get('no_challenge', 0)} · ignored type {progress.get('ignored_type', 0)} · "
            f"skipped question {progress.get('skipped_question', 0)} · skipped solvable {progress.get('skipped_policy', 0)} · "
            f"rate-limited {progress.get('rate_limited', 0)} · errors {progress.get('errors', 0)} · "
            f"download failed {progress.get('download_failed', 0)}"
        )
        lines = [
            "**hCaptcha collection finished with no tasks**",
            f"question: {q_line}",
            "type: none captured (only image_drag_drop and image_label_area_select are collected)",
            f"captured from {request.sitekey or 'all enabled targets'}",
        ]
        if reference_summary:
            lines.append(reference_line(reference_summary))
        lines.append(attempts_line)
        if reference_summary:
            lines.append(
                f"reference image match: {progress.get('reference_checked', 0)} task image(s) checked, "
                f"0 matched"
            )
        lines.append("Run `/collect` or `/scrap` again in a moment (or enable proxies / raise the time limit).")
        files = [preview_path] if preview_path and preview_path.is_file() else []
        stat_bits = [
            f"Attempts: **{progress.get('attempts', 0):,}**",
            f"Autopass: **{progress.get('autopass', 0)}**",
            f"Other question: **{progress.get('skipped_question', 0)}**",
            f"Solvable skipped: **{progress.get('skipped_policy', 0)}**",
            f"429s: **{progress.get('rate_limited', 0)}** · Errors: **{progress.get('errors', 0)}**",
        ]
        embed: dict[str, Any] = {
            "author": {"name": "⚠️ Collection Finished · No Tasks"},
            "title": _clip_text(q_line, 256),
            "color": COLOR_COLLECT_EMPTY,
            "description": "No matching challenges were captured before hitting the run limit.",
            "fields": [
                {
                    "name": "Target Scope",
                    "value": _clip_text(f"`{request.sitekey}`" if request.sitekey else "All enabled targets"),
                    "inline": True,
                },
                {
                    "name": "Allowed Types",
                    "value": "`image_drag_drop` · `image_label_area_select`",
                    "inline": True,
                },
                {"name": "Attempt Breakdown", "value": _clip_text(" · ".join(stat_bits)), "inline": False},
            ],
            "footer": {
                "text": _clip_text(
                    f"Job {request.job_id} · Nothing uploaded · Temp files cleaned", 2048
                )
            },
        }
        if reference_summary:
            embed["fields"].append(
                {
                    "name": "Reference Match",
                    "value": _clip_text(
                        f"{reference_line(reference_summary)}\n"
                        f"Checked **{progress.get('reference_checked', 0)}** image(s), **0** matched."
                    ),
                    "inline": False,
                }
            )
        embed["fields"].append(
            {
                "name": "Suggestion",
                "value": "Re-run `/collect` or `/scrap`, widen `sitekey`, or pass `force:true` if skipped by policy.",
                "inline": False,
            }
        )
        if files:
            embed["image"] = {"url": f"attachment://{files[0].name}"}
        return [{"content": _truncate_content(lines), "embed": embed, "files": files}]

    included_counts = count_kinds(tasks)
    site_counts: dict[str, int] = {}
    for task in tasks:
        site_counts[task.sitekey] = site_counts.get(task.sitekey, 0) + 1
    type_str = types_string(tasks)
    sites = _sites_line(site_counts)
    n = len(tasks)
    incomplete = n < total_requested
    pct = int(round(100.0 * n / max(1, total_requested)))
    counts_txt = counts_line(included_counts)
    tasks_line = f"tasks: {n}/{total_requested}" + (" (stopped early)" if incomplete else "") + f"  •  {counts_txt}"
    zip_bytes = sum(p.size_bytes for p in parts)
    zip_mb = zip_bytes / (1024 * 1024)
    zip_line = f"zips: {len(parts)} ZIP part(s), {zip_mb:.1f} MB" + (
        f"  •  {skipped_tasks} task(s) skipped while packing" if skipped_tasks else ""
    )

    question_title = tasks[0].question
    question_line = f"question: {question_title}"
    lines = [
        "**hCaptcha question collected**",
        question_line,
        f"type: {type_str}",
        f"captured from {sites}",
        tasks_line,
    ]
    if reference_summary:
        lines.append(reference_line(reference_summary))
    lines.append(zip_line)
    if preview_path is not None:
        lines.append("preview: contact sheet attached (first tasks of this question)")
    early_note = ""
    if incomplete:
        extra = ""
        if progress.get("skipped_policy"):
            extra += f", skipped model-solvable {progress.get('skipped_policy')}"
        if reference_summary:
            extra += f", reference checked {progress.get('reference_checked', 0)} / rejected {progress.get('reference_rejected', 0)}"
        early_note = (
            f"Stopped early after {progress.get('attempts', 0)} attempts "
            f"(429s: {progress.get('rate_limited', 0)}, errors: {progress.get('errors', 0)}{extra}). "
            "Re-run to collect more."
        )
        lines.append(f"note: {early_note}")

    messages: list[dict[str, Any]] = []
    zip_paths = [p.path for p in parts]
    first_files: list[Path] = []
    if preview_path is not None and preview_path.is_file():
        first_files.append(preview_path)
    # ≤ 10 attachments per message (preview + up to 9 ZIP parts here).
    remaining_slots = max(0, 10 - len(first_files))
    first_zips = zip_paths[:remaining_slots]
    rest_zips = zip_paths[remaining_slots:]
    first_files.extend(first_zips)

    req_types = sorted({t.request_type for t in tasks})
    layout_preview = ", ".join(f"`{rt}/task_*/`" for rt in req_types)
    archives_txt = f"**{len(parts)}** ZIP part(s) · **{zip_mb:.1f} MB**\nLayout: {layout_preview}"
    if skipped_tasks:
        archives_txt += f"\nSkipped oversized: {skipped_tasks}"
    source_lines = "\n".join(
        f"`{sk}` ({cnt})" for sk, cnt in sorted(site_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
    )
    if len(site_counts) > 4:
        source_lines += f"\n+{len(site_counts) - 4} more"

    embed = {
        "author": {"name": "⚠️ Question Collected · Stopped Early" if incomplete else "✅ Question Collected"},
        "title": _clip_text(question_title, 256),
        "color": COLOR_COLLECT_PARTIAL if incomplete else COLOR_COLLECT_DONE,
        "description": _clip_text(
            f"`{progress_bar(n, total_requested)}` **{pct}%** · **{n}/{total_requested} tasks**\n{counts_txt}",
            2048,
        ),
        "fields": [
            {"name": "Format & Sources", "value": _clip_text(f"{type_str}\n{source_lines}"), "inline": True},
            {"name": "Archives", "value": _clip_text(archives_txt), "inline": True},
        ],
        "footer": {
            "text": _clip_text(
                f"Job {request.job_id} · One question per archive · Temp files cleaned after send", 2048
            )
        },
    }
    if reference_summary:
        embed["fields"].append(
            {"name": "Reference Match", "value": _clip_text(reference_line(reference_summary)), "inline": False}
        )
    if incomplete and early_note:
        embed["fields"].append({"name": "Early Stop Details", "value": _clip_text(early_note), "inline": False})
    if first_files and preview_path is not None and first_files[0] == preview_path:
        embed["image"] = {"url": f"attachment://{preview_path.name}"}
    messages.append({"content": _truncate_content(lines), "embed": embed, "files": first_files})

    sent_zips = len(first_zips)
    while rest_zips:
        chunk = rest_zips[:10]
        rest_zips = rest_zips[10:]
        start = sent_zips + 1
        end = sent_zips + len(chunk)
        content = f"**Question `{request.job_id}` — ZIP parts {start}–{end} of {len(zip_paths)}**"
        chunk_mb = 0.0
        for zpath in chunk:
            try:
                chunk_mb += zpath.stat().st_size / (1024 * 1024)
            except OSError:
                pass
        if len(chunk) == 1:
            content += f"  •  {chunk_mb:.1f} MB"
        part_embed = {
            "author": {"name": f"📦 Archive Parts {start}–{end} of {len(zip_paths)}"},
            "title": _clip_text(question_title, 256),
            "color": COLOR_COLLECT_ZIPS,
            "description": _clip_text(
                f"Uploading parts **{start}–{end}** of **{len(zip_paths)}** · **{chunk_mb:.1f} MB**", 2048
            ),
            "footer": {"text": f"Job {request.job_id} · One question per archive · Temp files cleaned"},
        }
        messages.append({"content": content, "embed": part_embed, "files": chunk})
        sent_zips += len(chunk)
    return messages


# ── collector ────────────────────────────────────────────────────────────


class Collector:
    def __init__(self, settings: Settings, client: HCaptchaClient, storage: BaseStorage, hsw: HswWorker) -> None:
        self.settings = settings
        self.client = client
        self.storage = storage
        self.hsw = hsw
        self.live_progress: JobProgress | None = None
        self._last_progress: dict[str, Any] | None = None

    def last_progress(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._last_progress) if self._last_progress else None

    def _job_cap_bytes(self) -> int:
        part_budget = max(300_000, int(self.settings.upload_limit_bytes) - 192 * 1024)
        zip_capacity = int(self.settings.discord_max_zip_parts * part_budget * 0.90)
        configured = int(getattr(self.settings, "collect_max_total_mb", 180)) * 1024 * 1024
        return max(2_000_000, min(configured, zip_capacity))

    def _targets_for(self, request: CollectRequest) -> list[TargetSpec]:
        # Explicit targets (e.g. /scrap with sitekey and/or host) win.
        if request.targets:
            chosen = [t for t in request.targets if t.sitekey and t.host]
            if not chosen:
                raise ValueError("no valid targets given")
            return chosen
        enabled = [t for t in self.settings.targets if t.enabled]
        if request.sitekey:
            chosen = [t for t in self.settings.targets if t.sitekey == request.sitekey]
            if not chosen:
                raise ValueError(f"unknown sitekey: {request.sitekey}")
            if not chosen[0].enabled:
                raise ValueError(f"sitekey is disabled in TARGETS: {request.sitekey}")
            return chosen
        if not enabled:
            raise ValueError("no enabled targets configured")
        return enabled

    async def _emit(self, cb: Callable[[JobProgress], Awaitable[None] | None] | None, progress: JobProgress) -> None:
        progress.elapsed = round(time.time() - progress.started_at, 1)
        self._last_progress = progress.as_dict()
        if cb is not None:
            try:
                res = cb(progress)
                if asyncio.iscoroutine(res):
                    await res
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("progress callback failed: %s", exc)

    async def collect(
        self,
        request: CollectRequest,
        progress_cb: Callable[[JobProgress], Awaitable[None] | None] | None = None,
    ) -> BatchArtifacts:
        question = (request.question or "").strip()
        if not question:
            raise ValueError("a question is required: mixed batches are disabled; each ZIP contains one question only")
        request.question = question
        if request.total is None:
            # Automatic per-question quota: 60 normal / 10 video. Resolved from
            # the stored family (by id or fuzzy question text) before the job
            # starts; an explicit total from the caller is always honored.
            try:
                families = await self.storage.list_families(limit=1000, include_baseline=True)
                quota, fam = quota_for_question(question, families, family_id=request.family_id)
            except Exception as exc:
                log.debug("auto quota lookup failed for %r: %s", question[:60], exc)
                quota, fam = DEFAULT_QUESTION_TOTAL, None
            request.total = quota
            if fam is not None and not request.family_id:
                request.family_id = fam.get("id")
            log.info(
                "auto quota for question=%r -> %d tasks (%s)",
                question[:60], quota, "video question" if quota == DEFAULT_VIDEO_TOTAL else "normal question",
            )
        job_dir = self.settings.tmp_dir / "jobs" / _safe_slug(request.job_id)
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        job_dir.mkdir(parents=True, exist_ok=True)
        total = request.effective_total()
        drag_cap, video_cap = request.effective_caps()
        max_attempts = int(request.max_attempts or self.settings.collect_max_attempts)
        time_limit = float(request.time_limit or self.settings.collect_time_limit_seconds)
        progress = JobProgress(
            job_id=request.job_id,
            phase="starting",
            total=total,
            max_attempts=max_attempts,
            question=request.question,
        )
        self.live_progress = progress
        progress.phase = "collecting"
        await self._emit(progress_cb, progress)
        emit_terminal(
            "collect",
            "JOB",
            f"Start {request.job_id} ({request.origin}): \"{question[:65]}\" quota {total} · {request.parallel_workers}w",
            collapse=False,
        )

        try:
            artifacts = await self._collect_inner(
                request=request,
                job_dir=job_dir,
                progress=progress,
                drag_cap=drag_cap,
                video_cap=video_cap,
                total=total,
                max_attempts=max_attempts,
                time_limit=time_limit,
                progress_cb=progress_cb,
            )
            if isinstance(artifacts, BatchArtifacts):
                emit_terminal(
                    "collect",
                    "JOB",
                    f"Done {request.job_id}: {len(artifacts.tasks)}/{total} tasks -> {len(artifacts.parts)} ZIP(s) ({artifacts.progress.get('elapsed', 0)}s)",
                    collapse=False,
                )
            return artifacts
        except asyncio.CancelledError:
            progress.phase = "cancelled"
            progress.finished_at = time.time()
            progress.message = "cancelled"
            shutil.rmtree(job_dir, ignore_errors=True)
            emit_terminal("collect", "JOB", f"Cancelled {request.job_id} ({progress.accepted}/{total} tasks)")
            await self._emit(progress_cb, progress)
            raise
        except Exception as exc:
            progress.phase = "failed"
            progress.finished_at = time.time()
            progress.message = f"{type(exc).__name__}: {exc}"
            shutil.rmtree(job_dir, ignore_errors=True)
            emit_terminal("error", "JOB", f"Failed {request.job_id}: {type(exc).__name__}: {str(exc)[:100]}")
            await self._emit(progress_cb, progress)
            raise

    async def _collect_inner(
        self,
        *,
        request: CollectRequest,
        job_dir: Path,
        progress: JobProgress,
        drag_cap: int,
        video_cap: int,
        total: int,
        max_attempts: int,
        time_limit: float,
        progress_cb: Callable[[JobProgress], Awaitable[None] | None] | None,
    ) -> BatchArtifacts:
        targets = self._targets_for(request)
        families = await self.storage.list_families(limit=1000, include_baseline=True)
        hint = None
        if getattr(request, "family_id", None):
            hint = next((f for f in families if f.get("id") == request.family_id), None)
        matcher = QuestionMatcher(request.question, families) if request.question else None
        # A family hint (or an exact stored family match key) keeps the matcher
        # anchored to the queued question even when its display wording was
        # normalised differently by hCaptcha.
        if hint is not None:
            if matcher is None:
                matcher = QuestionMatcher(request.question, [hint])
            if hint not in matcher.matched_families:
                matcher.matched_families.append(hint)
                if matcher.family is None:
                    matcher.family = hint
                matcher.match_score = max(matcher.match_score, 1.0)
        if matcher and matcher.family:
            log.info(
                "collect question=%r -> family %s (%s, score %.2f) [%d format family(ies) matched]",
                request.question[:60], matcher.family["id"], matcher.family["display_text"][:60], matcher.match_score,
                len(matcher.matched_families),
            )
        # If the requested text matches no known family, fall back to canonical
        # text matching (or the anchored family's canonical key) so formatting
        # differences do not drop live challenges.
        if matcher is not None and hint is not None:
            for key in family_match_keys(hint):
                if key and key not in matcher.keys:
                    matcher.keys.append(key)
        # Question quota for this job: total was resolved before the job started
        # (automatic 60 normal / 10 video unless the caller passed an explicit
        # total), so no per-format adjustment is needed here.
        policy = "off" if request.force else (request.policy or self.settings.solvable_policy)
        if policy not in SOLVABLE_POLICIES:
            policy = "skip_solvable"
        progress.policy = policy

        # Optional reference image: compress once, keep in job dir for the record,
        # and pass the fingerprint to the downloader for per-task screening.
        reference_fp = None
        reference_summary: dict[str, Any] | None = None
        if request.reference_bytes:
            ref: CompressedReference = await asyncio.to_thread(
                compress_reference,
                request.reference_bytes,
                max_side=self.settings.reference_max_side,
                quality=self.settings.reference_jpeg_quality,
            )
            ref_path = job_dir / "reference.jpg"
            ref_path.write_bytes(ref.data)
            reference_fp = ref.fingerprint
            reference_summary = ref.summary()
            reference_summary["name"] = request.reference_name or "reference"
            reference_summary["max_side"] = self.settings.reference_max_side
            reference_summary["quality"] = self.settings.reference_jpeg_quality
            progress.reference_used = True
            log.info(
                "reference image %r compressed %d -> %d bytes (%dx%d JPEG), matching enabled",
                reference_summary["name"], ref.original_bytes, len(ref.data), ref.width, ref.height,
            )

        counts = progress.counts
        counts.update({k: 0 for k in KIND_ORDER})
        tasks: list[CollectedTask] = []
        job_cap = self._job_cap_bytes()

        # Per-question caps (one question per job / ZIP):
        #   * non-video tasks (drag & drop + still area select) <= drag_cap
        #   * video tasks <= video_cap
        #   * overall accepted <= total
        # Defaults: total=60, drag_cap=60 (non-video), video_cap=10. A pure video
        # question gets total=10 from the orchestrator; an explicit `total` always
        # wins and stops the job when accepted >= total.
        drag_cap = min(drag_cap, total)
        video_cap = min(video_cap, total)
        progress.total = total

        # One lightweight client per concurrent fetch worker. Extra scrapers
        # share the HSW Playwright worker pool and the main client's runtime
        # state (version cache, per-target cooldowns, shared proxy rotation).
        clients: list[HCaptchaClient] = [self.client, *list(request.extra_clients)]
        worker_count = max(1, min(int(request.parallel_workers or 1), 8))
        clone_fn = getattr(self.client, "clone", None)
        while len(clients) < worker_count:
            if callable(clone_fn):
                clients.append(clone_fn())
            else:
                clients.append(HCaptchaClient(self.settings, self.hsw))
        clients = clients[:worker_count]
        worker_count = len(clients)
        progress.workers = worker_count

        # Shuffled round-robin rotation across ALL targets (no adaptive bias):
        # every enabled sitekey gets an equal share, in random order, and the
        # rotation reshuffles every full pass.
        worker_rotations: list[list[TargetSpec]] = []
        worker_cursors: list[int] = [0] * worker_count
        for _ in range(worker_count):
            rot = list(targets)
            random.shuffle(rot)
            worker_rotations.append(rot)

        target_stats: dict[str, dict[str, Any]] = {
            t.sitekey: {
                "sitekey": t.sitekey,
                "host": t.host,
                "label": t.label,
                "attempts": 0,
                "challenges": 0,
                "accepted": 0,
                "autopass": 0,
                "no_challenge": 0,
                "rate_limited": 0,
                "errors": 0,
                "skipped_policy": 0,
                "_streak": 0,
            }
            for t in targets
        }
        local_cooldown: dict[str, float] = {}

        def target_wait(target: TargetSpec, client: HCaptchaClient, now: float) -> float:
            local_wait = max(0.0, local_cooldown.get(target.sitekey, 0.0) - now)
            client_wait = client.cooldown_remaining(target.sitekey)
            return max(local_wait, client_wait)

        def pick_target(worker_idx: int, client: HCaptchaClient, now: float) -> tuple[TargetSpec | None, float]:
            rot = worker_rotations[worker_idx]
            n = len(rot)
            if n == 0:
                return None, 0.5
            start = worker_cursors[worker_idx]
            best_wait: float | None = None
            for step in range(n):
                idx = (start + step) % n
                target = rot[idx]
                wait = target_wait(target, client, now)
                if wait <= 0.0:
                    nxt = idx + 1
                    if nxt >= n:
                        # Full pass done: reshuffle so rotation order stays random.
                        random.shuffle(rot)
                        worker_cursors[worker_idx] = 0
                    else:
                        worker_cursors[worker_idx] = nxt
                    return target, 0.0
                best_wait = wait if best_wait is None else min(best_wait, wait)
            return None, max(0.05, best_wait if best_wait is not None else 0.5)

        started = time.monotonic()
        state = {"bytes": 0, "last_emit": 0.0}
        accept_lock = asyncio.Lock()

        def job_open() -> bool:
            return len(tasks) < total and progress.attempts < max_attempts and (time.monotonic() - started) < time_limit

        async def maybe_emit(force: bool = False) -> None:
            now_m = time.monotonic()
            if force or now_m - state["last_emit"] >= 1.0:
                state["last_emit"] = now_m
                await self._emit(progress_cb, progress)

        async def run_worker(worker_idx: int, client: HCaptchaClient) -> None:
            while job_open():
                now = time.monotonic()
                target, wait_s = pick_target(worker_idx, client, now)
                if target is None:
                    if not job_open():
                        break
                    await asyncio.sleep(min(max(wait_s, 0.1), 1.5))
                    continue
                tstat = target_stats[target.sitekey]

                # Per-target request spacing is enforced inside HCaptchaClient
                # (shared across all parallel workers), so delay starts only
                # when the target has a free slot.
                if not job_open():
                    break
                progress.attempts += 1
                tstat["attempts"] += 1
                progress.current_target = f"{target.label or target.sitekey} ({target.host})"

                try:
                    result = await client.fetch_async(target)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # defensive: client normally catches
                    tstat["_streak"] += 1
                    local_cooldown[target.sitekey] = time.monotonic() + min(30.0, 2.0 * tstat["_streak"])
                    tstat["errors"] += 1
                    progress.errors += 1
                    log.debug("fetch raised: %r", exc)
                    await maybe_emit()
                    continue

                status = result.status
                if status == "rate_limited":
                    progress.rate_limited += 1
                    tstat["rate_limited"] += 1
                    tstat["_streak"] += 1
                    # Shared HCaptchaClient clones already set the per-target
                    # exponential cooldown; this local guard also pauses any
                    # worker using a duck-typed/custom client.
                    local_cooldown[target.sitekey] = max(
                        local_cooldown.get(target.sitekey, 0.0),
                        time.monotonic() + min(180.0, 15.0 * (2 ** (tstat["_streak"] - 1))),
                    )
                elif status in ("error", "http_error", "config_failed", "preflight_failed", "bad_json"):
                    progress.errors += 1
                    tstat["errors"] += 1
                    tstat["_streak"] += 1
                    local_cooldown[target.sitekey] = time.monotonic() + min(30.0, 2.0 * tstat["_streak"])
                elif status == "autopass":
                    progress.autopass += 1
                    tstat["autopass"] += 1
                    tstat["_streak"] = 0
                elif status == "no_challenge":
                    progress.no_challenge += 1
                    tstat["no_challenge"] += 1
                    tstat["_streak"] = 0
                elif status == "challenge" and result.challenge is not None:
                    tstat["challenges"] += 1
                    tstat["_streak"] = 0
                    local_cooldown.pop(target.sitekey, None)
                    challenge: Challenge = result.challenge
                    variant = build_variant(challenge)
                    src_label = target.label or target.host
                    if not is_allowed_type(challenge.request_type):
                        progress.ignored_type += 1
                        emit_question(
                            "collect_q",
                            "IGN",
                            challenge.request_type,
                            challenge.is_video,
                            src_label,
                            challenge.question,
                            note="ignored",
                        )
                    elif matcher is not None and not matcher.matches(
                        challenge.canonical, challenge.request_type, challenge.is_video
                    ):
                        progress.skipped_question += 1
                        emit_question(
                            "collect_q",
                            "SKIP",
                            challenge.request_type,
                            challenge.is_video,
                            src_label,
                            challenge.question,
                            note="other Q",
                        )
                    elif challenge.kind in ("drag_drop", "area_select") and counts["drag_drop"] + counts["area_select"] >= drag_cap:
                        progress.skipped_caps += 1
                        emit_question(
                            "collect_q",
                            "SKIP",
                            challenge.request_type,
                            challenge.is_video,
                            src_label,
                            challenge.question,
                            note="cap",
                        )
                    elif challenge.kind == "video" and counts["video"] >= video_cap:
                        progress.skipped_caps += 1
                        emit_question(
                            "collect_q",
                            "SKIP",
                            challenge.request_type,
                            challenge.is_video,
                            src_label,
                            challenge.question,
                            note="video cap",
                        )
                    elif policy != "off" and policy_skips_family(
                        resolve_challenge_family(families, challenge), variant.key, policy
                    ):
                        progress.skipped_policy += 1
                        tstat["skipped_policy"] += 1
                        emit_question(
                            "collect_q",
                            "SKIP",
                            challenge.request_type,
                            challenge.is_video,
                            src_label,
                            challenge.question,
                            note=f"solvable {variant.key[:10]}",
                        )
                    else:
                        staging = job_dir / "staging" / uuid.uuid4().hex[:12]
                        try:
                            downloaded: DownloadedChallenge = await downloader.download_challenge(
                                challenge, staging, reference=reference_fp
                            )
                        except asyncio.CancelledError:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
                        except Exception as exc:
                            log.warning("media download failed for %s: %s", challenge.question[:60], exc)
                            shutil.rmtree(staging, ignore_errors=True)
                            progress.download_failed += 1
                            emit_terminal("error", "ERR", f"Media download failed ({src_label}): {str(exc)[:90]}")
                            await maybe_emit()
                            continue
                        if reference_fp is not None:
                            progress.reference_checked += downloaded.tasks_checked
                            if downloaded.tasks_checked and not downloaded.ok:
                                progress.reference_rejected += downloaded.tasks_checked
                                emit_question(
                                    "collect_q",
                                    "SKIP",
                                    challenge.request_type,
                                    challenge.is_video,
                                    src_label,
                                    challenge.question,
                                    note="ref mismatch",
                                )
                        if not downloaded.ok:
                            shutil.rmtree(staging, ignore_errors=True)
                            if reference_fp is None or not downloaded.tasks_checked:
                                progress.download_failed += 1
                        else:
                            async with accept_lock:
                                reason = ""
                                if len(tasks) >= total:
                                    reason = "total"
                                elif challenge.kind in ("drag_drop", "area_select") and counts["drag_drop"] + counts["area_select"] >= drag_cap:
                                    progress.skipped_caps += 1
                                    reason = "cap"
                                elif challenge.kind == "video" and counts["video"] >= video_cap:
                                    progress.skipped_caps += 1
                                    reason = "cap"
                                elif state["bytes"] + downloaded.total_bytes > job_cap:
                                    progress.skipped_size += 1
                                    reason = "size"
                                if reason:
                                    shutil.rmtree(staging, ignore_errors=True)
                                else:
                                    next_index = len(tasks) + 1
                                    ts_ms = int((challenge.fetched_at or time.time()) * 1000)
                                    rand_suffix = random.randint(100, 999)
                                    req_slug = _safe_slug(challenge.request_type) or "unknown"
                                    task_dir_rel = f"{req_slug}/task_{ts_ms}_{rand_suffix}"
                                    task_dir = job_dir / task_dir_rel
                                    while task_dir.exists():
                                        rand_suffix += 1
                                        task_dir_rel = f"{req_slug}/task_{ts_ms}_{rand_suffix}"
                                        task_dir = job_dir / task_dir_rel
                                    task_dir.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.move(str(staging), str(task_dir))
                                    ref_match = None
                                    if reference_fp is not None and downloaded.tasks:
                                        ref_match = downloaded.tasks[0].get("reference")
                                        if ref_match is not None:
                                            progress.reference_matches += 1
                                    task = CollectedTask(
                                        index=next_index,
                                        kind=challenge.kind,
                                        request_type=challenge.request_type,
                                        is_video=challenge.is_video,
                                        question=challenge.question,
                                        canonical=challenge.canonical,
                                        sitekey=challenge.sitekey,
                                        host=challenge.host,
                                        target_label=challenge.target_label,
                                        task_dir=task_dir_rel,
                                        files=list(downloaded.files),
                                        total_bytes=downloaded.total_bytes,
                                        task_entries=downloaded.tasks,
                                        variant_key=variant.key,
                                        variant_descriptor=variant.descriptor,
                                        reference_match=ref_match,
                                    )
                                    # Write per-challenge info.json matching dataset/<type>/task_*/info.json.
                                    info_obj = {
                                        "request_type": challenge.request_type,
                                        "question": challenge.question,
                                        "timestamp": int(challenge.fetched_at or time.time()),
                                        "pieces_count": challenge.task_count,
                                        "example_images": list(downloaded.example_images),
                                        "example_urls": list(downloaded.example_urls),
                                    }
                                    info_bytes = json.dumps(info_obj, ensure_ascii=False, indent=4).encode("utf-8")
                                    (task_dir / "info.json").write_bytes(info_bytes)
                                    task.files.append({"name": "info.json", "bytes": len(info_bytes), "role": "info"})
                                    task.total_bytes += len(info_bytes)

                                    tasks.append(task)
                                    counts[challenge.kind] = counts.get(challenge.kind, 0) + 1
                                    state["bytes"] += downloaded.total_bytes + len(info_bytes)
                                    progress.accepted = len(tasks)
                                    progress.bytes_downloaded += downloaded.total_bytes
                                    tstat["accepted"] += 1
                                    log.info(
                                        "accepted %d/%d [%s] %s (%s, variant %s) via %s%s",
                                        len(tasks), total, challenge.kind, challenge.question[:70], challenge.sitekey,
                                        variant.key, target.host,
                                        " [reference match]" if ref_match else "",
                                    )
                                    emit_question(
                                        "collect_q",
                                        "PICK",
                                        challenge.request_type,
                                        challenge.is_video,
                                        src_label,
                                        challenge.question,
                                        note=f"{len(tasks)}/{total}" + (" ref" if ref_match else ""),
                                    )
                else:
                    progress.errors += 1

                await maybe_emit(force=len(tasks) >= total)

        async with MediaDownloader(self.settings) as downloader:
            worker_tasks = [
                asyncio.create_task(run_worker(idx, clients[idx]), name=f"fetch-{request.job_id}-{idx}")
                for idx in range(worker_count)
            ]
            try:
                results = await asyncio.gather(*worker_tasks, return_exceptions=True)
            except asyncio.CancelledError:
                for wt in worker_tasks:
                    wt.cancel()
                await asyncio.gather(*worker_tasks, return_exceptions=True)
                raise
            for res in results:
                if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                    log.exception("fetch worker failed", exc_info=res)
                    progress.errors += 1
            if progress.attempts >= max_attempts and len(tasks) < total and not progress.message:
                progress.message = "attempt limit reached"
            elif (time.monotonic() - started) >= time_limit and len(tasks) < total and not progress.message:
                progress.message = "time limit reached"

        progress.targets = [
            {k: v for k, v in ts.items() if not k.startswith("_")}
            for ts in sorted(target_stats.values(), key=lambda s: (-s["attempts"], s["sitekey"]))
        ]
        await self._emit(progress_cb, progress)

        progress.phase = "packing"
        progress.message = "packing ZIP parts and building preview"
        await self._emit(progress_cb, progress)

        included_counts = count_kinds(tasks)
        site_counts: dict[str, int] = {}
        for task in tasks:
            site_counts[task.sitekey] = site_counts.get(task.sitekey, 0) + 1
        header_head = tasks[0].question if tasks else f"No tasks collected — {request.question or 'question batch'}"
        preview_header = [
            header_head,
            f"{types_string(tasks)}  ·  {len(tasks)}/{total} tasks  ·  {counts_line(included_counts)}",
        ]
        preview_path = job_dir / "preview.jpg"

        def render_preview(current_tasks: list[CollectedTask], header: list[str]) -> None:
            # Runs in a worker thread (video frame extraction + PIL rendering can
            # take seconds); the event loop must stay free for Discord interactions.
            try:
                build_batch_preview(job_dir, current_tasks, header, self.hsw, preview_path)
            except Exception as exc:
                log.warning("batch preview failed: %s", exc)
                try:
                    preview_path.write_bytes(make_contact_sheet(header, []))
                except Exception as exc2:
                    log.warning("preview header card failed: %s", exc2)
                    raise

        try:
            await asyncio.to_thread(render_preview, tasks, preview_header)
        except Exception:
            preview_path = None  # type: ignore[assignment]

        # Zipping 60 tasks can take several seconds of CPU/disk work: run it off
        # the event loop so button clicks, slash commands and heartbeats stay responsive.
        parts, included_tasks, skipped_pack = await asyncio.to_thread(
            pack_tasks_into_zips,
            job_dir,
            tasks,
            upload_limit_bytes=self.settings.upload_limit_bytes,
            max_parts=self.settings.discord_max_zip_parts,
        )
        # If packing dropped tasks, recompute preview header and progress counts.
        if len(included_tasks) != len(tasks):
            log.warning("packing dropped %d task(s); included=%d", len(tasks) - len(included_tasks), len(included_tasks))
            tasks = included_tasks
            included_counts = count_kinds(tasks)
            header_head = tasks[0].question if tasks else f"No tasks collected — {request.question or 'question batch'}"
            preview_header = [
                header_head,
                f"{types_string(tasks)}  ·  {len(tasks)}/{total} tasks  ·  {counts_line(included_counts)}",
            ]
            try:
                await asyncio.to_thread(render_preview, tasks, preview_header)
            except Exception:
                pass

        progress.phase = "ready"
        progress.accepted = len(tasks)
        progress.counts = included_counts
        progress.parts = len(parts)
        progress.zip_bytes = sum(p.size_bytes for p in parts)
        progress.elapsed = round(time.time() - progress.started_at, 1)
        progress.finished_at = time.time()
        progress.message = f"packed {len(tasks)} task(s) into {len(parts)} ZIP part(s)"
        await self._emit(progress_cb, progress)

        messages = compose_messages(
            request,
            progress.as_dict(),
            tasks,
            parts,
            preview_path,
            skipped_pack,
            reference_summary=reference_summary,
        )
        if reference_summary is not None:
            progress_dict = progress.as_dict()
            progress_dict["reference"] = reference_summary
        else:
            progress_dict = progress.as_dict()
        return BatchArtifacts(
            job_id=request.job_id,
            job_dir=job_dir,
            request=request,
            tasks=tasks,
            parts=parts,
            preview_path=preview_path if preview_path and preview_path.exists() else None,
            messages=messages,
            progress=progress_dict,
            skipped_tasks=skipped_pack,
            reference_summary=reference_summary,
        )

    async def deliver(self, artifacts: BatchArtifacts, channel: Any) -> list[Any]:
        """Send messages with preview + ZIP parts to a Discord channel, then delete everything."""
        import discord  # local import keeps CLI/tests lighter

        sent: list[Any] = []
        try:
            for msg in artifacts.messages:
                files = []
                for path in msg.get("files", []):
                    p = Path(path)
                    if p.is_file():
                        files.append(discord.File(str(p), filename=p.name))
                try:
                    embed = None
                    if msg.get("embed"):
                        try:
                            embed = discord.Embed.from_dict(msg["embed"])
                        except Exception as exc:
                            log.debug("delivery embed payload invalid; falling back to text: %s", exc)
                    if embed is not None:
                        sent.append(await channel.send(embed=embed, files=files))
                    else:
                        sent.append(await channel.send(content=msg["content"], files=files))
                finally:
                    for f in files:
                        try:
                            f.close()
                        except Exception:
                            pass
        finally:
            artifacts.cleanup()
        return sent


def cleanup_stale_temp(tmp_dir: Path, max_age_seconds: float | None = None) -> int:
    """Remove temp job/notify/setup directories (all if max_age is None)."""
    removed = 0
    for sub in ("jobs", "notify", "setup"):
        base = Path(tmp_dir) / sub
        if not base.is_dir():
            continue
        try:
            children = list(base.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if not child.is_dir():
                    continue
                if max_age_seconds is not None:
                    age = time.time() - child.stat().st_mtime
                    if age < max_age_seconds:
                        continue
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
            except OSError:
                continue
    return removed
