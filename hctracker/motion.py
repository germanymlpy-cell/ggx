"""Built-in realistic mouse motion generator for hCaptcha.

Ported from the existing scraper_v2.py so the bot has no NumPy/SciPy dependency.
"""

from __future__ import annotations

import math
import random
import string
import time
from typing import Any

CHROME_VER = "131"
UA = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CHROME_VER}.0.0.0 Safari/537.36"
)
SEC_CH_UA = f'"Google Chrome";v="{CHROME_VER}", "Chromium";v="{CHROME_VER}", "Not_A Brand";v="24"'

COMMON_SCREEN_SIZES = [
    (1280, 720),
    (1366, 768),
    (1440, 900),
    (1600, 900),
    (1920, 1080),
    (2560, 1440),
]


def _get_ms() -> int:
    return int(time.time() * 1000)


def _distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.sqrt((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2)


def _rand_point(bbox: tuple[tuple[int, int], tuple[int, int]]) -> tuple[int, int]:
    x1, y1 = int(bbox[0][0]), int(bbox[0][1])
    x2, y2 = int(bbox[1][0]), int(bbox[1][1])
    return random.randint(min(x1, x2), max(x1, x2)), random.randint(min(y1, y2), max(y1, y2))


def _windmouse(
    start: tuple[float, float],
    goal: tuple[float, float],
    screen_size: tuple[int, int],
    max_points: int = 30,
    gravity: float = 9,
    wind: float = 3,
    max_step: float = 15,
) -> list[list[float]]:
    current = [float(start[0]), float(start[1])]
    points: list[list[float]] = [[current[0], current[1], _get_ms()]]
    while _distance((current[0], current[1]), goal) > 1 and len(points) < max_points:
        gv = [goal[0] - current[0], goal[1] - current[1]]
        gm = math.sqrt(gv[0] ** 2 + gv[1] ** 2)
        if gm > 0:
            gv = [gv[0] / gm * gravity, gv[1] / gm * gravity]
        wa = random.uniform(0, 2 * math.pi)
        wv = [math.cos(wa) * wind, math.sin(wa) * wind]
        force = [gv[0] + wv[0], gv[1] + wv[1]]
        fm = math.sqrt(force[0] ** 2 + force[1] ** 2)
        if fm > max_step:
            force = [force[0] / fm * max_step, force[1] / fm * max_step]
        current = [current[0] + force[0], current[1] + force[1]]
        current[0] = max(0, min(screen_size[0], current[0]))
        current[1] = max(0, min(screen_size[1], current[1]))
        points.append([int(current[0]), int(current[1]), _get_ms()])
    points[-1] = [goal[0], goal[1], points[-1][2]]
    return points


def _periods(timestamps: list[int]) -> float:
    if len(timestamps) < 2:
        return 0
    p = [timestamps[i + 1] - timestamps[i] for i in range(len(timestamps) - 1)]
    return sum(p) / len(p) if p else 0


def generate_motion_data(host: str = "discord.com") -> dict[str, Any]:
    """Generate realistic mouse motion data for hCaptcha."""
    sw, sh = random.choice(COMMON_SCREEN_SIZES)
    widget_id = "0" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    pos = _rand_point(((0, 0), (sw, sh)))
    widget_pos = _rand_point(((0, 0), (sw - 150, sh - 38)))
    check_box = (widget_pos[0] + 16, widget_pos[1] + 23, widget_pos[0] + 44, widget_pos[1] + 51)
    goal = _rand_point(((check_box[0], check_box[1]), (check_box[2], check_box[3])))

    mm = _windmouse(pos, goal, (sw, sh), 30)
    mm_rel = [[x - widget_pos[0], y - widget_pos[1], t] for x, y, t in mm]
    mm_mp = _periods([int(p[2]) for p in mm])

    n_clicks = random.randint(1, 3)
    md_events, mu_events = [], []
    for _ in range(n_clicks):
        base = mm_rel[-1]
        jx = base[0] + random.randint(-2, 2)
        jy = base[1] + random.randint(-2, 2)
        md_t = _get_ms()
        md_events.append([jx, jy, md_t])
        mu_events.append([jx, jy, md_t + random.randint(80, 180)])

    tl_pos = _rand_point(((0, 0), (sw, sh)))
    tl_goal = _rand_point(((0, 0), (sw, sh)))
    tl_mm = _windmouse(tl_pos, tl_goal, (sw, sh), 60)
    tl_mm_lists = [[x, y, t] for x, y, t in tl_mm]

    cores = random.choice([2, 4, 6, 8, 12, 16])
    lang = random.choice(["en-US", "nl-NL", "de-DE"])
    touch = random.choice([0, 1, 5])

    return {
        "st": _get_ms(),
        "mm": mm_rel,
        "mm-mp": mm_mp,
        "md": md_events,
        "md-mp": _periods([int(e[2]) for e in md_events]) if len(md_events) > 1 else 0,
        "mu": mu_events,
        "mu-mp": _periods([int(e[2]) for e in mu_events]) if len(mu_events) > 1 else 0,
        "v": 1,
        "topLevel": {
            "inv": False,
            "st": _get_ms(),
            "sc": {
                "availWidth": sw,
                "availHeight": sh,
                "width": sw,
                "height": sh,
                "colorDepth": 24,
                "pixelDepth": 24,
                "top": 0,
                "left": 0,
                "availTop": 0,
                "availLeft": 0,
                "mozOrientation": "landscape-primary",
                "onmozorientationchange": None,
            },
            "nv": {
                "permissions": {},
                "pdfViewerEnabled": True,
                "doNotTrack": "unspecified",
                "maxTouchPoints": touch,
                "mediaCapabilities": {},
                "vendor": "Google Inc.",
                "vendorSub": "Chrome",
                "cookieEnabled": True,
                "mediaDevices": {},
                "serviceWorker": {},
                "credentials": {},
                "clipboard": {},
                "mediaSession": {},
                "webdriver": False,
                "hardwareConcurrency": cores,
                "geolocation": {},
                "userAgent": UA,
                "language": lang,
                "languages": ["en-US", "en"],
                "locks": {},
                "onLine": True,
                "storage": {},
                "connection": {},
                "bluetooth": {},
                "usb": {},
                "scheduling": {},
                "wakeLock": {},
                "xr": {},
                "plugins": [
                    "Chrome PDF Plugin",
                    "Chrome PDF Viewer",
                    "Native Client",
                    "Widevine Content Decryption Module",
                ],
            },
            "dr": "",
            "exec": False,
            "wn": [[sw, sh, 1, _get_ms()]],
            "wn-mp": 0,
            "xy": [[0, 0, 1, _get_ms()]],
            "xy-mp": 0,
            "mm": tl_mm_lists,
            "mm-mp": _periods([int(p[2]) for p in tl_mm_lists]),
        },
        "session": [],
        "widgetList": [widget_id],
        "widgetId": widget_id,
        "href": f"https://{host}/",
        "prev": {
            "escaped": False,
            "passed": False,
            "expiredChallenge": False,
            "expiredResponse": False,
        },
    }
