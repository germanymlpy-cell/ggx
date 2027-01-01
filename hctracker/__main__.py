"""CLI entry point: `python -m hctracker [run|probe|collect|doctor]`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .catalog import CATALOG_VERSION
from .collector import CollectRequest, Collector, counts_line, quota_for_question
from .config import Settings, TargetSpec, load_settings, public_config_summary
from .hcaptcha import HCaptchaClient
from .hsw_worker import HswWorker
from .normalize import is_allowed_type
from .proxies import interleave_proxies, refresh_sticky_proxy
from .review import scrape_review_samples
from .storage import create_storage
from .terminal import emit_terminal

log = logging.getLogger("hctracker.cli")


def _configure_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("discord").setLevel(logging.WARNING if level > logging.DEBUG else logging.INFO)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


def _select_targets(settings: Settings, sitekey: str | None) -> list[Any]:
    if sitekey:
        chosen = [t for t in settings.targets if t.sitekey == sitekey]
        if not chosen:
            raise SystemExit(f"unknown sitekey: {sitekey}")
        return chosen
    enabled = [t for t in settings.targets if t.enabled]
    if not enabled:
        raise SystemExit("no enabled targets configured")
    return enabled


# ── run ──────────────────────────────────────────────────────────────────


def _summarize_discord_error(exc: BaseException) -> tuple[bool, bool, str]:
    """Return `(fatal_auth, rate_limited, clean_summary)` without dumping Cloudflare HTML."""
    import discord

    if isinstance(exc, discord.LoginFailure):
        return True, False, f"Discord authentication failed: {exc}"
    status = getattr(exc, "status", None)
    raw = str(exc or "")
    low = raw.lower()
    is_cf_or_429 = (
        status == 429
        or "429 too many requests" in low
        or "error 1015" in low
        or "<span>1015</span>" in low
        or "rate limited" in low
        or "cloudflare" in low
    )
    if is_cf_or_429:
        cf_code = re.search(r"<span>(\d{4})</span>", raw)
        ray = re.search(r"Ray ID:\s*(?:<strong[^>]*>)?([0-9a-fA-F]+)", raw)
        bits = ["Discord HTTP 429"]
        if cf_code:
            bits.append(f"Cloudflare Error {cf_code.group(1)}")
        elif "cloudflare" in low:
            bits.append("Cloudflare rate limit")
        if ray:
            bits.append(f"Ray {ray.group(1)}")
        return False, True, " · ".join(bits)
    # Strip HTML tags if any error body included HTML
    clean = re.sub(r"<[^>]+>", " ", raw)
    clean = re.sub(r"\s+", " ", clean).strip()
    return False, False, f"{type(exc).__name__}: {clean[:180]}"


def _discord_connection_candidates(settings: Settings) -> list[tuple[str | None, str]]:
    """Ordered Discord transport candidates: explicit proxy or direct, plus HTTP proxy fallbacks."""
    candidates: list[tuple[str | None, str]] = []
    explicit = settings.discord_proxy.strip()
    if explicit:
        candidates.append((explicit, "DISCORD_PROXY"))
    else:
        candidates.append((None, "direct"))

    if settings.discord_proxy_fallback:
        http_proxies: list[tuple[int, str]] = []
        for idx, url in enumerate(settings.proxy_urls):
            scheme = urlsplit(url).scheme.lower()
            if scheme in ("http", "https") and url != explicit:
                http_proxies.append((idx + 1, refresh_sticky_proxy(url)))
        idx_by_url = {u: pno for pno, u in http_proxies}
        interleaved = interleave_proxies([u for _, u in http_proxies])
        if len(interleaved) > 1:
            offset = random.randrange(len(interleaved))
            interleaved = interleaved[offset:] + interleaved[:offset]
        chosen: list[str] = []
        for u in interleaved:
            if u not in chosen:
                chosen.append(u)
            if len(chosen) >= 6:
                break
        for u in chosen:
            pno = idx_by_url.get(u, 0)
            candidates.append((u, f"proxy #{pno}/{len(settings.proxy_urls)}"))
    return candidates


async def _run_bot(settings: Settings) -> int:
    from .bot import HCTrackerBot
    from .web import start_web_server

    token = settings.discord_bot_token.strip()
    if not token:
        print(
            "ERROR: DISCORD_BOT_TOKEN is not set.\n"
            "Copy .env.example to .env and fill DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID and DISCORD_OWNER_ID.",
            file=sys.stderr,
        )
        return 2
    log.info("starting hCaptcha tracker v%s (%s)", settings.app_version, json.dumps(public_config_summary(settings)))
    if not settings.discord_channel_id:
        log.warning("DISCORD_CHANNEL_ID is not set: alerts only go to /subscribe channels; auto batch is skipped")
    if settings.auto_collect_on_start and not settings.discord_channel_id:
        log.warning("AUTO_COLLECT_ON_START is enabled but DISCORD_CHANNEL_ID is unset")

    started_at = time.time()
    conn_state: dict[str, Any] = {
        "status": "connecting",
        "attempt": 0,
        "proxy_mode": "DISCORD_PROXY" if settings.discord_proxy else "direct",
        "last_error": None,
        "last_error_at": None,
        "next_retry_at": None,
    }
    state_holder: dict[str, Any] = {"bot": None}

    async def status_provider(quick: bool = False) -> dict[str, Any]:
        bot_obj = state_holder.get("bot")
        if bot_obj is not None and not bot_obj.is_closed():
            try:
                snap = await bot_obj.get_status_snapshot(quick=quick)
                snap["bot"]["connection_status"] = (
                    "ready" if bot_obj.is_ready() else conn_state["status"]
                )
                snap["bot"]["proxy_mode"] = bot_obj.discord_proxy_label
                snap["bot"]["attempts"] = conn_state["attempt"]
                if not bot_obj.is_ready():
                    snap["bot"]["last_error"] = conn_state["last_error"]
                    snap["bot"]["next_retry_at"] = conn_state["next_retry_at"]
                return snap
            except Exception:
                pass
        return {
            "ok": True,
            "version": settings.app_version,
            "uptime_seconds": round(time.time() - started_at, 1),
            "config": public_config_summary(settings),
            "bot": {
                "ready": False,
                "user": None,
                "latency_ms": None,
                "ready_at": None,
                "connection_status": conn_state["status"],
                "proxy_mode": conn_state["proxy_mode"],
                "attempts": conn_state["attempt"],
                "last_error": conn_state["last_error"],
                "last_error_at": conn_state["last_error_at"],
                "next_retry_at": conn_state["next_retry_at"],
                "auto_collect_on_start": settings.auto_collect_on_start,
                "startup_temp_cleanup_removed": 0,
            },
            "hcaptcha": {
                "version": "",
                "hsw": {"workers": settings.hsw_workers, "solves": 0, "solve_errors": 0, "restarts": 0},
                "proxy_stats": {
                    "total": len(settings.proxy_urls),
                    "cooling_down": 0,
                    "failures": 0,
                    "successes": 0,
                },
            },
            "tracker": {"enabled": settings.tracker_enabled, "running": False, "paused": False, "cycles": 0},
            "collector": {"active_jobs": [], "last_progress": None},
            "storage": {"backend": "waiting for discord"} if not quick else {},
            "targets": [],
            "subscriptions": [],
        }

    runner = None
    try:
        runner = await start_web_server(settings, status_provider)
    except Exception as exc:
        log.error("could not start web server on %s:%s: %s", settings.web_host, settings.port, exc)
        return 1

    exit_code = 0
    backoff_round = 0
    try:
        while True:
            candidates = _discord_connection_candidates(settings)
            for idx, (proxy_url, proxy_label) in enumerate(candidates):
                conn_state["attempt"] += 1
                conn_state["proxy_mode"] = proxy_label
                conn_state["status"] = "connecting"
                conn_state["next_retry_at"] = None

                bot = HCTrackerBot(
                    settings,
                    discord_proxy=proxy_url,
                    discord_proxy_label=proxy_label,
                )
                state_holder["bot"] = bot
                emit_terminal("system", "DISC", f"Connecting to Discord ({proxy_label}, attempt #{conn_state['attempt']})")
                try:
                    await bot.start(token)
                    return 0
                except KeyboardInterrupt:
                    return 0
                except Exception as exc:
                    fatal_auth, rate_limited, summary = _summarize_discord_error(exc)
                    conn_state["last_error"] = summary
                    conn_state["last_error_at"] = time.time()
                    conn_state["status"] = "rate_limited" if rate_limited else "error"
                    log.error("Discord login/gateway failed (%s): %s", proxy_label, summary)
                    emit_terminal("error", "DISC", f"{proxy_label}: {summary}")
                    if fatal_auth:
                        return 2
                finally:
                    state_holder["bot"] = None
                    try:
                        if not bot.is_closed():
                            await bot.close()
                    except Exception:
                        pass

                # Quick failover to the next HTTP proxy candidate before sleeping long.
                if idx + 1 < len(candidates):
                    delay = random.uniform(4.0, 7.0)
                    conn_state["next_retry_at"] = time.time() + delay
                    log.info("switching Discord connection to %s in %.1fs", candidates[idx + 1][1], delay)
                    await asyncio.sleep(delay)

            backoff_round += 1
            wait_s = min(600.0, 60.0 * (2 ** (backoff_round - 1))) + random.uniform(2.0, 15.0)
            conn_state["next_retry_at"] = time.time() + wait_s
            log.warning(
                "Discord unavailable across %d transport(s); keeping web server alive and retrying in %.0fs",
                len(candidates), wait_s,
            )
            emit_terminal("error", "DISC", f"Backing off {wait_s:.0f}s before next Discord retry round")
            await asyncio.sleep(wait_s)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if runner is not None:
                await runner.cleanup()
        except Exception:
            pass
    return exit_code


# ── probe ────────────────────────────────────────────────────────────────


async def _probe(settings: Settings, samples: int, sitekey: str | None, per_target: bool = True) -> int:
    targets = _select_targets(settings, sitekey)
    hsw = HswWorker(settings.hsw_workers)
    await asyncio.to_thread(hsw.start, True, 50.0)
    if hsw.stats().get("init_error"):
        print(f"Playwright error: {hsw.stats()['init_error']}")
    client = HCaptchaClient(settings, hsw)
    version = await client.ensure_version()
    print(f"hCaptcha api version: {version}")
    print(f"HSW worker: {json.dumps(hsw.stats())}")
    total_challenges = 0
    try:
        plans = [(t, samples) for t in targets] if per_target else [(t, samples) for t in targets[:1]]
        for target, n in plans:
            print(f"== {target.label or target.sitekey} | host={target.host} | sitekey={target.sitekey}")
            for i in range(n):
                res = await client.fetch_async(target)
                if res.status == "challenge" and res.challenge is not None:
                    ch = res.challenge
                    allowed = is_allowed_type(ch.request_type)
                    if allowed:
                        total_challenges += 1
                    print(
                        f"  [{i + 1}/{n}] {ch.request_type}{' [VIDEO]' if ch.is_video else ''}"
                        f" {'(tracked)' if allowed else '(ignored type)'} | {ch.question[:90]}"
                        f" | tasks={ch.task_count} | {res.elapsed}s"
                    )
                elif res.status in ("rate_limited", "autopass", "no_challenge"):
                    print(f"  [{i + 1}/{n}] {res.status} | {res.error or ''} | {res.elapsed}s")
                else:
                    print(f"  [{i + 1}/{n}] {res.status} | {res.error or ''} | {res.elapsed}s")
                await asyncio.sleep(0.25)
    finally:
        await asyncio.to_thread(hsw.close, 8.0)
    print(f"done: {total_challenges} tracked challenge(s); runtime={json.dumps(client.runtime_snapshot())[:800]}")
    return 0 if total_challenges > 0 else 1


# ── collect (local, no Discord) ──────────────────────────────────────────


async def _collect_cli(settings: Settings, args: argparse.Namespace) -> int:
    hsw = HswWorker(settings.hsw_workers)
    await asyncio.to_thread(hsw.start, True, 50.0)
    if hsw.stats().get("init_error"):
        print(f"Playwright error: {hsw.stats()['init_error']}")
    storage = await create_storage(settings)
    try:
        if settings.seed_baseline:
            seeded = await storage.seed_baseline()
            print(f"storage={storage.kind} baseline={seeded}")
        client = HCaptchaClient(settings, hsw)
        await client.ensure_version()
        collector = Collector(settings, client, storage, hsw)
        question = (args.question or "").strip()
        if not question:
            raise SystemExit("--question is required: mixed batches are disabled (one question per collection)")
        # Per-question quota: explicit --total wins, otherwise 60 normal / 10 video.
        family_id = None
        if args.total is None:
            families = await storage.list_families(limit=1000, include_baseline=True)
            total_req, family = quota_for_question(
                question,
                families,
                default=settings.collect_total_default,
                video_default=settings.collect_video_default,
            )
            family_id = (family or {}).get("id")
        else:
            total_req = int(args.total)
        ref_path = getattr(args, "reference", None)
        ref_bytes = Path(ref_path).expanduser().read_bytes() if ref_path else None
        workers = max(1, min(8, int(getattr(args, "workers", 0) or settings.collect_workers)))
        request = CollectRequest(
            total=total_req,
            question=question,
            family_id=family_id,
            sitekey=(args.sitekey or "").strip() or None,
            drag_drop_cap=args.drag_drop_cap,
            video_cap=args.video_cap,
            max_attempts=args.max_attempts,
            time_limit=args.time_limit,
            origin="cli",
            force=bool(getattr(args, "force", False)),
            policy=getattr(args, "policy", None),
            reference_bytes=ref_bytes,
            reference_name=Path(ref_path).name if ref_path else None,
            parallel_workers=workers,
        )
        drag_cap, video_cap = request.effective_caps()
        print(
            f"collecting total={request.effective_total()} question={question!r} sitekey={request.sitekey or 'all enabled'} "
            f"drag_cap={drag_cap} video_cap={video_cap} max_attempts={request.max_attempts or settings.collect_max_attempts} "
            f"time_limit={request.time_limit or settings.collect_time_limit_seconds}s policy={'off' if request.force else (request.policy or settings.solvable_policy)} "
            f"workers={workers} reference={'yes' if ref_bytes else 'no'}"
        )
        last_print = 0.0

        async def on_progress(p) -> None:
            nonlocal last_print
            now = time.monotonic()
            if now - last_print >= 5.0 or p.phase not in ("starting", "collecting"):
                last_print = now
                print(
                    f"[{p.phase}] {p.accepted}/{p.total} tasks | attempts {p.attempts} | "
                    f"{counts_line(p.counts)} | 429s {p.rate_limited} errors {p.errors} | {p.elapsed:.0f}s",
                    flush=True,
                )

        artifacts = await collector.collect(request, progress_cb=on_progress)
        out_dir = Path(args.out).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            for part in artifacts.parts:
                dst = out_dir / part.path.name
                shutil.copy2(part.path, dst)
                print(f"ZIP: {dst} ({part.size_bytes / 1_048_576:.2f} MB, {part.task_count} task(s))")
            if artifacts.preview_path and artifacts.preview_path.is_file():
                preview_dst = out_dir / "preview.jpg"
                shutil.copy2(artifacts.preview_path, preview_dst)
                print(f"preview: {preview_dst}")
            msg_txt = "\n\n---\n\n".join(m["content"] for m in artifacts.messages)
            (out_dir / "messages.txt").write_text(msg_txt + "\n", encoding="utf-8")
            prog = artifacts.progress
            print(
                f"DONE: {len(artifacts.tasks)}/{request.effective_total()} task(s) "
                f"({counts_line(prog.get('counts', {}))}) in {len(artifacts.parts)} ZIP part(s), "
                f"attempts={prog.get('attempts')} autopass={prog.get('autopass')} no_challenge={prog.get('no_challenge')} "
                f"rate_limited={prog.get('rate_limited')} errors={prog.get('errors')} "
                f"elapsed={prog.get('elapsed')}s"
            )
            if artifacts.messages:
                print("\n--- Discord message preview ---")
                print(artifacts.messages[0]["content"])
        finally:
            artifacts.cleanup()
        return 0 if artifacts.tasks else 1
    finally:
        await storage.close()
        await asyncio.to_thread(hsw.close, 8.0)


# ── scrap (targeted, local) ──────────────────────────────────────────────


_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.\-]*[A-Za-z0-9])?(:\d{1,5})?$")


async def _scrap_cli(settings: Settings, args: argparse.Namespace) -> int:
    question = (args.question or "").strip()
    if not question:
        raise SystemExit("--question is required")
    host_v = (args.host or "").strip().lower().rstrip("/") or None
    if host_v and ("://" in host_v or "/" in host_v or not _HOST_RE.match(host_v)):
        raise SystemExit("--host must be a bare domain like discord.com")
    sk = (args.sitekey or "").strip() or None
    explicit_targets: list[TargetSpec] | None = None
    if sk:
        found = [t for t in settings.targets if t.sitekey == sk]
        if not found:
            raise SystemExit(f"unknown sitekey: {sk}")
        if not found[0].enabled:
            raise SystemExit(f"sitekey is disabled in TARGETS: {sk}")
        explicit_targets = [replace(found[0], host=host_v) if host_v else found[0]]
    elif host_v:
        enabled = [t for t in settings.targets if t.enabled]
        if not enabled:
            raise SystemExit("no enabled targets configured")
        explicit_targets = [replace(t, host=host_v) for t in enabled]
    ref_bytes = None
    ref_name = None
    if args.reference:
        p = Path(args.reference).expanduser()
        if not p.is_file():
            raise SystemExit(f"reference image not found: {p}")
        ref_bytes = p.read_bytes()
        ref_name = p.name

    hsw = HswWorker(settings.hsw_workers)
    await asyncio.to_thread(hsw.start, True, 50.0)
    if hsw.stats().get("init_error"):
        print(f"Playwright error: {hsw.stats()['init_error']}")
    storage = await create_storage(settings)
    try:
        if settings.seed_baseline:
            await storage.seed_baseline()
        client = HCaptchaClient(settings, hsw)
        await client.ensure_version()
        collector = Collector(settings, client, storage, hsw)
        workers = max(2, min(8, int(args.workers or settings.scrap_workers)))
        extra_clients = [client.clone() for _ in range(workers - 1)]
        request = CollectRequest(
            total=int(args.tasks),
            question=question,
            sitekey=sk,
            targets=explicit_targets,
            origin="scrap",
            force=bool(args.force),
            reference_bytes=ref_bytes,
            reference_name=ref_name,
            parallel_workers=workers,
            extra_clients=extra_clients,
            max_attempts=args.max_attempts or settings.scrap_max_attempts,
            time_limit=args.time_limit or settings.scrap_time_limit_seconds,
        )
        print(
            f"scraping question={question!r} tasks={request.effective_total()} "
            f"targets={[t.sitekey + '@' + t.host for t in (explicit_targets or [t for t in settings.targets if t.enabled])]} "
            f"policy={'off' if request.force else settings.solvable_policy} workers={workers} "
            f"reference={'yes' if ref_bytes else 'no'}"
        )
        last_print = 0.0

        async def on_progress(p) -> None:
            nonlocal last_print
            now = time.monotonic()
            if now - last_print >= 5.0 or p.phase not in ("starting", "collecting"):
                last_print = now
                extra = f" skipped_policy={p.skipped_policy}" if p.skipped_policy else ""
                ref_extra = ""
                if p.reference_used:
                    ref_extra = f" ref_checked={p.reference_checked} ref_rejected={p.reference_rejected} ref_matches={p.reference_matches}"
                print(
                    f"[{p.phase}] {p.accepted}/{p.total} | attempts {p.attempts} | skipped_q={p.skipped_question}{extra}"
                    f"{ref_extra} | 429s {p.rate_limited} errors {p.errors} | {p.elapsed:.0f}s",
                    flush=True,
                )

        artifacts = await collector.collect(request, progress_cb=on_progress)
        out_dir = Path(args.out).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            for part in artifacts.parts:
                dst = out_dir / part.path.name
                shutil.copy2(part.path, dst)
                print(f"ZIP: {dst} ({part.size_bytes / 1_048_576:.2f} MB, {part.task_count} task(s))")
            if artifacts.preview_path and artifacts.preview_path.is_file():
                dst = out_dir / "preview.jpg"
                shutil.copy2(artifacts.preview_path, dst)
                print(f"preview: {dst}")
            (out_dir / "messages.txt").write_text(
                "\n\n---\n\n".join(m["content"] for m in artifacts.messages) + "\n", encoding="utf-8"
            )
            print(f"DONE: {len(artifacts.tasks)} task(s), attempts={artifacts.progress.get('attempts')}, "
                  f"skipped_policy={artifacts.progress.get('skipped_policy')}, "
                  f"ref_checked={artifacts.progress.get('reference_checked')}, "
                  f"ref_matches={artifacts.progress.get('reference_matches')}")
            if artifacts.messages:
                print("\n--- Discord message preview ---")
                print(artifacts.messages[0]["content"])
        finally:
            artifacts.cleanup()
        return 0 if artifacts.tasks else 1
    finally:
        await storage.close()
        await asyncio.to_thread(hsw.close, 8.0)


# ── setup (local sampler for inspection) ─────────────────────────────────


async def _setup_cli(settings: Settings, args: argparse.Namespace) -> int:
    sk = (args.sitekey or "").strip() or None
    if sk:
        found = [t for t in settings.targets if t.sitekey == sk]
        if not found:
            raise SystemExit(f"unknown sitekey: {sk}")
        if not found[0].enabled:
            raise SystemExit(f"sitekey is disabled in TARGETS: {sk}")
    hsw = HswWorker(settings.hsw_workers)
    await asyncio.to_thread(hsw.start, True, 50.0)
    storage = await create_storage(settings)
    try:
        if settings.seed_baseline:
            await storage.seed_baseline()
        client = HCaptchaClient(settings, hsw)
        await client.ensure_version()
        result = await scrape_review_samples(
            settings,
            client,
            storage,
            hsw,
            samples=int(args.samples),
            question=(args.question or "").strip() or None,
            sitekey=(args.sitekey or "").strip() or None,
            include_reviewed=bool(args.include_reviewed),
            time_limit=args.time_limit,
        )
        out_dir = Path(args.out).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        lines = [f"setup samples: {len(result.samples)}", result.summary_text(), ""]
        for i, sample in enumerate(result.samples, 1):
            p = out_dir / f"setup_{i:02d}_{sample.variant_key}.jpg"
            p.write_bytes(sample.preview)
            lines.append(
                f"[{i}] {sample.question}\n"
                f"    type={sample.request_type} video={sample.is_video} sitekey={sample.sitekey} host={sample.host}\n"
                f"    variant={sample.variant_key} · {sample.variant_descriptor}\n"
                f"    family={sample.family_id} state={sample.family_state} reviewed={sample.reviewed_count}/{sample.variant_count}\n"
                f"    preview={p.name}"
            )
        (out_dir / "cards.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
        print(f"\nSaved previews to {out_dir}. Use Discord /setup to save solvability decisions.")
        return 0 if result.samples else 1
    finally:
        await storage.close()
        await asyncio.to_thread(hsw.close, 8.0)


# ── doctor ───────────────────────────────────────────────────────────────


async def _doctor(settings: Settings) -> int:
    ok = True
    print("== configuration ==")
    print(json.dumps(public_config_summary(settings), indent=2))
    print(f"discord token set: {bool(settings.discord_bot_token)}")
    print(f"discord channel id: {settings.discord_channel_id or '(not set)'}")
    print(f"discord owner id: {settings.discord_owner_id or '(not set)'}")
    print(f"mongodb configured: {settings.use_mongo}")
    print(f"targets: {len(settings.targets)} ({sum(1 for t in settings.targets if t.enabled)} enabled)")

    print("== storage ==")
    storage = await create_storage(settings)
    try:
        seeded = await storage.seed_baseline()
        print(f"backend={storage.kind} seed={seeded}")
        print(f"stats={json.dumps(await storage.stats())}")
    finally:
        await storage.close()

    print("== playwright / hCaptcha probe ==")
    rc = await _probe(settings, samples=1, sitekey=None, per_target=False)
    if rc != 0:
        ok = False
    print("doctor:", "OK" if ok else "ISSUES FOUND")
    return 0 if ok else 1


# ── main ─────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hctracker",
        description="hCaptcha new-challenge tracker + Discord batch collector bot.",
    )
    parser.add_argument("--env-file", default=".env", help="Path to .env file (default: .env)")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("run", help="Run the Discord bot + web dashboard (default)")

    probe_p = sub.add_parser("probe", help="Probe the live hCaptcha flow and print challenge types")
    probe_p.add_argument("--samples", type=int, default=3, help="Samples per target (default 3)")
    probe_p.add_argument("--sitekey", default="", help="Limit to one sitekey")

    collect_p = sub.add_parser("collect", help="Collect one question locally (no Discord) and keep ZIPs in --out")
    collect_p.add_argument("--question", required=True, help="Question text to collect (one question per run)")
    collect_p.add_argument("--total", type=int, default=None, help="Tasks (default: 60 normal / 10 video question)")
    collect_p.add_argument("--drag-drop-cap", type=int, default=None)
    collect_p.add_argument("--video-cap", type=int, default=None)
    collect_p.add_argument("--sitekey", default="")
    collect_p.add_argument("--out", default="./batch_out")
    collect_p.add_argument("--time-limit", type=int, default=None)
    collect_p.add_argument("--max-attempts", type=int, default=None)
    collect_p.add_argument("--force", action="store_true", help="Ignore SOLVABLE_POLICY for this run")
    collect_p.add_argument("--reference", default="", help="Optional reference image path (perceptual match)")
    collect_p.add_argument(
        "--workers", type=int, default=0, help="Concurrent fetch workers (default COLLECT_WORKERS=3)"
    )

    scrap_p = sub.add_parser("scrap", help="Targeted scrape of one question (extra parallel scraper, optional reference image)")
    scrap_p.add_argument("--question", required=True)
    scrap_p.add_argument("--tasks", type=int, default=10)
    scrap_p.add_argument("--sitekey", default="")
    scrap_p.add_argument("--host", default="")
    scrap_p.add_argument("--reference", default="", help="Reference image path to match perceptually")
    scrap_p.add_argument("--force", action="store_true", help="Ignore SOLVABLE_POLICY for this run")
    scrap_p.add_argument(
        "--workers", type=int, default=0, help="Parallel scrapers (default SCRAP_WORKERS=3, min 2, max 8)"
    )
    scrap_p.add_argument("--out", default="./scrap_out")
    scrap_p.add_argument("--time-limit", type=int, default=None)
    scrap_p.add_argument("--max-attempts", type=int, default=None)

    setup_p = sub.add_parser("setup", help="Sample challenges for solvability review (saves preview cards locally)")
    setup_p.add_argument("--samples", type=int, default=6)
    setup_p.add_argument("--question", default="")
    setup_p.add_argument("--sitekey", default="")
    setup_p.add_argument("--include-reviewed", action="store_true")
    setup_p.add_argument("--out", default="./setup_out")
    setup_p.add_argument("--time-limit", type=int, default=None)

    sub.add_parser("doctor", help="Check config, storage, Playwright and one live fetch")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings(getattr(args, "env_file", ".env"))
    _configure_logging(settings)
    cmd = args.command or "run"
    if cmd == "run":
        return asyncio.run(_run_bot(settings))
    if cmd == "probe":
        return asyncio.run(_probe(settings, samples=max(1, int(args.samples)), sitekey=(args.sitekey or "").strip() or None))
    if cmd == "collect":
        return asyncio.run(_collect_cli(settings, args))
    if cmd == "scrap":
        return asyncio.run(_scrap_cli(settings, args))
    if cmd == "setup":
        return asyncio.run(_setup_cli(settings, args))
    if cmd == "doctor":
        return asyncio.run(_doctor(settings))
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
