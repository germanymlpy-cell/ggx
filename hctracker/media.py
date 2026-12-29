"""Streaming media downloader for hCaptcha task images and videos."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from .config import Settings
from .imghash import ImageFingerprint, compare_fingerprints, fingerprint_image_bytes
from .models import Challenge
from .motion import UA

log = logging.getLogger("hctracker.media")


@dataclass
class DownloadedChallenge:
    tasks: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)  # names relative to dest_dir
    total_bytes: int = 0
    tasks_checked: int = 0
    reference_matches: int = 0
    example_images: list[str] = field(default_factory=list)
    example_urls: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.tasks)


def _parse_pair(value: Any) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return value
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return [int(round(float(value[0]))), int(round(float(value[1])))]
        except Exception:
            return value
    return value


def sniff_ext(data: bytes, content_type: str, url: str = "") -> str | None:
    """Return a file extension based on magic bytes, content-type or URL."""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".mp4"
    ct = (content_type or "").lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "video/webm": ".webm",
        "video/mp4": ".mp4",
    }
    if ct in mapping:
        return mapping[ct]
    low = (url or "").lower().split("?")[0]
    for ext in (".jpeg", ".jpg", ".png", ".webp", ".gif", ".webm", ".mp4"):
        if low.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return None


def _image_candidates(url: str) -> list[str]:
    low = url.lower().split("?")[0]
    if low.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
        return [url]
    return [url + ".png", url + ".jpg", url]


def _video_candidates(url: str) -> list[str]:
    low = url.lower().split("?")[0]
    if low.endswith((".webm", ".mp4")):
        return [url]
    return [url + ".webm", url + ".mp4", url]


class MediaDownloader:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._session: aiohttp.ClientSession | None = None
        self._sem = asyncio.Semaphore(6)

    async def __aenter__(self) -> "MediaDownloader":
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=25)
        connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300)
        self._session = aiohttp.ClientSession(timeout=timeout, connector=connector)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None

    @property
    def max_task_bytes(self) -> int:
        # Leave room for metadata / zip overhead inside one upload part.
        upload_cap = max(400_000, int(self.settings.upload_limit_bytes) - 300_000)
        return max(300_000, min(int(self.settings.max_media_bytes_per_task), upload_cap))

    @property
    def max_file_bytes(self) -> int:
        return max(150_000, min(int(self.settings.max_media_file_bytes), self.max_task_bytes))

    async def _download_one(
        self, candidates: list[str], kind: str, max_bytes: int
    ) -> tuple[bytes, str, str] | None:
        """Try candidate URLs and return (bytes, ext, content_type)."""
        if self._session is None:
            raise RuntimeError("downloader not started")
        for url in candidates:
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            try:
                async with self._sem:
                    async with self._session.get(
                        url, headers={"User-Agent": UA, "Accept": "*/*"}
                    ) as resp:
                        if resp.status != 200:
                            continue
                        ct_raw = resp.headers.get("Content-Type", "") or ""
                        ct = ct_raw.split(";")[0].strip().lower()
                        if ct in ("text/html", "application/json", "text/plain", "application/xml"):
                            continue
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.content.iter_chunked(32_768):
                            total += len(chunk)
                            if total > max_bytes:
                                chunks = []
                                break
                            chunks.append(chunk)
                        if not chunks:
                            continue
                        data = b"".join(chunks)
                        if len(data) < 32:
                            continue
                        ext = sniff_ext(data, ct, str(resp.url))
                        if ext is None:
                            continue
                        if kind == "image" and ext not in (".jpg", ".png", ".webp", ".gif"):
                            continue
                        if kind == "video" and ext not in (".webm", ".mp4"):
                            continue
                        return data, ext, ct or ("video/webm" if kind == "video" else "image/jpeg")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("download failed %s: %s", url[:120], exc)
                continue
        return None

    async def _fetch_entities(
        self, entities: list[dict[str, Any]], max_file: int
    ) -> list[tuple[int, dict[str, Any], tuple[bytes, str, str] | None]]:
        async def fetch_one(j: int, ent: dict[str, Any]):
            ent_url = ent.get("entity_uri") or ent.get("datapoint_uri") or ""
            if not isinstance(ent_url, str) or not ent_url.startswith("http"):
                return j, ent, None
            dl = await self._download_one(_image_candidates(ent_url), "image", max_file)
            return j, ent, dl

        downloads = await asyncio.gather(
            *[fetch_one(j, ent) for j, ent in enumerate(entities[:8])],
            return_exceptions=True,
        )
        out: list[tuple[int, dict[str, Any], tuple[bytes, str, str] | None]] = []
        for item in downloads:
            if isinstance(item, Exception) or not item:
                continue
            j, ent, dl = item
            out.append((j, ent, dl))
        return out

    async def download_challenge(
        self,
        challenge: Challenge,
        dest_dir: Path,
        *,
        reference: ImageFingerprint | None = None,
        include_examples: bool = True,
    ) -> DownloadedChallenge:
        """Download all media for a challenge into dest_dir (created if needed).

        Uses the dataset folder convention (`bg_0.jpg`/`.webm`, `piece_0.png`,
        `example_0.jpg`). When `reference` is given, only tasks whose
        background (or drag entity) perceptually matches the reference image
        are kept.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        result = DownloadedChallenge()
        tasklist = challenge.payload.get("tasklist") or []
        max_task = self.max_task_bytes
        max_file = self.max_file_bytes
        is_video = challenge.is_video
        media_kind = "video" if is_video else "image"
        piece_counter = 0

        for i, task in enumerate(tasklist[:16]):
            if not isinstance(task, dict):
                continue
            bg_url = task.get("datapoint_uri") or task.get("task_key") or ""
            if not isinstance(bg_url, str) or not bg_url.startswith("http"):
                continue
            bg_candidates = _video_candidates(bg_url) if is_video else _image_candidates(bg_url)
            bg_dl = await self._download_one(bg_candidates, media_kind, max_file)
            if bg_dl is None:
                log.debug("bg download failed for task %s (%s)", i, bg_url[:100])
                continue
            bg_data, bg_ext, bg_mime = bg_dl
            result.tasks_checked += 1

            entities_raw = task.get("entities") or []
            entities = [e for e in entities_raw[:8] if isinstance(e, dict)] if isinstance(entities_raw, list) else []
            entity_downloads: list[tuple[int, dict[str, Any], tuple[bytes, str, str] | None]] = []
            ref_match: dict[str, Any] | None = None

            if reference is not None:
                # Screen the background first (cheap perceptual fingerprint).
                bg_fp = fingerprint_image_bytes(bg_data)
                cmp = compare_fingerprints(reference, bg_fp) if bg_fp is not None else None
                if cmp is not None and cmp.match:
                    ref_match = {"matched_role": "background", "entity_index": None}
                    ref_match.update(cmp.as_dict())
                    ref_match.pop("match", None)
                elif entities and not is_video:
                    # The reference might be one of the drag pieces instead.
                    entity_downloads = await self._fetch_entities(entities, max_file)
                    for j, _ent, dl in entity_downloads:
                        if dl is None:
                            continue
                        ent_fp = fingerprint_image_bytes(dl[0])
                        ent_cmp = compare_fingerprints(reference, ent_fp) if ent_fp is not None else None
                        if ent_cmp is not None and ent_cmp.match:
                            ref_match = {"matched_role": "entity", "entity_index": j}
                            ref_match.update(ent_cmp.as_dict())
                            ref_match.pop("match", None)
                            break
                if ref_match is None:
                    # Nothing in this task shows the reference image.
                    continue

            if not entity_downloads and entities and not is_video:
                entity_downloads = await self._fetch_entities(entities, max_file)

            written: list[Path] = []
            task_files: list[dict[str, Any]] = []
            task_bytes = 0

            def write_file(rel_name: str, data: bytes, role: str) -> None:
                nonlocal task_bytes
                path = dest_dir / rel_name
                path.write_bytes(data)
                written.append(path)
                task_bytes += len(data)
                task_files.append({"name": rel_name, "bytes": len(data), "role": role})
                result.files.append({"name": rel_name, "bytes": len(data), "role": role})

            bg_name = f"bg_{i}{bg_ext}"
            write_file(bg_name, bg_data, "video" if is_video else "bg")

            entities_meta: list[dict[str, Any]] = []
            task_pieces = 0
            for j, ent, dl in entity_downloads:
                if dl is None:
                    continue
                data, ext, _mime = dl
                if task_bytes + len(data) > max_task:
                    continue
                ent_name = f"piece_{piece_counter + task_pieces}{ext}"
                task_pieces += 1
                write_file(ent_name, data, "entity")
                entities_meta.append(
                    {
                        "index": j,
                        "entity_id": ent.get("entity_id"),
                        "coords": _parse_pair(ent.get("coords")),
                        "size": _parse_pair(ent.get("size")),
                        "file": ent_name,
                        "bytes": len(data),
                    }
                )

            if task_bytes > max_task:
                for p in written:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                result.files = [f for f in result.files if f["name"] not in {p.name for p in written}]
                continue

            piece_counter += task_pieces
            entry: dict[str, Any] = {
                "task_index": i,
                "task_key": task.get("task_key"),
                "bg_file": bg_name,
                "bg_bytes": len(bg_data),
                "bg_mime": bg_mime,
                "entities": entities_meta,
                "files": task_files,
            }
            if ref_match is not None:
                entry["reference"] = ref_match
                result.reference_matches += 1
            result.tasks.append(entry)
            result.total_bytes += task_bytes

        if not result.tasks:
            # Keep checked/matched counters even when nothing was accepted.
            empty = DownloadedChallenge(tasks_checked=result.tasks_checked)
            return empty

        if include_examples:
            examples_raw = challenge.payload.get("requester_question_example")
            if isinstance(examples_raw, str):
                ex_list = [examples_raw]
            elif isinstance(examples_raw, list):
                ex_list = examples_raw
            else:
                ex_list = []
            result.example_urls = [u for u in ex_list if isinstance(u, str) and u.startswith("http")]
            for j, ex_url in enumerate(result.example_urls[:5]):
                ex_cands = _video_candidates(ex_url) if is_video else _image_candidates(ex_url)
                ex_dl = await self._download_one(ex_cands, media_kind, max_file)
                if ex_dl is None:
                    continue
                ex_data, ex_ext, _ = ex_dl
                if result.total_bytes + len(ex_data) > max_task:
                    continue
                ex_name = f"example_{j}{ex_ext}"
                (dest_dir / ex_name).write_bytes(ex_data)
                result.example_images.append(ex_name)
                result.files.append({"name": ex_name, "bytes": len(ex_data), "role": "example"})
                result.total_bytes += len(ex_data)

        return result

    async def download_bytes(self, url: str, max_bytes: int | None = None) -> tuple[bytes, str] | None:
        """Small helper used in tests / diagnostics."""
        dl = await self._download_one([url], "image", max_bytes or self.max_file_bytes)
        if dl is None:
            return None
        return dl[0], dl[1]


async def download_challenge_media(settings: Settings, challenge: Challenge, dest_dir: Path) -> DownloadedChallenge:
    async with MediaDownloader(settings) as dl:
        return await dl.download_challenge(challenge, dest_dir)
