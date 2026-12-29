"""Pool of persistent Playwright workers for HSW tokens and video frame extraction.

Launching Chromium per token is slow (~1-2 s). A pool of background threads
(each owning one browser + one page and reusing it for every token) brings HSW
down to a fraction of a second per warm solve and lets `HSW_WORKERS` solves run
in parallel. It is
also used to decode WebM video challenges into preview frames, reusing the
same browsers instead of starting a second process.

Memory hardening for small containers (Render free = 512 MB):
  * Prefer Chromium's dedicated headless shell (lighter than full Chromium) and
    fall back to full Chromium if the channel is not installed.
  * `--single-process --no-zygote` cuts the multi-process overhead; if solves
    keep failing a lane automatically falls back to multi-process mode.
  * Block every network request inside the page except the local stub document
    (hsw.js is injected from memory) so nothing extra is loaded.
  * Recycle each browser periodically (`HSW_RECYCLE_SOLVES` /
    `HSW_RECYCLE_SECONDS`) to release leaked renderer memory before it hits the
    container limit.
  * Force-restart a lane's browser after any crash and verify the page is alive
    before reusing it (a crashed tab is not always reported as closed).
  * `HSW_WORKERS` controls the pool size (default 2, max 8). Set it to 1 on a
    tight 512 MB instance if multiple browsers cause memory pressure.

Env overrides:
  HSW_WORKERS            parallel Playwright worker threads (default: 2)
  HSW_HEADLESS_CHANNEL   channel (default: chromium-headless-shell; empty = full Chromium first)
  HSW_SINGLE_PROCESS     true/false (default: true)
  HSW_RECYCLE_SOLVES     solved tokens before a planned browser restart (default: 25)
  HSW_RECYCLE_SECONDS    max browser age before a planned restart (default: 600)
"""

from __future__ import annotations

import base64
import gc
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jwt
import requests
from playwright.sync_api import sync_playwright

from .terminal import emit_terminal

log = logging.getLogger("hctracker.hsw")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _container_memory_limit_mb() -> float | None:
    """Best-effort Linux cgroup memory limit in MiB (None if unbounded/unavailable)."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not raw or raw == "max":
            continue
        try:
            val = int(raw)
        except ValueError:
            continue
        # Ignore kernel sentinel values (~2^63) for unlimited cgroups.
        if 0 < val < (64 * 1024 * 1024 * 1024):
            return val / (1024 * 1024)
    return None


def _process_rss_mb() -> float | None:
    """Best-effort current process RSS in MiB on Linux."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return round(kb / 1024.0, 1)
    except Exception:
        pass
    return None


LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-breakpad",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-extensions",
    "--disable-default-apps",
    "--disable-renderer-backgrounding",
    "--disable-sync",
    "--disable-translate",
    "--metrics-recording-only",
    "--mute-audio",
    "--no-first-run",
    "--no-pings",
    "--hide-scrollbars",
    "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints,site-per-process,IsolateOrigins,IsolateSandboxedIframes",
    "--js-flags=--max-old-space-size=192",
    "--renderer-process-limit=1",
    "--disable-site-isolation-trials",
]

STUB_HTML = "<!doctype html><html><head><title>hCaptcha</title></head><body></body></html>"

FRAME_JS = r"""
async ([b64, seekRatio]) => {
  const v = document.createElement('video');
  v.muted = true;
  v.playsInline = true;
  v.preload = 'auto';
  const loaded = new Promise((resolve, reject) => {
    v.onloadeddata = () => resolve();
    v.onerror = () => reject(new Error('video load error'));
  });
  v.src = 'data:video/webm;base64,' + b64;
  await loaded;
  const dur = isFinite(v.duration) ? v.duration : 0;
  let target = 0;
  if (seekRatio === 'end' && dur > 0) target = Math.max(0, dur - 0.15);
  else if (typeof seekRatio === 'number' && dur > 0) target = Math.max(0, Math.min(dur - 0.05, dur * seekRatio));
  if (target > 0.01) {
    const seeked = new Promise((resolve) => { v.onseeked = () => resolve(); });
    v.currentTime = target;
    await seeked;
  }
  const c = document.createElement('canvas');
  c.width = v.videoWidth;
  c.height = v.videoHeight;
  if (!c.width || !c.height) throw new Error('missing video dimensions');
  c.getContext('2d').drawImage(v, 0, 0);
  const data = c.toDataURL('image/jpeg', 0.82);
  v.removeAttribute('src');
  v.load();
  return data;
}
"""


class HswWorkerError(RuntimeError):
    pass


@dataclass
class _HswLane:
    """State owned by one Playwright worker thread (one browser + one page)."""

    index: int
    init_done: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    init_error: str | None = None
    loaded_path: str | None = None
    script_cache: dict[str, str] = field(default_factory=dict)
    launch_mode: str = ""
    mode_idx: int = 0
    failures: int = 0
    force_restart: bool = False
    browser_started: float = 0.0
    solves_since_start: int = 0
    solves: int = 0
    errors: int = 0
    restarts: int = 0
    recycles: int = 0
    frames: int = 0
    last_solve_seconds: float = 0.0
    last_error: str | None = None
    last_error_at: float = 0.0


class HswWorker:
    """Pool of Playwright worker threads, safe to submit jobs from any thread."""

    def __init__(self, workers: int | None = None) -> None:
        if workers is None:
            workers = _env_int("HSW_WORKERS", 1)
        count = max(1, min(8, int(workers)))
        self._memory_limit_mb = _container_memory_limit_mb()
        if (
            self._memory_limit_mb is not None
            and self._memory_limit_mb <= 640
            and count > 1
            and not _env_bool("HSW_FORCE_MULTI", False)
        ):
            log.warning(
                "container memory limit is %.0f MB; capping HSW_WORKERS from %d to 1 to avoid OOM restarts "
                "(set HSW_FORCE_MULTI=true to override)",
                self._memory_limit_mb,
                count,
            )
            count = 1
        self._worker_count = count
        self._jobs: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        self._lanes: list[_HswLane] = [_HswLane(index=i) for i in range(self._worker_count)]
        self._lock = threading.Lock()
        self._started = False
        self._closed = False

        # Memory/lifecycle tuning (read once at construction/worker start).
        self._headless_channel = os.environ.get("HSW_HEADLESS_CHANNEL", "chromium-headless-shell").strip()
        self._single_process = _env_bool("HSW_SINGLE_PROCESS", True)
        self._recycle_solves = max(1, _env_int("HSW_RECYCLE_SOLVES", 20))
        self._recycle_seconds = max(30, _env_int("HSW_RECYCLE_SECONDS", 480))
        self._modes = self._build_modes()

    def _build_modes(self) -> list[tuple[str | None, list[str], str]]:
        """Launch modes in preference order (lightest first)."""
        single = ["--single-process", "--no-zygote"]
        modes: list[tuple[str | None, list[str], str]] = []
        ch = self._headless_channel or None
        if ch:
            if self._single_process:
                modes.append((ch, single, f"{ch}+single-process"))
            modes.append((ch, [], ch))
        if self._single_process:
            modes.append((None, single, "chromium+single-process"))
        modes.append((None, [], "chromium"))
        return modes

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self, wait: bool = True, timeout: float = 60.0) -> None:
        with self._lock:
            if not self._started:
                self._started = True
                for lane in self._lanes:
                    lane.thread = threading.Thread(
                        target=self._run_lane,
                        args=(lane,),
                        name=f"hsw-worker-{lane.index + 1}",
                        daemon=True,
                    )
                    lane.thread.start()
        if wait:
            deadline = time.monotonic() + max(0.0, timeout)
            for lane in self._lanes:
                lane.init_done.wait(timeout=max(0.0, deadline - time.monotonic()))

    def close(self, timeout: float = 10.0) -> None:
        with self._lock:
            if self._closed or not self._started:
                return
            self._closed = True
            lanes = list(self._lanes)
        for _ in lanes:
            self._jobs.put(None)
        deadline = time.monotonic() + max(0.0, timeout)
        for lane in lanes:
            if lane.thread is not None:
                lane.thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def stats(self) -> dict[str, Any]:
        with self._lock:
            started = self._started
            closed = self._closed
            lanes = list(self._lanes)
        mode_counts: dict[str, int] = {}
        for lane in lanes:
            if lane.launch_mode:
                mode_counts[lane.launch_mode] = mode_counts.get(lane.launch_mode, 0) + 1
        launch_mode = ", ".join(
            f"{mode} ×{count}" if count > 1 else mode for mode, count in mode_counts.items()
        )
        init_errors = [lane.init_error for lane in lanes if lane.init_error]
        last_error = None
        last_error_at = 0.0
        for lane in lanes:
            if lane.last_error and lane.last_error_at >= last_error_at:
                last_error = lane.last_error
                last_error_at = lane.last_error_at
        return {
            "started": started,
            "closed": closed,
            "workers": self._worker_count,
            "lanes": [
                {
                    "index": lane.index + 1,
                    "alive": bool(lane.thread and lane.thread.is_alive()),
                    "launch_mode": lane.launch_mode,
                    "solves": lane.solves,
                    "errors": lane.errors,
                    "restarts": lane.restarts,
                    "recycles": lane.recycles,
                    "frames": lane.frames,
                    "last_solve_seconds": round(lane.last_solve_seconds, 3),
                    "last_error": lane.last_error,
                    "init_error": lane.init_error,
                }
                for lane in lanes
            ],
            "solves": sum(lane.solves for lane in lanes),
            "solve_errors": sum(lane.errors for lane in lanes),
            "restarts": sum(lane.restarts for lane in lanes),
            "recycles": sum(lane.recycles for lane in lanes),
            "launch_mode": launch_mode,
            "video_frames": sum(lane.frames for lane in lanes),
            "last_solve_seconds": round(max((lane.last_solve_seconds for lane in lanes), default=0.0), 3),
            "last_error": last_error,
            "init_error": init_errors[0] if init_errors else None,
            "memory_limit_mb": round(self._memory_limit_mb, 1) if self._memory_limit_mb is not None else None,
            "rss_mb": _process_rss_mb(),
        }

    # ── public API ───────────────────────────────────────────────────────
    def solve(self, req_token: str, timeout: float = 30.0) -> str:
        if not req_token:
            raise HswWorkerError("empty HSW request token")
        self.start(wait=False)
        job: dict[str, Any] = {"kind": "solve", "token": req_token, "event": threading.Event()}
        self._jobs.put(job)
        if not job["event"].wait(timeout):
            job["cancelled"] = True
            raise HswWorkerError("HSW worker timed out")
        if job.get("error"):
            raise HswWorkerError(str(job["error"]))
        result = job.get("result")
        if not result:
            raise HswWorkerError("HSW returned an empty token")
        return str(result)

    def extract_video_frame(self, video_bytes: bytes, seek: float | str = 0.35, timeout: float = 20.0) -> bytes | None:
        """Decode one JPEG frame from a WebM video using one of the shared browsers."""
        if not video_bytes:
            return None
        self.start(wait=False)
        job: dict[str, Any] = {
            "kind": "video_frame",
            "data": video_bytes,
            "seek": seek,
            "event": threading.Event(),
        }
        self._jobs.put(job)
        if not job["event"].wait(timeout):
            job["cancelled"] = True
            log.warning("video frame extraction timed out")
            return None
        if job.get("error"):
            log.debug("video frame extraction failed: %s", job["error"])
            return None
        return job.get("result")

    # ── worker thread ────────────────────────────────────────────────────
    def _run_lane(self, lane: _HswLane) -> None:
        pw = None
        browser = None
        context = None
        page = None
        http = requests.Session()
        http.headers.update({"User-Agent": "Mozilla/5.0"})
        label_n = f"{lane.index + 1}/{len(self._lanes)}"

        def stop_browser() -> None:
            nonlocal pw, browser, context, page
            for obj, method in ((page, "close"), (context, "close"), (browser, "close"), (pw, "stop")):
                try:
                    if obj is not None:
                        getattr(obj, method)()
                except Exception:
                    pass
            page = None
            context = None
            browser = None
            pw = None
            lane.loaded_path = None
            gc.collect()

        def _route(route) -> None:
            # The page only needs a document context for injected hsw.js;
            # abort every other request so nothing heavy is ever downloaded.
            try:
                if route.request.url.startswith("https://discord.com/"):
                    route.fulfill(status=200, content_type="text/html", body=STUB_HTML)
                else:
                    route.abort()
            except Exception:
                pass

        def start_browser() -> None:
            nonlocal pw, browser, context, page
            if pw is None:
                pw = sync_playwright().start()
            mode_idx = min(lane.mode_idx, len(self._modes) - 1)
            last_exc: Exception | None = None
            for idx in range(mode_idx, len(self._modes)):
                channel, extra_args, label = self._modes[idx]
                launch_kwargs: dict[str, Any] = {"headless": True, "args": list(LAUNCH_ARGS) + list(extra_args)}
                if channel:
                    launch_kwargs["channel"] = channel
                try:
                    browser = pw.chromium.launch(**launch_kwargs)
                    context = browser.new_context(
                        viewport={"width": 1024, "height": 640},
                        java_script_enabled=True,
                        service_workers="block",
                        bypass_csp=True,
                    )
                    page = context.new_page()
                    page.add_init_script('Object.defineProperty(navigator, "webdriver", {"get": () => false});')
                    page.route("**/*", _route)
                    page.goto("https://discord.com/", wait_until="domcontentloaded", timeout=30000)
                    page.set_default_timeout(20000)
                    lane.mode_idx = idx
                    lane.launch_mode = label
                    log.info("HSW browser launched (%s) [worker %s]", label, label_n)
                    emit_terminal("system", "HSW", f"Worker {label_n} browser ready ({label})")
                    lane.loaded_path = None
                    lane.browser_started = time.time()
                    lane.solves_since_start = 0
                    return
                except Exception as exc:
                    # Clean up a half-initialised browser before trying the next mode.
                    last_exc = exc
                    log.debug(
                        "browser launch mode %s failed [worker %s]: %s",
                        label, label_n, str(exc)[:200],
                    )
                    for obj, method in ((page, "close"), (context, "close"), (browser, "close")):
                        try:
                            if obj is not None:
                                getattr(obj, method)()
                        except Exception:
                            pass
                    page = None
                    context = None
                    browser = None
            raise last_exc or RuntimeError("no Chromium launch mode succeeded")

        def page_alive() -> bool:
            if page is None:
                return False
            try:
                if page.is_closed():
                    return False
                # A crashed renderer can leave the page looking open; poke it.
                return page.evaluate("1") == 1
            except Exception:
                return False

        def ensure_browser(force: bool = False, recycle: bool = False) -> None:
            if not force and page_alive():
                return
            prev_started = lane.browser_started
            solved_before = lane.solves_since_start
            if recycle:
                lane.recycles += 1
            else:
                lane.restarts += 1
            try:
                stop_browser()
            except Exception:
                pass
            start_browser()
            if recycle and prev_started:
                log.info(
                    "HSW browser recycled after %d solve(s) / %.0fs [worker %s]",
                    solved_before, time.time() - prev_started, label_n,
                )
                emit_terminal(
                    "system",
                    "HSW",
                    f"Worker {label_n} recycled after {solved_before} solve(s)",
                )

        try:
            try:
                start_browser()
            except Exception as exc:  # browser is retried lazily on the next job
                lane.init_error = repr(exc)
                log.error("Playwright browser launch failed [worker %s]: %s", label_n, exc)
                emit_terminal("error", "HSW", f"Worker {label_n} launch failed: {str(exc)[:110]}")
                try:
                    stop_browser()
                except Exception:
                    pass
            finally:
                lane.init_done.set()

            while True:
                job = self._jobs.get()
                if job is None:
                    break
                if job.get("cancelled"):
                    job["event"].set()
                    continue
                kind = job.get("kind")

                # Planned recycle (solve count / browser age) or forced clean
                # start after repeated failures.
                age = time.time() - lane.browser_started if lane.browser_started else 0.0
                if lane.force_restart or (browser is not None and age >= self._recycle_seconds):
                    lane.force_restart = False
                    try:
                        ensure_browser(force=True, recycle=True)
                    except Exception as exc:
                        log.warning(
                            "HSW scheduled browser recycle failed [worker %s]: %s",
                            label_n, str(exc)[:200],
                        )

                try:
                    if kind == "solve":
                        try:
                            ensure_browser()
                            t0 = time.time()
                            result = self._solve_once(lane, page, http, job["token"])
                            job["result"] = result
                            lane.failures = 0
                            lane.solves_since_start += 1
                            lane.solves += 1
                            lane.last_solve_seconds = time.time() - t0
                            lane.init_error = None
                            if lane.solves_since_start >= self._recycle_solves:
                                lane.force_restart = True
                        except Exception as exc:
                            # Force a clean browser restart + retry once, then give up on this job.
                            try:
                                log.warning(
                                    "HSW solve failed on worker %s (%s); restarting browser and retrying once",
                                    label_n, str(exc)[:200],
                                )
                                ensure_browser(force=True)
                                t0 = time.time()
                                result = self._solve_once(lane, page, http, job["token"])
                                job["result"] = result
                                lane.failures = 0
                                lane.solves_since_start = 1
                                lane.solves += 1
                                lane.last_solve_seconds = time.time() - t0
                                lane.init_error = None
                            except Exception as exc2:
                                job["error"] = f"{type(exc2).__name__}: {exc2}"
                                lane.force_restart = True
                                lane.failures += 1
                                if lane.failures >= 2 and lane.mode_idx < len(self._modes) - 1:
                                    lane.mode_idx += 1
                                    lane.failures = 0
                                    log.warning(
                                        "HSW keeps failing; switching worker %s browser launch mode to %s",
                                        label_n, self._modes[lane.mode_idx][2],
                                    )
                                lane.errors += 1
                                lane.last_error = job["error"]
                                lane.last_error_at = time.time()
                                emit_terminal("error", "HSW", f"Worker {label_n} solve failed: {str(exc2)[:100]}")

                    elif kind == "video_frame":
                        try:
                            ensure_browser()
                            b64 = base64.b64encode(job["data"]).decode("ascii")
                            data_url = page.evaluate(FRAME_JS, [b64, job.get("seek", 0.35)])
                            if isinstance(data_url, str) and "," in data_url:
                                job["result"] = base64.b64decode(data_url.split(",", 1)[1])
                                lane.frames += 1
                            else:
                                job["error"] = "no frame returned"
                        except Exception as exc:
                            job["error"] = f"{type(exc).__name__}: {exc}"
                            lane.force_restart = True
                    else:
                        job["error"] = f"unknown job kind: {kind}"
                finally:
                    job["event"].set()
        finally:
            try:
                stop_browser()
            except Exception:
                pass
            try:
                http.close()
            except Exception:
                pass

    def _solve_once(self, lane: _HswLane, page, http: requests.Session, req_token: str) -> str:
        try:
            decoded = jwt.decode(req_token, options={"verify_signature": False})
        except Exception as exc:
            raise HswWorkerError(f"invalid HSW request JWT: {exc}") from exc
        path = str(decoded.get("l") or "")
        if not path:
            raise HswWorkerError("HSW request JWT missing 'l' path")
        if not path.startswith("/"):
            path = "/" + path
        if lane.loaded_path != path:
            script = lane.script_cache.get(path)
            if script is None:
                url = f"https://newassets.hcaptcha.com{path}/hsw.js"
                response = http.get(url, timeout=20)
                if response.status_code != 200 or len(response.content) < 100:
                    raise HswWorkerError(f"failed to fetch hsw.js ({response.status_code})")
                script = response.text
                if len(lane.script_cache) >= 4:
                    lane.script_cache.clear()
                lane.script_cache[path] = script
            page.add_script_tag(content=script)
            lane.loaded_path = path
        result = page.evaluate(
            "(t) => { if (typeof hsw !== 'function') { throw new Error('hsw not loaded'); } return hsw(t); }",
            req_token,
        )
        if not result or not isinstance(result, str):
            raise HswWorkerError("hsw() returned no token")
        return result
