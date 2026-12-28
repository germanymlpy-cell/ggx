"""Persistent Playwright worker for HSW tokens and video frame extraction.

Launching Chromium per token is slow (~1-2 s). A single background thread owns
one browser + one page and reuses it for every token, which brings HSW down to
~0.1 s. It is also used to decode WebM video challenges into preview frames,
reusing the same browser instead of starting a second one (important on the
512 MB Render free tier).
"""

from __future__ import annotations

import base64
import logging
import queue
import threading
import time
from typing import Any

import jwt
import requests
from playwright.sync_api import sync_playwright

log = logging.getLogger("hctracker.hsw")

LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-background-networking",
    "--disable-extensions",
    "--disable-default-apps",
    "--disable-sync",
    "--disable-translate",
    "--metrics-recording-only",
    "--mute-audio",
    "--no-first-run",
    "--hide-scrollbars",
    "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints",
    "--js-flags=--max-old-space-size=128",
]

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


class HswWorker:
    """Single-threaded Playwright worker, safe to submit jobs from any thread."""

    def __init__(self) -> None:
        self._jobs: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._started = False
        self._closed = False
        self._init_done = threading.Event()
        self._init_error: str | None = None
        self._loaded_path: str | None = None
        self._solves = 0
        self._errors = 0
        self._restarts = 0
        self._frames = 0
        self._last_solve_seconds = 0.0
        self._last_error: str | None = None

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self, wait: bool = True, timeout: float = 60.0) -> None:
        with self._lock:
            if not self._started:
                self._started = True
                self._thread = threading.Thread(target=self._run, name="hsw-worker", daemon=True)
                self._thread.start()
        if wait:
            self._init_done.wait(timeout=timeout)

    def close(self, timeout: float = 10.0) -> None:
        with self._lock:
            if self._closed or not self._started:
                return
            self._closed = True
        self._jobs.put(None)
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "started": self._started,
                "closed": self._closed,
                "solves": self._solves,
                "solve_errors": self._errors,
                "restarts": self._restarts,
                "video_frames": self._frames,
                "last_solve_seconds": round(self._last_solve_seconds, 3),
                "last_error": self._last_error,
                "init_error": self._init_error,
            }

    # ── public API ───────────────────────────────────────────────────────
    def solve(self, req_token: str, timeout: float = 30.0) -> str:
        if not req_token:
            raise HswWorkerError("empty HSW request token")
        self.start(wait=False)
        job: dict[str, Any] = {"kind": "solve", "token": req_token, "event": threading.Event()}
        self._jobs.put(job)
        if not job["event"].wait(timeout):
            raise HswWorkerError("HSW worker timed out")
        if job.get("error"):
            raise HswWorkerError(str(job["error"]))
        result = job.get("result")
        if not result:
            raise HswWorkerError("HSW returned an empty token")
        return str(result)

    def extract_video_frame(self, video_bytes: bytes, seek: float | str = 0.35, timeout: float = 20.0) -> bytes | None:
        """Decode one JPEG frame from a WebM video using the shared browser."""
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
            log.warning("video frame extraction timed out")
            return None
        if job.get("error"):
            log.debug("video frame extraction failed: %s", job["error"])
            return None
        return job.get("result")

    # ── worker thread ────────────────────────────────────────────────────
    def _run(self) -> None:
        pw = None
        browser = None
        page = None
        http = requests.Session()
        http.headers.update({"User-Agent": "Mozilla/5.0"})

        def stop_browser():
            nonlocal pw, browser, page
            for obj, method in ((page, "close"), (browser, "close"), (pw, "stop")):
                try:
                    if obj is not None:
                        getattr(obj, method)()
                except Exception:
                    pass
            page = None
            browser = None
            pw = None
            self._loaded_path = None

        def start_browser():
            nonlocal pw, browser, page
            if pw is None:
                pw = sync_playwright().start()
            browser = pw.chromium.launch(headless=True, args=LAUNCH_ARGS)
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.add_init_script('Object.defineProperty(navigator, "webdriver", {"get": () => false});')
            page.route(
                "https://discord.com/",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<!doctype html><html><head><title>hCaptcha</title></head><body></body></html>",
                ),
            )
            page.goto("https://discord.com/", wait_until="domcontentloaded", timeout=30000)
            page.set_default_timeout(20000)
            self._loaded_path = None

        def ensure_browser():
            nonlocal page
            if page is not None:
                try:
                    if not page.is_closed():
                        return
                except Exception:
                    pass
            with self._lock:
                self._restarts += 1
            try:
                stop_browser()
            except Exception:
                pass
            start_browser()

        try:
            try:
                start_browser()
            except Exception as exc:  # browser is retried lazily on the next job
                with self._lock:
                    self._init_error = repr(exc)
                log.error("Playwright browser launch failed: %s", exc)
                try:
                    stop_browser()
                except Exception:
                    pass
            finally:
                self._init_done.set()

            while True:
                job = self._jobs.get()
                if job is None:
                    break
                kind = job.get("kind")

                if kind == "solve":
                    try:
                        ensure_browser()
                        t0 = time.time()
                        result = self._solve_once(page, http, job["token"])
                        job["result"] = result
                        with self._lock:
                            self._solves += 1
                            self._last_solve_seconds = time.time() - t0
                            self._init_error = None
                    except Exception as exc:
                        # One browser restart + retry, then give up on this job.
                        try:
                            log.warning("HSW solve failed (%s); restarting browser and retrying once", exc)
                            ensure_browser()
                            result = self._solve_once(page, http, job["token"])
                            job["result"] = result
                            with self._lock:
                                self._solves += 1
                                self._init_error = None
                        except Exception as exc2:
                            job["error"] = f"{type(exc2).__name__}: {exc2}"
                            with self._lock:
                                self._errors += 1
                                self._last_error = job["error"]

                elif kind == "video_frame":
                    try:
                        ensure_browser()
                        b64 = base64.b64encode(job["data"]).decode("ascii")
                        data_url = page.evaluate(FRAME_JS, [b64, job.get("seek", 0.35)])
                        if isinstance(data_url, str) and "," in data_url:
                            job["result"] = base64.b64decode(data_url.split(",", 1)[1])
                            with self._lock:
                                self._frames += 1
                        else:
                            job["error"] = "no frame returned"
                    except Exception as exc:
                        job["error"] = f"{type(exc).__name__}: {exc}"
                else:
                    job["error"] = f"unknown job kind: {kind}"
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

    def _solve_once(self, page, http: requests.Session, req_token: str) -> str:
        try:
            decoded = jwt.decode(req_token, options={"verify_signature": False})
        except Exception as exc:
            raise HswWorkerError(f"invalid HSW request JWT: {exc}") from exc
        path = str(decoded.get("l") or "")
        if not path:
            raise HswWorkerError("HSW request JWT missing 'l' path")
        if not path.startswith("/"):
            path = "/" + path
        if self._loaded_path != path:
            url = f"https://newassets.hcaptcha.com{path}/hsw.js"
            response = http.get(url, timeout=20)
            if response.status_code != 200 or len(response.content) < 100:
                raise HswWorkerError(f"failed to fetch hsw.js ({response.status_code})")
            page.add_script_tag(content=response.text)
            self._loaded_path = path
        result = page.evaluate(
            "(t) => { if (typeof hsw !== 'function') { throw new Error('hsw not loaded'); } return hsw(t); }",
            req_token,
        )
        if not result or not isinstance(result, str):
            raise HswWorkerError("hsw() returned no token")
        return result
