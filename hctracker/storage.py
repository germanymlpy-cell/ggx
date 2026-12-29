"""Persistent storage: SQLite by default, optional MongoDB Atlas.

Stores only text metadata (families, observations, subscriptions, batch
history). Downloaded media and ZIPs never touch the database or disk
long-term; they are deleted right after the Discord upload.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .catalog import CATALOG_VERSION, baseline_entries
from .config import Settings
from .models import Challenge
from .normalize import (
    canonicalize_question,
    challenge_fingerprint,
    is_allowed_type,
    kind_from,
    question_similarity,
)
from .variants import VariantInfo, build_variant

log = logging.getLogger("hctracker.storage")

MATCH_THRESHOLD = 0.86
MAX_MATCH_KEYS = 24
MAX_RAW_QUESTIONS = 10
MAX_SOURCES = 30
MAX_OBSERVATIONS = 3000
MAX_BATCHES = 30
MAX_VARIANTS = 24

SOLVABLE_POLICIES = ("skip_solvable", "only_solvable", "off")


@dataclass
class ProcessResult:
    """Outcome of storing one observed challenge."""

    family: dict[str, Any]
    is_new: bool
    is_new_variant: bool
    variant_key: str
    variant_descriptor: str
    covered_before: bool = False  # True if an existing solvable=True review already covered this variant


# ── solvability / variant helpers (shared by storage, collector, bot) ────


def family_variants(family: dict[str, Any] | None) -> dict[str, Any]:
    if not family:
        return {}
    variants = family.get("variants")
    return variants if isinstance(variants, dict) else {}


def variant_solvable_state(family: dict[str, Any] | None, variant_key: str | None) -> bool | None:
    """Per-variant solvability decision: True, False or None (unreviewed).

    New structural variants never inherit a family-level True decision; they
    stay unreviewed (and therefore collectable) until explicitly reviewed.
    Legacy families without variant entries fall back to the family flag.
    """
    if not family:
        return None
    if variant_key:
        entry = family_variants(family).get(variant_key)
        if isinstance(entry, dict) and "solvable" in entry:
            val = entry.get("solvable")
            return None if val is None else bool(val)
        if family.get("solvable") is True and variant_key in set(family.get("reviewed_variant_keys") or []):
            return True
    variants = family_variants(family)
    if not variants:
        val = family.get("solvable")
        return None if val is None else bool(val)
    return None


def review_covers_variant(family: dict[str, Any] | None, variant_key: str | None) -> bool:
    """True only when this exact variant was reviewed and marked model-solvable."""
    if not family or not variant_key:
        return False
    return variant_solvable_state(family, variant_key) is True


def variant_review_states(family: dict[str, Any]) -> dict[str, bool | None]:
    return {key: variant_solvable_state(family, key) for key in family_variants(family)}


def family_review_state(family: dict[str, Any]) -> str:
    """One of: unreviewed, needs_review, solvable, unsolvable, mixed."""
    variants = family_variants(family)
    if variants:
        states = list(variant_review_states(family).values())
        if all(v is None for v in states):
            return "unreviewed"
        if any(v is None for v in states):
            return "needs_review"
        if all(v is True for v in states):
            return "solvable"
        if all(v is False for v in states):
            return "unsolvable"
        return "mixed"
    solvable = family.get("solvable")
    if solvable is None:
        return "unreviewed"
    if solvable is False:
        return "unsolvable"
    return "solvable"


REVIEW_STATES = ("unreviewed", "needs_review", "solvable", "unsolvable", "mixed")


def review_state_matches(state: str, want: str | None) -> bool:
    if not want:
        return True
    if want == "pending":
        return state in ("unreviewed", "needs_review")
    if want == "reviewed":
        return state in ("solvable", "unsolvable", "mixed")
    if want == "collectable":
        # Variants that "skip_solvable" does NOT skip.
        return state != "solvable"
    return state == want


def policy_skips_family(family: dict[str, Any] | None, variant_key: str | None, policy: str | None) -> bool:
    """Whether the collection policy excludes this challenge/variant."""
    if not policy or policy == "off" or family is None:
        return False
    solvable = variant_solvable_state(family, variant_key)
    if policy == "skip_solvable":
        # Only model-solvable variants are skipped; unreviewed/new variants and
        # non-solvable ones keep being collected.
        return solvable is True
    if policy == "only_solvable":
        return solvable is not True
    return False


def _sync_family_summary(family: dict[str, Any]) -> None:
    """Recompute family-level flags from variant-level decisions."""
    variants = family_variants(family)
    if not variants:
        return
    states = [variant_solvable_state(family, key) for key in variants]
    family["reviewed_variant_keys"] = [key for key, st in zip(variants.keys(), states) if st is True]
    if all(st is True for st in states):
        family["solvable"] = True
    elif all(st is False for st in states):
        family["solvable"] = False
    else:
        # Unreviewed or mixed variants: no single family-level decision.
        family["solvable"] = None


def _apply_variant(family: dict[str, Any], variant: VariantInfo, now: float) -> bool:
    """Record a variant observation. Returns True if this variant key is new."""
    variants = family.get("variants")
    if not isinstance(variants, dict):
        variants = {}
        family["variants"] = variants
    entry = variants.get(variant.key)
    if entry is not None:
        entry["last_seen_at"] = max(float(entry.get("last_seen_at") or 0), now)
        entry["seen_count"] = int(entry.get("seen_count") or 0) + 1
        if variant.descriptor:
            entry["descriptor"] = variant.descriptor
        entry.setdefault("solvable", None)
        return False
    # Bound the number of tracked variants (keep reviewed ones first, then most recent).
    if len(variants) >= MAX_VARIANTS:
        removable = [k for k, v in variants.items() if (v or {}).get("solvable") is None]
        if removable:
            oldest = min(removable, key=lambda k: float((variants.get(k) or {}).get("last_seen_at") or 0))
        else:
            oldest = min(variants, key=lambda k: float((variants.get(k) or {}).get("last_seen_at") or 0))
        variants.pop(oldest, None)
    variants[variant.key] = {
        "key": variant.key,
        "descriptor": variant.descriptor,
        "signature": variant.signature,
        "first_seen_at": now,
        "last_seen_at": now,
        "seen_count": 1,
        "solvable": None,
        "solvable_at": None,
        "solvable_by": None,
    }
    return True


def family_id_for(request_type: str, is_video: bool, canonical: str) -> str:
    raw = f"{request_type}|{int(bool(is_video))}|{canonical}".encode("utf-8")
    return "fam_" + hashlib.sha1(raw).hexdigest()[:20]


def family_match_keys(family: dict[str, Any]) -> list[str]:
    keys = family.get("match_keys") or []
    if not keys:
        keys = [family.get("canonical", "")]
    return [k for k in keys if k]


def match_family_in_list(
    families: list[dict[str, Any]],
    request_type: str,
    is_video: bool,
    canonical: str,
    threshold: float = MATCH_THRESHOLD,
) -> tuple[dict[str, Any] | None, float]:
    """Exact-or-fuzzy match inside a request_type + is_video bucket."""
    best: dict[str, Any] | None = None
    best_score = 0.0
    for fam in families:
        if fam.get("request_type") != request_type or bool(fam.get("is_video")) != bool(is_video):
            continue
        for key in family_match_keys(fam):
            score = question_similarity(canonical, key)
            if score > best_score:
                best, best_score = fam, score
                if score == 1.0:
                    return fam, 1.0
    if best is not None and best_score >= threshold:
        return best, best_score
    return None, best_score


def find_family_for_question(
    families: list[dict[str, Any]], question: str, threshold: float = MATCH_THRESHOLD
) -> tuple[dict[str, Any] | None, float]:
    """Find the family that best represents a free-text question (any kind)."""
    q_canon = canonicalize_question(question)
    if not q_canon:
        return None, 0.0
    best: dict[str, Any] | None = None
    best_score = 0.0
    for fam in families:
        for key in family_match_keys(fam):
            score = question_similarity(q_canon, key)
            if score > best_score:
                best, best_score = fam, score
                if score == 1.0:
                    return fam, 1.0
    if best is not None and best_score >= threshold:
        return best, best_score
    return None, best_score


def _loads_dict(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _loads_list(raw: Any) -> list[Any]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, list) else []
    except Exception:
        return []


def _unique(items: list[str], limit: int = MAX_MATCH_KEYS) -> list[str]:
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def _add_source(sources: list[dict[str, Any]], source: dict[str, Any]) -> None:
    sitekey = source.get("sitekey")
    host = source.get("host")
    if not sitekey:
        return
    for existing in sources:
        if existing.get("sitekey") == sitekey and existing.get("host") == host:
            return
    if len(sources) < MAX_SOURCES:
        sources.append({"sitekey": sitekey, "host": host, "label": source.get("label", "")})


def _new_family(
    *,
    display_text: str,
    canonical: str,
    match_keys: list[str],
    request_type: str,
    is_video: bool,
    is_baseline: bool,
    now: float,
    source: dict[str, Any] | None = None,
    raw_questions: list[str] | None = None,
) -> dict[str, Any]:
    fid = family_id_for(request_type, is_video, canonical)
    sources: list[dict[str, Any]] = []
    if source:
        _add_source(sources, source)
    return {
        "id": fid,
        "fingerprint": challenge_fingerprint(canonical, is_video),
        "display_text": display_text,
        "canonical": canonical,
        "match_keys": _unique([canonical] + list(match_keys)),
        "request_type": request_type,
        "is_video": bool(is_video),
        "kind": kind_from(request_type, bool(is_video)),
        "is_baseline": bool(is_baseline),
        "first_seen_at": now,
        "last_seen_at": now,
        "seen_count": 1,
        "sources": sources,
        "raw_questions": _unique(raw_questions or [display_text], MAX_RAW_QUESTIONS),
        "solvable": None,
        "solvable_at": None,
        "solvable_by": None,
        "variants": {},
        "reviewed_variant_keys": [],
    }


def _apply_observation(family: dict[str, Any], challenge: Challenge, now: float) -> None:
    family["last_seen_at"] = max(float(family.get("last_seen_at") or 0), now)
    family["seen_count"] = int(family.get("seen_count") or 0) + 1
    _add_source(family.setdefault("sources", []), challenge.source())
    keys = list(family.get("match_keys") or [])
    if challenge.canonical and challenge.canonical not in keys and len(keys) < MAX_MATCH_KEYS:
        keys.append(challenge.canonical)
    family["match_keys"] = keys
    raws = list(family.get("raw_questions") or [])
    if challenge.question and challenge.question not in raws and len(raws) < MAX_RAW_QUESTIONS:
        raws.append(challenge.question)
    family["raw_questions"] = raws


def _merge_baseline(family: dict[str, Any], entry: dict[str, Any], aliases: list[str]) -> bool:
    changed = False
    keys = list(family.get("match_keys") or [])
    for alias in aliases:
        if alias and alias not in keys and len(keys) < MAX_MATCH_KEYS:
            keys.append(alias)
            changed = True
    family["match_keys"] = keys
    if not family.get("is_baseline"):
        family["is_baseline"] = True
        changed = True
    raws = list(family.get("raw_questions") or [])
    for alias in aliases:
        if alias and alias not in raws and len(raws) < MAX_RAW_QUESTIONS:
            raws.append(alias)
            changed = True
    family["raw_questions"] = raws
    return changed


class BaseStorage:
    kind = "base"

    async def init(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover
        pass

    async def seed_baseline(self, force: bool = False) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    async def process_challenge(self, challenge: Challenge) -> ProcessResult:  # pragma: no cover
        raise NotImplementedError

    async def set_family_solvable(self, family_id: str, solvable: bool, by: str) -> dict[str, Any] | None:  # pragma: no cover
        raise NotImplementedError

    async def set_variant_solvable(
        self, family_id: str, variant_key: str, solvable: bool, by: str
    ) -> dict[str, Any] | None:  # pragma: no cover
        raise NotImplementedError

    async def record_observation(self, challenge: Challenge, family_id: str, is_new: bool) -> None:  # pragma: no cover
        raise NotImplementedError

    async def list_families(
        self,
        limit: int = 20,
        *,
        include_baseline: bool = False,
        order: str = "first_seen",
        review_state: str | None = None,
    ) -> list[dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError

    async def get_family(self, family_id: str) -> dict[str, Any] | None:  # pragma: no cover
        raise NotImplementedError

    async def add_subscription(self, channel_id: str, guild_id: str | None, added_by: str) -> None:  # pragma: no cover
        raise NotImplementedError

    async def remove_subscription(self, channel_id: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    async def list_subscriptions(self) -> list[dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError

    async def kv_get(self, key: str) -> str | None:  # pragma: no cover
        raise NotImplementedError

    async def kv_set(self, key: str, value: str) -> None:  # pragma: no cover
        raise NotImplementedError

    async def add_batch_record(self, record: dict[str, Any]) -> None:  # pragma: no cover
        raise NotImplementedError

    async def list_batch_records(self, limit: int = 10) -> list[dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError

    async def stats(self) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError


class SQLiteStorage(BaseStorage):
    kind = "sqlite"

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS families (
                id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                display_text TEXT NOT NULL,
                canonical TEXT NOT NULL,
                match_keys TEXT NOT NULL,
                request_type TEXT NOT NULL,
                is_video INTEGER NOT NULL,
                kind TEXT NOT NULL,
                is_baseline INTEGER NOT NULL DEFAULT 0,
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                seen_count INTEGER NOT NULL DEFAULT 1,
                sources TEXT NOT NULL DEFAULT '[]',
                raw_questions TEXT NOT NULL DEFAULT '[]',
                solvable INTEGER,
                solvable_at REAL,
                solvable_by TEXT,
                variants TEXT NOT NULL DEFAULT '{}',
                reviewed_variant_keys TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS idx_families_bucket ON families(request_type, is_video);
            CREATE INDEX IF NOT EXISTS idx_families_first ON families(first_seen_at);
            CREATE TABLE IF NOT EXISTS observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                sitekey TEXT,
                host TEXT,
                request_type TEXT,
                is_video INTEGER,
                kind TEXT,
                question TEXT,
                canonical TEXT,
                family_id TEXT,
                is_new INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_obs_ts ON observations(ts);
            CREATE TABLE IF NOT EXISTS kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS subscriptions (
                channel_id TEXT PRIMARY KEY,
                guild_id TEXT,
                added_by TEXT,
                added_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                data TEXT NOT NULL
            );
            """
        )
        # Lightweight migration for databases created by older versions.
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(families)").fetchall()}
        for col, ddl in (
            ("solvable", "INTEGER"),
            ("solvable_at", "REAL"),
            ("solvable_by", "TEXT"),
            ("variants", "TEXT NOT NULL DEFAULT '{}'"),
            ("reviewed_variant_keys", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE families ADD COLUMN {col} {ddl}")
        conn.commit()
        self._conn = conn

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("storage not initialised")
        return self._conn

    @staticmethod
    def _row_to_family(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "fingerprint": row["fingerprint"],
            "display_text": row["display_text"],
            "canonical": row["canonical"],
            "match_keys": json.loads(row["match_keys"] or "[]"),
            "request_type": row["request_type"],
            "is_video": bool(row["is_video"]),
            "kind": row["kind"],
            "is_baseline": bool(row["is_baseline"]),
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
            "seen_count": row["seen_count"],
            "sources": json.loads(row["sources"] or "[]"),
            "raw_questions": json.loads(row["raw_questions"] or "[]"),
            "solvable": None if row["solvable"] is None else bool(row["solvable"]),
            "solvable_at": row["solvable_at"],
            "solvable_by": row["solvable_by"],
            "variants": _loads_dict(row["variants"]),
            "reviewed_variant_keys": _loads_list(row["reviewed_variant_keys"]),
        }

    def _upsert_family(self, fam: dict[str, Any]) -> None:
        conn = self._require()
        solvable = fam.get("solvable")
        conn.execute(
            """
            INSERT INTO families (
                id, fingerprint, display_text, canonical, match_keys, request_type,
                is_video, kind, is_baseline, first_seen_at, last_seen_at, seen_count,
                sources, raw_questions, solvable, solvable_at, solvable_by, variants,
                reviewed_variant_keys
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                fingerprint=excluded.fingerprint,
                display_text=excluded.display_text,
                canonical=excluded.canonical,
                match_keys=excluded.match_keys,
                request_type=excluded.request_type,
                is_video=excluded.is_video,
                kind=excluded.kind,
                is_baseline=excluded.is_baseline,
                first_seen_at=excluded.first_seen_at,
                last_seen_at=excluded.last_seen_at,
                seen_count=excluded.seen_count,
                sources=excluded.sources,
                raw_questions=excluded.raw_questions,
                solvable=excluded.solvable,
                solvable_at=excluded.solvable_at,
                solvable_by=excluded.solvable_by,
                variants=excluded.variants,
                reviewed_variant_keys=excluded.reviewed_variant_keys
            """,
            (
                fam["id"],
                fam["fingerprint"],
                fam["display_text"],
                fam["canonical"],
                json.dumps(fam["match_keys"]),
                fam["request_type"],
                1 if fam["is_video"] else 0,
                fam["kind"],
                1 if fam["is_baseline"] else 0,
                fam["first_seen_at"],
                fam["last_seen_at"],
                fam["seen_count"],
                json.dumps(fam["sources"]),
                json.dumps(fam["raw_questions"]),
                None if solvable is None else (1 if solvable else 0),
                fam.get("solvable_at"),
                fam.get("solvable_by"),
                json.dumps(fam.get("variants") or {}),
                json.dumps(fam.get("reviewed_variant_keys") or []),
            ),
        )

    def _all_families_sync(self) -> list[dict[str, Any]]:
        conn = self._require()
        rows = conn.execute("SELECT * FROM families").fetchall()
        return [self._row_to_family(r) for r in rows]

    async def seed_baseline(self, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            conn = self._require()
            row = conn.execute("SELECT value FROM kv WHERE key='catalog_version'").fetchone()
            current_version = row["value"] if row else None
            if not force and current_version == str(CATALOG_VERSION):
                total = conn.execute("SELECT COUNT(*) AS n FROM families").fetchone()["n"]
                return {"skipped": True, "added": 0, "merged": 0, "families": total, "catalog_version": CATALOG_VERSION}

            families = self._all_families_sync()
            now = time.time()
            added = merged = 0
            for entry in baseline_entries():
                aliases = [canonicalize_question(a) for a in entry["aliases"]]
                aliases = _unique([a for a in aliases if a], 48)
                primary_canon = canonicalize_question(entry["display_text"])
                req_type = entry["request_type"]
                is_video = bool(entry["is_video"])
                existing, _score = match_family_in_list(families, req_type, is_video, primary_canon)
                if existing is None:
                    # Also merge when any alias matches exactly (avoids duplicate baseline families).
                    for fam in families:
                        if fam["request_type"] != req_type or bool(fam["is_video"]) != is_video:
                            continue
                        if set(family_match_keys(fam)) & set(aliases):
                            existing = fam
                            break
                if existing is not None:
                    if _merge_baseline(existing, entry, entry["aliases"] + aliases):
                        self._upsert_family(existing)
                    merged += 1
                else:
                    fam = _new_family(
                        display_text=entry["display_text"],
                        canonical=primary_canon,
                        match_keys=aliases,
                        request_type=req_type,
                        is_video=is_video,
                        is_baseline=True,
                        now=now,
                        source={"sitekey": "baseline", "host": "catalog", "label": "Public prompt list"},
                        raw_questions=entry["aliases"],
                    )
                    families.append(fam)
                    self._upsert_family(fam)
                    added += 1
            conn.execute(
                "INSERT INTO kv(key, value) VALUES('catalog_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(CATALOG_VERSION),),
            )
            conn.commit()
            total = conn.execute("SELECT COUNT(*) AS n FROM families").fetchone()["n"]
            return {"skipped": False, "added": added, "merged": merged, "families": total, "catalog_version": CATALOG_VERSION}

    async def process_challenge(self, challenge: Challenge) -> ProcessResult:
        if not is_allowed_type(challenge.request_type):
            raise ValueError(f"type not tracked: {challenge.request_type}")
        variant = build_variant(challenge)
        async with self._lock:
            conn = self._require()
            families = self._all_families_sync()
            matched, _score = match_family_in_list(
                families, challenge.request_type, challenge.is_video, challenge.canonical
            )
            now = time.time()
            if matched is not None:
                covered_before = review_covers_variant(matched, variant.key)
                _apply_observation(matched, challenge, now)
                is_new_variant = _apply_variant(matched, variant, now)
                self._upsert_family(matched)
                conn.commit()
                return ProcessResult(matched, False, is_new_variant, variant.key, variant.descriptor, covered_before)
            fam = _new_family(
                display_text=challenge.question,
                canonical=challenge.canonical,
                match_keys=[challenge.canonical],
                request_type=challenge.request_type,
                is_video=challenge.is_video,
                is_baseline=False,
                now=now,
                source=challenge.source(),
                raw_questions=[challenge.question],
            )
            # Guard against a rare fingerprint collision.
            if any(f["id"] == fam["id"] for f in families):
                fam["id"] = fam["id"] + "_" + hashlib.sha1(f"{now}".encode()).hexdigest()[:4]
            _apply_variant(fam, variant, now)
            self._upsert_family(fam)
            conn.commit()
            return ProcessResult(fam, True, True, variant.key, variant.descriptor, False)

    async def set_family_solvable(self, family_id: str, solvable: bool, by: str) -> dict[str, Any] | None:
        """Bulk decision: apply to every currently known variant of the family."""
        async with self._lock:
            conn = self._require()
            row = conn.execute("SELECT * FROM families WHERE id = ?", (family_id,)).fetchone()
            if row is None:
                return None
            fam = self._row_to_family(row)
            now = time.time()
            for entry in family_variants(fam).values():
                if isinstance(entry, dict):
                    entry["solvable"] = bool(solvable)
                    entry["solvable_at"] = now
                    entry["solvable_by"] = str(by)
            fam["solvable"] = bool(solvable)
            fam["solvable_at"] = now
            fam["solvable_by"] = str(by)
            fam["reviewed_variant_keys"] = list(family_variants(fam).keys()) if solvable else []
            self._upsert_family(fam)
            conn.commit()
            return fam

    async def set_variant_solvable(
        self, family_id: str, variant_key: str, solvable: bool, by: str
    ) -> dict[str, Any] | None:
        """Per-variant (question + structural format) solvability decision."""
        async with self._lock:
            conn = self._require()
            row = conn.execute("SELECT * FROM families WHERE id = ?", (family_id,)).fetchone()
            if row is None:
                return None
            fam = self._row_to_family(row)
            variants = fam.setdefault("variants", {})
            entry = variants.get(variant_key) if isinstance(variants, dict) else None
            if not isinstance(entry, dict):
                # Variant not tracked yet (e.g. decision from an older alert) — create it.
                entry = {"key": variant_key, "descriptor": "", "signature": {}, "first_seen_at": time.time(),
                         "last_seen_at": time.time(), "seen_count": 0}
                variants[variant_key] = entry
            now = time.time()
            entry["solvable"] = bool(solvable)
            entry["solvable_at"] = now
            entry["solvable_by"] = str(by)
            _sync_family_summary(fam)
            fam["solvable_at"] = now
            fam["solvable_by"] = str(by)
            self._upsert_family(fam)
            conn.commit()
            return fam

    async def record_observation(self, challenge: Challenge, family_id: str, is_new: bool) -> None:
        async with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO observations(ts, sitekey, host, request_type, is_video, kind, question, canonical, family_id, is_new) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    challenge.sitekey,
                    challenge.host,
                    challenge.request_type,
                    1 if challenge.is_video else 0,
                    challenge.kind,
                    challenge.question,
                    challenge.canonical,
                    family_id,
                    1 if is_new else 0,
                ),
            )
            count = conn.execute("SELECT COUNT(*) AS n FROM observations").fetchone()["n"]
            if count > MAX_OBSERVATIONS + 200:
                conn.execute(
                    "DELETE FROM observations WHERE id IN "
                    "(SELECT id FROM observations ORDER BY id DESC LIMIT -1 OFFSET ?)",
                    (MAX_OBSERVATIONS,),
                )
            conn.commit()

    async def list_families(
        self,
        limit: int = 20,
        *,
        include_baseline: bool = False,
        order: str = "first_seen",
        review_state: str | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            conn = self._require()
            col = "last_seen_at" if order == "last_seen" else "first_seen_at"
            where = "" if include_baseline else "WHERE is_baseline = 0"
            lim = max(1, min(int(limit), 1000))
            if not review_state:
                rows = conn.execute(
                    f"SELECT * FROM families {where} ORDER BY {col} DESC, seen_count DESC LIMIT ?",
                    (lim,),
                ).fetchall()
                return [self._row_to_family(r) for r in rows]
            rows = conn.execute(
                f"SELECT * FROM families {where} ORDER BY {col} DESC, seen_count DESC LIMIT 5000"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                fam = self._row_to_family(r)
                if review_state_matches(family_review_state(fam), review_state):
                    out.append(fam)
                    if len(out) >= lim:
                        break
            return out

    async def get_family(self, family_id: str) -> dict[str, Any] | None:
        async with self._lock:
            conn = self._require()
            row = conn.execute("SELECT * FROM families WHERE id = ?", (family_id,)).fetchone()
            return self._row_to_family(row) if row else None

    async def add_subscription(self, channel_id: str, guild_id: str | None, added_by: str) -> None:
        async with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO subscriptions(channel_id, guild_id, added_by, added_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET guild_id=excluded.guild_id, added_by=excluded.added_by, added_at=excluded.added_at",
                (str(channel_id), str(guild_id) if guild_id else None, str(added_by), time.time()),
            )
            conn.commit()

    async def remove_subscription(self, channel_id: str) -> bool:
        async with self._lock:
            conn = self._require()
            cur = conn.execute("DELETE FROM subscriptions WHERE channel_id = ?", (str(channel_id),))
            conn.commit()
            return cur.rowcount > 0

    async def list_subscriptions(self) -> list[dict[str, Any]]:
        async with self._lock:
            conn = self._require()
            rows = conn.execute("SELECT * FROM subscriptions ORDER BY added_at ASC").fetchall()
            return [dict(r) for r in rows]

    async def kv_get(self, key: str) -> str | None:
        async with self._lock:
            conn = self._require()
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    async def kv_set(self, key: str, value: str) -> None:
        async with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            conn.commit()

    async def add_batch_record(self, record: dict[str, Any]) -> None:
        async with self._lock:
            conn = self._require()
            conn.execute(
                "INSERT INTO batches(id, created_at, data) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET created_at=excluded.created_at, data=excluded.data",
                (str(record["id"]), float(record.get("created_at") or time.time()), json.dumps(record)),
            )
            conn.execute(
                "DELETE FROM batches WHERE id IN (SELECT id FROM batches ORDER BY created_at DESC LIMIT -1 OFFSET ?)",
                (MAX_BATCHES,),
            )
            conn.commit()

    async def list_batch_records(self, limit: int = 10) -> list[dict[str, Any]]:
        async with self._lock:
            conn = self._require()
            rows = conn.execute(
                "SELECT data FROM batches ORDER BY created_at DESC LIMIT ?", (max(1, int(limit)),)
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    out.append(json.loads(row["data"]))
                except Exception:
                    pass
            return out

    async def stats(self) -> dict[str, Any]:
        async with self._lock:
            conn = self._require()
            families = self._all_families_sync()
            observations = conn.execute("SELECT COUNT(*) AS n FROM observations").fetchone()["n"]
            subscriptions = conn.execute("SELECT COUNT(*) AS n FROM subscriptions").fetchone()["n"]
            batches = conn.execute("SELECT COUNT(*) AS n FROM batches").fetchone()["n"]
            version_row = conn.execute("SELECT value FROM kv WHERE key='catalog_version'").fetchone()
            summary = _summarize_families(families)
            summary.update(
                {
                    "backend": self.kind,
                    "observations": observations,
                    "subscriptions": subscriptions,
                    "batches": batches,
                    "catalog_version": version_row["value"] if version_row else None,
                }
            )
            return summary


def _summarize_families(families: list[dict[str, Any]]) -> dict[str, Any]:
    new_fams = [f for f in families if not f.get("is_baseline")]
    baseline = [f for f in families if f.get("is_baseline")]
    kind_counts: dict[str, int] = {}
    review_counts = {state: 0 for state in REVIEW_STATES}
    variants_total = 0
    variants_reviewed = 0
    for fam in new_fams:
        kind_counts[fam.get("kind") or "unknown"] = kind_counts.get(fam.get("kind") or "unknown", 0) + 1
        review_counts[family_review_state(fam)] += 1
        variants = family_variants(fam)
        variants_total += len(variants)
        variants_reviewed += sum(1 for v in variants.values() if isinstance(v, dict) and v.get("solvable") is not None)
    return {
        "families_total": len(families),
        "families_new": len(new_fams),
        "families_baseline": len(baseline),
        "new_by_kind": kind_counts,
        "review_unreviewed": review_counts["unreviewed"],
        "review_solvable": review_counts["solvable"],
        "review_unsolvable": review_counts["unsolvable"],
        "review_needs_review": review_counts["needs_review"],
        "review_mixed": review_counts["mixed"],
        "review_pending": review_counts["unreviewed"] + review_counts["needs_review"],
        "variants_total": variants_total,
        "variants_reviewed": variants_reviewed,
    }


class MongoStorage(BaseStorage):
    kind = "mongodb"

    def __init__(self, uri: str, db_name: str) -> None:
        self.uri = uri
        self.db_name = db_name
        self._client: Any = None
        self._db: Any = None
        self._lock = asyncio.Lock()
        self._obs_writes = 0

    async def init(self) -> None:
        from pymongo import AsyncMongoClient

        client = AsyncMongoClient(
            self.uri,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
        )
        await client.admin.command("ping")
        self._client = client
        self._db = client[self.db_name]
        await self._db.families.create_index([("first_seen_at", -1)])
        await self._db.families.create_index([("request_type", 1), ("is_video", 1)])
        await self._db.observations.create_index([("ts", -1)])
        await self._db.subscriptions.create_index([("added_at", 1)])
        log.info("MongoDB storage ready (db=%s)", self.db_name)

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.close()
            except Exception:
                pass
            self._client = None
            self._db = None

    def _require_db(self):
        if self._db is None:
            raise RuntimeError("Mongo storage not initialised")
        return self._db

    @staticmethod
    def _doc_to_family(doc: dict[str, Any]) -> dict[str, Any]:
        fam = dict(doc)
        fam["id"] = fam.pop("_id")
        fam.setdefault("solvable", None)
        fam.setdefault("solvable_at", None)
        fam.setdefault("solvable_by", None)
        fam.setdefault("variants", {})
        fam.setdefault("reviewed_variant_keys", [])
        return fam

    @staticmethod
    def _family_to_doc(fam: dict[str, Any]) -> dict[str, Any]:
        doc = dict(fam)
        doc["_id"] = doc.pop("id")
        return doc

    async def _all_families(self) -> list[dict[str, Any]]:
        db = self._require_db()
        docs = await db.families.find({}).to_list(length=None)
        return [self._doc_to_family(d) for d in docs]

    async def seed_baseline(self, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            db = self._require_db()
            kv = await db.kv.find_one({"_id": "catalog_version"})
            current_version = kv.get("value") if kv else None
            if not force and current_version == str(CATALOG_VERSION):
                total = await db.families.count_documents({})
                return {"skipped": True, "added": 0, "merged": 0, "families": total, "catalog_version": CATALOG_VERSION}
            families = await self._all_families()
            now = time.time()
            added = merged = 0
            for entry in baseline_entries():
                aliases = [canonicalize_question(a) for a in entry["aliases"]]
                aliases = _unique([a for a in aliases if a], 48)
                primary_canon = canonicalize_question(entry["display_text"])
                req_type = entry["request_type"]
                is_video = bool(entry["is_video"])
                existing, _score = match_family_in_list(families, req_type, is_video, primary_canon)
                if existing is None:
                    for fam in families:
                        if fam["request_type"] != req_type or bool(fam["is_video"]) != is_video:
                            continue
                        if set(family_match_keys(fam)) & set(aliases):
                            existing = fam
                            break
                if existing is not None:
                    if _merge_baseline(existing, entry, entry["aliases"] + aliases):
                        await db.families.replace_one({"_id": existing["id"]}, self._family_to_doc(existing), upsert=True)
                    merged += 1
                else:
                    fam = _new_family(
                        display_text=entry["display_text"],
                        canonical=primary_canon,
                        match_keys=aliases,
                        request_type=req_type,
                        is_video=is_video,
                        is_baseline=True,
                        now=now,
                        source={"sitekey": "baseline", "host": "catalog", "label": "Public prompt list"},
                        raw_questions=entry["aliases"],
                    )
                    families.append(fam)
                    await db.families.insert_one(self._family_to_doc(fam))
                    added += 1
            await db.kv.replace_one(
                {"_id": "catalog_version"}, {"_id": "catalog_version", "value": str(CATALOG_VERSION)}, upsert=True
            )
            total = await db.families.count_documents({})
            return {"skipped": False, "added": added, "merged": merged, "families": total, "catalog_version": CATALOG_VERSION}

    async def process_challenge(self, challenge: Challenge) -> ProcessResult:
        if not is_allowed_type(challenge.request_type):
            raise ValueError(f"type not tracked: {challenge.request_type}")
        variant = build_variant(challenge)
        async with self._lock:
            db = self._require_db()
            families = await self._all_families()
            matched, _score = match_family_in_list(
                families, challenge.request_type, challenge.is_video, challenge.canonical
            )
            now = time.time()
            if matched is not None:
                covered_before = review_covers_variant(matched, variant.key)
                _apply_observation(matched, challenge, now)
                is_new_variant = _apply_variant(matched, variant, now)
                await db.families.replace_one({"_id": matched["id"]}, self._family_to_doc(matched), upsert=True)
                return ProcessResult(matched, False, is_new_variant, variant.key, variant.descriptor, covered_before)
            fam = _new_family(
                display_text=challenge.question,
                canonical=challenge.canonical,
                match_keys=[challenge.canonical],
                request_type=challenge.request_type,
                is_video=challenge.is_video,
                is_baseline=False,
                now=now,
                source=challenge.source(),
                raw_questions=[challenge.question],
            )
            if any(f["id"] == fam["id"] for f in families):
                fam["id"] = fam["id"] + "_" + hashlib.sha1(f"{now}".encode()).hexdigest()[:4]
            _apply_variant(fam, variant, now)
            await db.families.insert_one(self._family_to_doc(fam))
            return ProcessResult(fam, True, True, variant.key, variant.descriptor, False)

    async def set_family_solvable(self, family_id: str, solvable: bool, by: str) -> dict[str, Any] | None:
        async with self._lock:
            db = self._require_db()
            doc = await db.families.find_one({"_id": family_id})
            if not doc:
                return None
            fam = self._doc_to_family(doc)
            now = time.time()
            for entry in family_variants(fam).values():
                if isinstance(entry, dict):
                    entry["solvable"] = bool(solvable)
                    entry["solvable_at"] = now
                    entry["solvable_by"] = str(by)
            fam["solvable"] = bool(solvable)
            fam["solvable_at"] = now
            fam["solvable_by"] = str(by)
            fam["reviewed_variant_keys"] = list(family_variants(fam).keys()) if solvable else []
            await db.families.replace_one({"_id": family_id}, self._family_to_doc(fam), upsert=True)
            return fam

    async def set_variant_solvable(
        self, family_id: str, variant_key: str, solvable: bool, by: str
    ) -> dict[str, Any] | None:
        async with self._lock:
            db = self._require_db()
            doc = await db.families.find_one({"_id": family_id})
            if not doc:
                return None
            fam = self._doc_to_family(doc)
            variants = fam.setdefault("variants", {})
            entry = variants.get(variant_key) if isinstance(variants, dict) else None
            if not isinstance(entry, dict):
                now0 = time.time()
                entry = {"key": variant_key, "descriptor": "", "signature": {}, "first_seen_at": now0,
                         "last_seen_at": now0, "seen_count": 0}
                variants[variant_key] = entry
            now = time.time()
            entry["solvable"] = bool(solvable)
            entry["solvable_at"] = now
            entry["solvable_by"] = str(by)
            _sync_family_summary(fam)
            fam["solvable_at"] = now
            fam["solvable_by"] = str(by)
            await db.families.replace_one({"_id": family_id}, self._family_to_doc(fam), upsert=True)
            return fam

    async def record_observation(self, challenge: Challenge, family_id: str, is_new: bool) -> None:
        async with self._lock:
            db = self._require_db()
            await db.observations.insert_one(
                {
                    "ts": time.time(),
                    "sitekey": challenge.sitekey,
                    "host": challenge.host,
                    "request_type": challenge.request_type,
                    "is_video": challenge.is_video,
                    "kind": challenge.kind,
                    "question": challenge.question,
                    "canonical": challenge.canonical,
                    "family_id": family_id,
                    "is_new": is_new,
                }
            )
            self._obs_writes += 1
            if self._obs_writes % 100 == 0:
                try:
                    count = await db.observations.count_documents({})
                    excess = count - MAX_OBSERVATIONS
                    if excess > 0:
                        old = await db.observations.find({}, {"_id": 1}).sort("ts", 1).limit(excess).to_list(length=excess)
                        if old:
                            await db.observations.delete_many({"_id": {"$in": [d["_id"] for d in old]}})
                except Exception as exc:
                    log.debug("observation prune failed: %s", exc)

    async def list_families(
        self,
        limit: int = 20,
        *,
        include_baseline: bool = False,
        order: str = "first_seen",
        review_state: str | None = None,
    ) -> list[dict[str, Any]]:
        db = self._require_db()
        query: dict[str, Any] = {} if include_baseline else {"is_baseline": False}
        sort_field = "last_seen_at" if order == "last_seen" else "first_seen_at"
        lim = max(1, min(int(limit), 1000))
        fetch = lim if not review_state else 5000
        docs = (
            await db.families.find(query)
            .sort([(sort_field, -1), ("seen_count", -1)])
            .limit(fetch)
            .to_list(length=None)
        )
        fams = [self._doc_to_family(d) for d in docs]
        if review_state:
            fams = [f for f in fams if review_state_matches(family_review_state(f), review_state)]
        return fams[:lim]

    async def get_family(self, family_id: str) -> dict[str, Any] | None:
        db = self._require_db()
        doc = await db.families.find_one({"_id": family_id})
        return self._doc_to_family(doc) if doc else None

    async def add_subscription(self, channel_id: str, guild_id: str | None, added_by: str) -> None:
        db = self._require_db()
        await db.subscriptions.replace_one(
            {"_id": str(channel_id)},
            {
                "_id": str(channel_id),
                "channel_id": str(channel_id),
                "guild_id": str(guild_id) if guild_id else None,
                "added_by": str(added_by),
                "added_at": time.time(),
            },
            upsert=True,
        )

    async def remove_subscription(self, channel_id: str) -> bool:
        db = self._require_db()
        res = await db.subscriptions.delete_one({"_id": str(channel_id)})
        return res.deleted_count > 0

    async def list_subscriptions(self) -> list[dict[str, Any]]:
        db = self._require_db()
        docs = await db.subscriptions.find({}).sort("added_at", 1).to_list(length=None)
        out: list[dict[str, Any]] = []
        for doc in docs:
            d = dict(doc)
            d.pop("_id", None)
            out.append(d)
        return out

    async def kv_get(self, key: str) -> str | None:
        db = self._require_db()
        doc = await db.kv.find_one({"_id": key})
        return str(doc.get("value")) if doc and doc.get("value") is not None else None

    async def kv_set(self, key: str, value: str) -> None:
        db = self._require_db()
        await db.kv.replace_one({"_id": key}, {"_id": key, "value": str(value)}, upsert=True)

    async def add_batch_record(self, record: dict[str, Any]) -> None:
        db = self._require_db()
        doc = dict(record)
        doc["_id"] = str(record["id"])
        doc["created_at"] = float(record.get("created_at") or time.time())
        await db.batches.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        try:
            count = await db.batches.count_documents({})
            excess = count - MAX_BATCHES
            if excess > 0:
                old = await db.batches.find({}, {"_id": 1}).sort("created_at", 1).limit(excess).to_list(length=excess)
                if old:
                    await db.batches.delete_many({"_id": {"$in": [d["_id"] for d in old]}})
        except Exception as exc:
            log.debug("batch prune failed: %s", exc)

    async def list_batch_records(self, limit: int = 10) -> list[dict[str, Any]]:
        db = self._require_db()
        docs = await db.batches.find({}).sort("created_at", -1).limit(max(1, int(limit))).to_list(length=None)
        out: list[dict[str, Any]] = []
        for doc in docs:
            d = dict(doc)
            d.pop("_id", None)
            out.append(d)
        return out

    async def stats(self) -> dict[str, Any]:
        db = self._require_db()
        families = await self._all_families()
        summary = _summarize_families(families)
        kv = await db.kv.find_one({"_id": "catalog_version"})
        summary.update(
            {
                "backend": self.kind,
                "observations": await db.observations.count_documents({}),
                "subscriptions": await db.subscriptions.count_documents({}),
                "batches": await db.batches.count_documents({}),
                "catalog_version": kv.get("value") if kv else None,
            }
        )
        return summary


async def create_storage(settings: Settings) -> BaseStorage:
    """Use MongoDB when configured and reachable, otherwise SQLite."""
    if settings.use_mongo:
        mongo = MongoStorage(settings.mongodb_uri, settings.mongodb_db)
        try:
            await mongo.init()
            return mongo
        except Exception as exc:
            log.warning("MongoDB unavailable (%s); falling back to local SQLite", exc)
            try:
                await mongo.close()
            except Exception:
                pass
    sqlite_store = SQLiteStorage(settings.db_path)
    await sqlite_store.init()
    return sqlite_store
