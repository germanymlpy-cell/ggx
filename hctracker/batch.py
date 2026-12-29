"""Batch orchestrator: one question per job -> one set of per-question ZIPs.

Rules implemented here:
  * Never mix questions in one batch/ZIP: every queued question is collected by
    its own `Collector.collect(CollectRequest(question=..., ...))` job, so its
    ZIPs contain only that question's tasks, its own info.json and preview.
  * Default quota per question: 60 tasks for normal questions (drag & drop +
    still area select) and 10 tasks for video questions (all formats video).
  * Auto batches queue only new/unreviewed questions: newly discovered
    non-baseline questions plus baseline questions that were reviewed as
    collectable (unreviewed baseline questions are skipped; `SOLVABLE_POLICY`
    is honored and fully model-solvable questions are skipped).
  * `/setup` + "Model can solve" buttons remain the review path; new variants
    of a known question stay collectable until reviewed.
  * Delivery is sequential via the usual progress message flow; ZIP parts are
    grouped per question (and capped by Discord's 10-attachment limit).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .collector import (
    DEFAULT_QUESTION_TOTAL,
    DEFAULT_VIDEO_TOTAL,
    BatchArtifacts,
    CollectRequest,
    Collector,
    question_is_video,
    question_quota,
)
from .storage import (
    BaseStorage,
    family_review_state,
)

log = logging.getLogger("hctracker.batch")

# Backwards-friendly alias: a "question" is video when its stored family is.
__all__ = [
    "BatchItem",
    "BatchRunner",
    "batch_item_request",
    "build_batch_items",
    "collect_question",
    "describe_batch_item",
    "question_is_video",
    "question_quota",
    "select_questions",
]


@dataclass
class BatchItem:
    """One queued question in a per-question batch."""

    question: str
    total: int
    is_video: bool
    family_id: str | None
    state: str
    page_url: str | None = None
    sitekey: str | None = None
    force: bool = False
    origin: str = "batch"


def _question_key(family: dict[str, Any]) -> str:
    return str(family.get("canonical") or "").strip().lower() or str(family.get("display_text") or "").strip().lower()


def _group_by_question(families: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group format families (click/drag/video) that share the same question."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for fam in families:
        if not isinstance(fam, dict):
            continue
        key = _question_key(fam)
        if key:
            groups.setdefault(key, []).append(fam)
    return list(groups.values())


def _group_sort_key(members: list[dict[str, Any]]) -> tuple[int, float, int]:
    return (
        0 if any(not f.get("is_baseline") for f in members) else 1,
        -max(float(f.get("last_seen_at") or 0) for f in members),
        -max(int(f.get("seen_count") or 0) for f in members),
    )


def select_questions(
    families: list[dict[str, Any]],
    *,
    include_baseline: bool = False,
    policy: str = "skip_solvable",
    include_reviewed: bool = True,
    limit: int | None = None,
    question_filter: str | None = None,
) -> list[list[dict[str, Any]]]:
    """Choose which question groups a batch should collect.

    Each returned entry is the list of stored format families that share the
    same question text. `include_baseline=False` (auto batches and `/collect`
    without a question) queues only:

      * newly discovered non-baseline questions (any format), unless every
        known variant is marked model-solvable under `skip_solvable`;
      * baseline questions that have at least one reviewed variant (reviewed
        as collectable, needs review, or mixed) — untouched baseline questions
        stay skipped.

    `question_filter` matches any format family's display text.
    """
    qf = (question_filter or "").strip().lower()
    groups = _group_by_question(families)
    groups.sort(key=_group_sort_key)
    out: list[list[dict[str, Any]]] = []
    for members in groups:
        states = [family_review_state(f) for f in members]
        is_new = any(not f.get("is_baseline") for f in members)
        if qf and not any(qf in str(f.get("display_text") or "").lower() for f in members):
            continue
        if not include_baseline and not is_new and all(st == "unreviewed" for st in states):
            # Baseline questions start unreviewed; only new questions or
            # baseline questions with a saved review decision are queued.
            continue
        if policy == "skip_solvable" and all(st == "solvable" for st in states):
            # Every known variant/format is model-solvable: skip the question.
            continue
        if not include_reviewed and any(st == "solvable" for st in states):
            continue
        if policy == "only_solvable" and not any(st == "solvable" for st in states):
            continue
        out.append(members)
        if limit is not None and len(out) >= limit:
            break
    return out


def _combined_state(states: list[str]) -> str:
    if states and all(st == states[0] for st in states):
        return states[0]
    if any(st in ("unreviewed", "needs_review") for st in states):
        return "needs_review"
    return "mixed"


def build_batch_items(
    families: list[dict[str, Any]],
    *,
    include_baseline: bool = False,
    policy: str = "skip_solvable",
    include_reviewed: bool = True,
    limit: int | None = None,
    question_filter: str | None = None,
    default: int = DEFAULT_QUESTION_TOTAL,
    video_default: int = DEFAULT_VIDEO_TOTAL,
) -> list[BatchItem]:
    items: list[BatchItem] = []
    for members in select_questions(
        families,
        include_baseline=include_baseline,
        policy=policy,
        include_reviewed=include_reviewed,
        limit=limit,
        question_filter=question_filter,
    ):
        # Prefer the non-baseline / most recently seen format family as anchor.
        rep = max(
            members,
            key=lambda f: (
                0 if f.get("is_baseline") else 1,
                float(f.get("last_seen_at") or 0),
                int(f.get("seen_count") or 0),
            ),
        )
        question = str(rep.get("display_text") or "").strip()
        if not question:
            raws = rep.get("raw_questions") or []
            question = str(raws[0]).strip() if raws else ""
        if not question:
            continue
        is_video = all(question_is_video(f) for f in members)
        total = int(video_default) if is_video else int(default)
        states = [family_review_state(f) for f in members]
        items.append(
            BatchItem(
                question=question,
                total=total,
                is_video=is_video,
                family_id=rep.get("id"),
                state=_combined_state(states),
            )
        )
    items.sort(key=lambda it: (it.total, it.question.lower()))  # faster 10-task video items first
    return items


def batch_item_request(
    item: BatchItem,
    *,
    origin: str = "batch",
    requested_by: str | None = None,
    channel_id: str | None = None,
    force: bool | None = None,
    sitekey: str | None = None,
    drag_drop_cap: int | None = None,
    video_cap: int | None = None,
    parallel_workers: int = 1,
) -> CollectRequest:
    return CollectRequest(
        total=item.total,
        question=item.question,
        family_id=item.family_id,
        origin=origin,
        requested_by=requested_by,
        channel_id=channel_id,
        force=item.force if force is None else bool(force),
        sitekey=sitekey if sitekey is not None else item.sitekey,
        drag_drop_cap=drag_drop_cap,
        video_cap=video_cap,
        parallel_workers=parallel_workers,
    )


class BatchRunner:
    """Runs queued questions sequentially through the Collector."""

    def __init__(self, collector: Collector, storage: BaseStorage) -> None:
        self.collector = collector
        self.storage = storage
        self.current: BatchItem | None = None
        self.done: list[dict[str, Any]] = []
        self.queue: list[BatchItem] = []

    async def refresh_queue(
        self,
        *,
        include_baseline: bool = False,
        policy: str | None = None,
        limit: int | None = None,
        question_filter: str | None = None,
        default: int = DEFAULT_QUESTION_TOTAL,
        video_default: int = DEFAULT_VIDEO_TOTAL,
    ) -> list[BatchItem]:
        pol = policy or getattr(self.collector.settings, "solvable_policy", "skip_solvable")
        families = await self.storage.list_families(limit=1000, include_baseline=True)
        already = {str(d.get("question", "")).lower() for d in self.done}
        items = [
            it
            for it in build_batch_items(
                families,
                include_baseline=include_baseline,
                policy=pol,
                limit=limit,
                question_filter=question_filter,
                default=default,
                video_default=video_default,
            )
            if it.question.lower() not in already
        ]
        self.queue = items
        return items

    def progress_snapshot(self) -> dict[str, Any]:
        return {
            "queue": [it.question for it in self.queue[:20]],
            "current": self.current.question if self.current else None,
            "done": list(self.done),
        }


async def collect_question(
    collector: Collector,
    question: str,
    *,
    total: int | None = None,
    is_video: bool = False,
    origin: str = "batch",
    requested_by: str | None = None,
    channel_id: str | None = None,
    force: bool = False,
    sitekey: str | None = None,
    family_id: str | None = None,
    progress_cb: Any = None,
    parallel_workers: int = 1,
) -> BatchArtifacts:
    """Collect exactly one question (its own ZIPs, never mixed with others)."""
    if total is None:
        total = DEFAULT_VIDEO_TOTAL if is_video else DEFAULT_QUESTION_TOTAL
    req = CollectRequest(
        total=int(total),
        question=question,
        family_id=family_id,
        origin=origin,
        requested_by=requested_by,
        channel_id=channel_id,
        force=force,
        sitekey=sitekey,
        parallel_workers=parallel_workers,
    )
    return await collector.collect(req, progress_cb=progress_cb)


def describe_batch_item(item: BatchItem) -> str:
    kind = "video" if item.is_video else "question"
    return f"{item.question} — {item.total} tasks ({kind}, state: {item.state})"
