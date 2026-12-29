"""Contact-sheet previews for new-challenge alerts and batch messages."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("hctracker.preview")

MAX_IMAGE_PIXELS = 40_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

_FONT_CACHE: dict[tuple[int, bool], Any] = {}
_FONT_CANDIDATES = {
    False: [
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ],
    True: [
        "C:/Windows/Fonts/arialbd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ],
}


def _font(size: int, bold: bool = False):
    key = (size, bold)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    for path in _FONT_CANDIDATES[bold] + _FONT_CANDIDATES[False]:
        try:
            font = ImageFont.truetype(path, size)
            _FONT_CACHE[key] = font
            return font
        except Exception:
            continue
    try:
        font = ImageFont.load_default(size=size)
    except Exception:
        font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


@dataclass
class Tile:
    image: Any = None  # PIL.Image, bytes, or None
    badge: str = ""
    label: str = ""


def _coerce_image(value: Any) -> Image.Image | None:
    if value is None:
        return None
    try:
        if isinstance(value, Image.Image):
            img = value
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.load()
            return img.copy()
        if isinstance(value, (bytes, bytearray, memoryview)):
            img = Image.open(io.BytesIO(bytes(value)))
            img.load()
            return img.convert("RGB")
    except Exception as exc:
        log.debug("preview image decode failed: %s", exc)
    return None


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int = 2) -> list[str]:
    text = " ".join(str(text or "").split())
    if not text:
        return []
    words = text.split(" ")
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        try:
            width = draw.textlength(candidate, font=font)
        except Exception:
            width = len(candidate) * 9
        if width <= max_width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    if lines:
        last = lines[-1]
        while last:
            try:
                width = draw.textlength(last + "…", font=font)
            except Exception:
                width = len(last) * 9
            if width <= max_width:
                break
            last = last[:-1]
        lines[-1] = (last.rstrip() + "…") if last else "…"
    return lines


def _ellipsize(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    text = " ".join(str(text or "").split())
    while text:
        try:
            if draw.textlength(text, font=font) <= max_width:
                return text
        except Exception:
            return text[:40]
        text = text[:-1]
    return ""


def make_contact_sheet(
    header_lines: list[str],
    tiles: list[Tile],
    *,
    cols: int = 4,
    width: int = 1280,
    tile_height: int | None = None,
    max_tiles: int = 12,
) -> bytes:
    """Compose a header + grid of images and return JPEG bytes."""
    tiles = list(tiles)[:max_tiles]
    pad = 20
    gap = 12
    top_bar = 6
    max_text_width = width - 2 * pad

    # Measure header text with a scratch draw object.
    scratch = ImageDraw.Draw(Image.new("RGB", (width, 10)))
    title_font = _font(26, bold=True)
    line_font = _font(18)
    wrapped: list[tuple[str, Any, tuple[int, int, int], int]] = []
    for idx, line in enumerate(header_lines):
        if not line:
            continue
        font = title_font if idx == 0 else line_font
        color = (248, 250, 252) if idx == 0 else (191, 219, 254)
        for wrapped_line in _wrap_text(scratch, line, font, max_text_width, max_lines=2):
            wrapped.append((wrapped_line, font, color, 34 if idx == 0 else 25))

    header_h = pad
    for _, _, _, line_h in wrapped:
        header_h += line_h
    header_h += pad - 6

    cols_eff = max(1, min(cols, max(1, len(tiles))))
    if tile_height is None:
        if cols_eff >= 3:
            tile_height = 220
        elif cols_eff == 2:
            tile_height = 330
        else:
            tile_height = 380
    tile_w = max(80, (width - 2 * pad - (cols_eff - 1) * gap) // cols_eff)

    rows = (len(tiles) + cols_eff - 1) // cols_eff if tiles else 0
    tiles_h = (rows * tile_height + max(0, rows - 1) * gap + gap) if rows else 0
    height = top_bar + header_h + tiles_h + (0 if rows else pad)

    sheet = Image.new("RGB", (width, height), (15, 23, 42))
    draw = ImageDraw.Draw(sheet)

    # Accent bar.
    draw.rectangle([0, 0, width, top_bar], fill=(56, 189, 248))
    draw.rectangle([0, top_bar, width, top_bar + 3], fill=(14, 165, 233))

    # Header text.
    y = top_bar + pad
    for text, font, color, line_h in wrapped:
        draw.text((pad, y), text, font=font, fill=color)
        y += line_h

    # Tiles.
    if tiles:
        draw.line([(pad, top_bar + header_h - 8), (width - pad, top_bar + header_h - 8)], fill=(30, 41, 59), width=1)
        y = top_bar + header_h
        label_font = _font(15, bold=False)
        badge_font = _font(13, bold=True)
        for idx, tile in enumerate(tiles):
            row = idx // cols_eff
            col = idx % cols_eff
            x = pad + col * (tile_w + gap)
            ty = y + row * (tile_height + gap)
            draw.rounded_rectangle(
                [x, ty, x + tile_w - 1, ty + tile_height - 1],
                radius=10,
                fill=(24, 33, 52),
                outline=(51, 65, 85),
                width=1,
            )
            img = _coerce_image(tile.image)
            inner_pad = 6
            if img is not None:
                try:
                    img.thumbnail((tile_w - inner_pad * 2, tile_height - inner_pad * 2), Image.Resampling.LANCZOS)
                    ix = x + (tile_w - img.width) // 2
                    iy = ty + (tile_height - img.height) // 2
                    sheet.paste(img, (ix, iy))
                except Exception as exc:
                    log.debug("tile render failed: %s", exc)
            else:
                msg = "preview unavailable"
                try:
                    mw = draw.textlength(msg, font=label_font)
                except Exception:
                    mw = 120
                draw.text((x + (tile_w - mw) // 2, ty + tile_height // 2 - 10), msg, font=label_font, fill=(100, 116, 139))

            if tile.badge:
                try:
                    bw = int(draw.textlength(tile.badge, font=badge_font)) + 16
                except Exception:
                    bw = 90
                b_low = tile.badge.lower()
                badge_bg = (
                    (79, 70, 229) if "drag" in b_low
                    else (217, 119, 6) if "video" in b_low
                    else (2, 132, 199)
                )
                draw.rounded_rectangle([x + 8, ty + 8, x + 8 + bw, ty + 30], radius=6, fill=badge_bg)
                draw.text((x + 16, ty + 11), tile.badge, font=badge_font, fill=(255, 255, 255))

            if tile.label:
                bar_h = 26
                draw.rectangle([x + 1, ty + tile_height - bar_h, x + tile_w - 2, ty + tile_height - 2], fill=(15, 23, 42))
                label = _ellipsize(draw, tile.label, label_font, tile_w - 16)
                draw.text((x + 10, ty + tile_height - bar_h + 4), label, font=label_font, fill=(226, 232, 240))

    out = io.BytesIO()
    sheet.save(out, format="JPEG", quality=82, optimize=True)
    data = out.getvalue()
    if len(data) > 900_000:
        out = io.BytesIO()
        sheet.save(out, format="JPEG", quality=68, optimize=True)
        data = out.getvalue()
    return data


def compose_task_image(task_dir: Path, task_meta: dict[str, Any]) -> Image.Image | None:
    """Open the task's background image and paste drag entities at their coords."""
    bg_name = task_meta.get("bg_file")
    if not bg_name:
        return None
    bg_path = task_dir / bg_name
    try:
        base = Image.open(bg_path)
        base.load()
        base = base.convert("RGB")
    except Exception as exc:
        log.debug("could not open task image %s: %s", bg_path, exc)
        return None

    for ent in task_meta.get("entities") or []:
        ent_file = ent.get("file")
        if not ent_file:
            continue
        coords = ent.get("coords")
        size = ent.get("size")
        try:
            ent_img = Image.open(task_dir / ent_file)
            ent_img.load()
            ent_img = ent_img.convert("RGBA")
            if isinstance(coords, (list, tuple)) and len(coords) >= 2:
                x, y = int(coords[0]), int(coords[1])
            else:
                continue
            if isinstance(size, (list, tuple)) and len(size) >= 2 and int(size[0]) > 0 and int(size[1]) > 0:
                w, h = int(size[0]), int(size[1])
                if ent_img.size != (w, h):
                    ent_img = ent_img.resize((w, h), Image.Resampling.LANCZOS)
            base.paste(ent_img, (x, y), ent_img.getchannel("A"))
        except Exception as exc:
            log.debug("could not composite entity %s: %s", ent_file, exc)
    return base
