"""Default sitekeys, baseline challenge catalogue and labels.

Default sitekeys come from public hCaptcha integrations (Discord, hCaptcha
demo/accounts, Lever). Public sitekeys are not secrets. The baseline prompt
list is seeded so the tracker starts quiet and only alerts on genuinely new
challenge families. Set SEED_BASELINE=false to alert on everything instead.
"""

from __future__ import annotations

from typing import Any

DEFAULT_TARGETS: list[dict[str, Any]] = [
    {
        "sitekey": "4c672d35-0701-42b2-88c3-78380b0db560",
        "host": "discord.com",
        "label": "Discord (classic)",
        "enabled": True,
        "note": "Main Discord key; drag & drop, area select and video.",
    },
    {
        "sitekey": "a9b5fb07-92ff-493f-86fe-352a2803b3df",
        "host": "discord.com",
        "label": "Discord",
        "enabled": True,
        "note": "Second Discord key; good drag & drop / area select yield.",
    },
    {
        "sitekey": "471c62d2-22ce-4903-9ce0-0132d0018b03",
        "host": "accounts.hcaptcha.com",
        "label": "hCaptcha demo (easy)",
        "enabled": True,
        "note": "",
    },
    {
        "sitekey": "92b86a5a-2e4b-4a3a-b899-6c5753ba94c3",
        "host": "accounts.hcaptcha.com",
        "label": "hCaptcha demo (moderate)",
        "enabled": True,
        "note": "",
    },
    {
        "sitekey": "e33f87f8-88ec-4e1a-9a13-df9bbb1d8120",
        "host": "accounts.hcaptcha.com",
        "label": "Enterprise (Lever)",
        "enabled": True,
        "note": "Yields drag & drop and unusual area-select prompts.",
    },
    {
        "sitekey": "f5561ba9-8f1e-40ca-9b5b-a0b3f719ef34",
        "host": "accounts.hcaptcha.com",
        "label": "Discord Enterprise",
        "enabled": False,
        "note": "Auto-passes from datacenter IPs; kept for reference. Enable to test.",
    },
]

# hCaptcha occasionally hands out slightly different keys for the same public
# integration. These are safe fallbacks the bot can use if a default host dies.
SITEKEY_LABELS: dict[str, str] = {
    "4c672d35-0701-42b2-88c3-78380b0db560": "Discord (classic)",
    "a9b5fb07-92ff-493f-86fe-352a2803b3df": "Discord",
    "f5561ba9-8f1e-40ca-9b5b-a0b3f719ef34": "Discord Enterprise",
    "471c62d2-22ce-4903-9ce0-0132d0018b03": "hCaptcha demo (easy)",
    "92b86a5a-2e4b-4a3a-b899-6c5753ba94c3": "hCaptcha demo (moderate)",
    "e33f87f8-88ec-4e1a-9a13-df9bbb1d8120": "Enterprise (Lever)",
    "a6a1d5ce-612d-472d-8e37-7601408fbc09": "hCaptcha accounts",
}

# Baseline families. `kind` is one of: click (still area-select image),
# drag (image_drag_drop), video (area-select with vlas=true). `aliases` are
# additional wordings that belong to the same family.
CATALOG_VERSION = 2

_BASELINE_RAW: list[dict[str, Any]] = [
    # ── Click / area-select still images ──────────────────────────────────
    {"prompt": "Click all cells where two lines overlap", "kind": "click",
     "aliases": ["Click on all cells where two lines overlap",
                 "Please click on all cells where the two lines overlap"]},
    {"prompt": "Click all spheres with two rings", "kind": "click"},
    {"prompt": "Click on the three characters that are partly blocked by a line", "kind": "click"},
    {"prompt": "Click on the two shortest towers", "kind": "click"},
    {"prompt": "Click the 2 arrows pointing towards the shape", "kind": "click"},
    {"prompt": "Click the object that does not fit the column pattern", "kind": "click"},
    {"prompt": "Click the three arrows that break the pattern", "kind": "click"},
    {"prompt": "Click the three matching shapes", "kind": "click",
     "aliases": ["Find the FOUR identical shapes", "Click the FOUR matching shapes",
                 "Find the three matching shapes", "Find the three identical shapes"]},
    {"prompt": "Drag the matching item into the gap that completes the pattern", "kind": "click"},
    {"prompt": "Find all animals capable of climbing vertical tree trunks", "kind": "click"},
    {"prompt": "Find all the animals with wings", "kind": "click",
     "aliases": ["Select every animal that has wings", "Select all animals with wings",
                 "Find all animals with wings", "Select every animal with wings"]},
    {"prompt": "Find the two objects that do not belong", "kind": "click"},
    {"prompt": "Identify objects that are too heavy to lift with one hand", "kind": "click"},
    {"prompt": "Please click on the numbers that have the same value", "kind": "click"},
    {"prompt": "Please click on the part of the image that was tampered with", "kind": "click"},
    {"prompt": "Please click on the two icons that are different from the others", "kind": "click"},
    {"prompt": "Please click on the two lines that are shorter", "kind": "click"},
    {"prompt": "Please click on the two points where the line breaks", "kind": "click"},
    {"prompt": "Please click on the two stars", "kind": "click"},
    {"prompt": "Please click on the two tiles that break the pattern", "kind": "click"},
    {"prompt": "Select all animal icons based on the counts shown", "kind": "click"},
    {"prompt": "Select all the cats", "kind": "click",
     "aliases": ["Select all cats", "Click all the cats"]},
    {"prompt": "Select everything that can float", "kind": "click"},
    {"prompt": "Select the three animals you would usually see on a farm", "kind": "click"},
    {"prompt": "Pick the things that hang from a ceiling", "kind": "click"},
    {"prompt": "Click on any animal that flies", "kind": "click"},
    {"prompt": "Select all cooking tools", "kind": "click"},
    {"prompt": "Click on the item that lights up when you press a button", "kind": "click"},
    {"prompt": "Click every purple dinosaur", "kind": "click"},
    {"prompt": "Select every animal that is swimming", "kind": "click",
     "aliases": ["Find all the animals that are swimming"]},
    {"prompt": "Click the animals that would fit in a small car in real life", "kind": "click"},
    # ── Drag & drop ───────────────────────────────────────────────────────
    {"prompt": "Drag each character to its matching character", "kind": "drag"},
    {"prompt": "Drag each shape to its matching outline", "kind": "drag"},
    {"prompt": "Drag the correct icon to complete the circle", "kind": "drag"},
    {"prompt": "Drag the letter to the place where it fits", "kind": "drag"},
    {"prompt": "Drag the matching puzzle piece into the gap to fix the image", "kind": "drag"},
    {"prompt": "Drag the pipe to help the cow reach the other side", "kind": "drag"},
    {"prompt": "Drag the shape to the place where it fits", "kind": "drag"},
    {"prompt": "Drag the tile to make a line of three matching shapes", "kind": "drag"},
    {"prompt": "Move the vial into the empty slot matching its shape", "kind": "drag"},
    {"prompt": "Please drag the element to the place where it fits", "kind": "drag"},
    {"prompt": "Please drag the spaceship to the star", "kind": "drag"},
    {"prompt": "Please drag the square to the loop that is closed", "kind": "drag"},
    {"prompt": "Drag each shape to the place where it fits", "kind": "drag"},
    {"prompt": "Drop the tile onto the slot linked to the matching shapes", "kind": "drag"},
    # ── Video challenges ──────────────────────────────────────────────────
    {"prompt": "Click on the circle", "kind": "video"},
    {"prompt": "Click on the cross", "kind": "video"},
    {"prompt": "Click on the letter that is part of this group: aeiou", "kind": "video"},
    {"prompt": "Click on the shape that does not match the others", "kind": "video"},
    {"prompt": "Click on the shape where the dots converge", "kind": "video"},
    {"prompt": "Click on the star", "kind": "video"},
    {"prompt": "Click the basket that receives the most eggs", "kind": "video"},
    {"prompt": "Find the item powered by electricity", "kind": "video"},
    {"prompt": "Identify and click the animal that the ball hit", "kind": "video"},
    {"prompt": "Identify the icon whose movement stands out from the rest", "kind": "video",
     "aliases": ["Choose the icon that moves differently from the other icons",
                 "Choose the icon that moves differently",
                 "Find the icon that moves differently from the other icons",
                 "Identify the icon whose movement stands out",
                 "Choose the icon that moves differently from the rest"]},
    {"prompt": "Select the island the hopping animal did not land on", "kind": "video"},
    {"prompt": "Tap the trampoline beneath the animal that jumps the highest", "kind": "video",
     "aliases": ["Click the trampoline underneath the animal that jumps the highest"]},
]

_KIND_MAP = {
    "click": ("image_label_area_select", 0),
    "drag": ("image_drag_drop", 0),
    "video": ("image_label_area_select", 1),
}


def baseline_entries() -> list[dict[str, Any]]:
    """Flatten baseline groups into rows ready for storage seeding."""
    rows: list[dict[str, Any]] = []
    for group in _BASELINE_RAW:
        request_type, is_video_int = _KIND_MAP[group["kind"]]
        prompt = group["prompt"]
        aliases = [prompt] + list(group.get("aliases", []))
        rows.append(
            {
                "display_text": prompt,
                "kind": group["kind"],
                "request_type": request_type,
                "is_video": bool(is_video_int),
                "aliases": aliases,
            }
        )
    return rows
