"""Perceptual image fingerprints + reference-image compressor (Pillow only).

Used for two things:
  * `/scrap reference:<image>` - compress the user supplied reference image and
    quickly find hCaptcha task images that show the same picture.
  * fast candidate screening without downloading full-resolution images again.

Every image is reduced to: 64-bit pHash (DCT), 64-bit dHash, 64-bit aHash,
a 16x16 standardized grayscale vector and mean RGB colour. Pure Python, no
NumPy needed.
"""

from __future__ import annotations

import hashlib
import io
import math
from dataclasses import dataclass, field
from typing import Any, Iterable

from PIL import Image, ImageOps, UnidentifiedImageError

Image.MAX_IMAGE_PIXELS = 40_000_000

# ── DCT matrix (32x32, type-II orthonormal-ish) ────────────────────────────
_DCT_N = 32
_DCT: list[list[float]] = []
for _u in range(_DCT_N):
    _row = []
    _alpha = math.sqrt(1.0 / _DCT_N) if _u == 0 else math.sqrt(2.0 / _DCT_N)
    for _x in range(_DCT_N):
        _row.append(_alpha * math.cos(math.pi * (2 * _x + 1) * _u / (2 * _DCT_N)))
    _DCT.append(_row)


def _popcount64(x: int) -> int:
    x &= 0xFFFFFFFFFFFFFFFF
    try:
        return x.bit_count()
    except AttributeError:  # pragma: no cover - Python < 3.10
        return bin(x).count("1")


def _to_rgb(img: Image.Image, flatten: tuple[int, int, int] = (128, 128, 128)) -> Image.Image:
    """Convert any Pillow image to RGB, flattening transparency onto `flatten`."""
    try:
        img.seek(0)
    except Exception:
        pass
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, flatten)
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _gray_values(img: Image.Image, w: int, h: int) -> list[int]:
    small = img.resize((w, h), Image.Resampling.LANCZOS).convert("L")
    return list(small.tobytes())


def _bits_to_int(bits: list[bool]) -> int:
    value = 0
    for bit in bits:
        value = (value << 1) | (1 if bit else 0)
    return value


def _dhash(gray: list[int], w: int, h: int) -> int:
    bits: list[bool] = []
    for y in range(h):
        row = y * w
        for x in range(w - 1):
            bits.append(gray[row + x] > gray[row + x + 1])
    return _bits_to_int(bits)


def _ahash(gray: list[int]) -> int:
    mean = sum(gray) / max(1, len(gray))
    return _bits_to_int([v > mean for v in gray])


def _phash(gray: list[int], w: int, h: int) -> int:
    # 2D DCT, only low frequencies 8x8 (excl. DC) are needed.
    dct = _DCT
    rows: list[list[float]] = []
    for u in range(8):
        du = dct[u]
        out_row: list[float] = []
        for v in range(8):
            dv = dct[v]
            total = 0.0
            for y in range(h):
                dy = dv[y]
                base = y * w
                s = 0.0
                for x in range(w):
                    s += (gray[base + x] - 128) * du[x]
                total += s * dy
            out_row.append(total)
        rows.append(out_row)
    coeffs = [rows[u][v] for u in range(8) for v in range(8) if not (u == 0 and v == 0)]
    ordered = sorted(coeffs)
    median = (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2.0
    return _bits_to_int([c > median for c in coeffs])


CROP_SCALES = (0.95, 0.88, 0.78)


@dataclass
class ImageFingerprint:
    phash: int
    dhash: int
    ahash: int
    gray_vec: tuple[float, ...]  # 16x16 = 256, zero-mean unit-norm
    color: tuple[float, float, float]  # mean RGB 0..255
    width: int = 0
    height: int = 0
    aspect: float = 1.0
    crops: tuple["ImageFingerprint", ...] = ()  # center-crop fingerprints for robustness

    def as_dict(self) -> dict[str, Any]:
        return {
            "phash": f"{self.phash:016x}",
            "dhash": f"{self.dhash:016x}",
            "ahash": f"{self.ahash:016x}",
            "color": [round(c, 1) for c in self.color],
            "size": [self.width, self.height],
            "crops": len(self.crops),
        }


def _normalize(vec: list[float]) -> tuple[float, ...]:
    mean = sum(vec) / max(1, len(vec))
    centered = [v - mean for v in vec]
    norm = math.sqrt(sum(v * v for v in centered)) or 1.0
    return tuple(v / norm for v in centered)


def _core_fingerprint(img: Image.Image) -> ImageFingerprint:
    width, height = img.size
    ph = _phash(_gray_values(img, 32, 32), 32, 32)
    dh = _dhash(_gray_values(img, 9, 8), 9, 8)
    ah = _ahash(_gray_values(img, 8, 8))
    vec = _normalize([float(v) for v in _gray_values(img, 16, 16)])
    raw = img.resize((8, 8), Image.Resampling.BILINEAR).tobytes()
    n = max(1, len(raw) // 3)
    color = (
        sum(raw[0::3]) / n,
        sum(raw[1::3]) / n,
        sum(raw[2::3]) / n,
    )
    return ImageFingerprint(
        phash=ph,
        dhash=dh,
        ahash=ah,
        gray_vec=vec,
        color=color,
        width=width,
        height=height,
        aspect=width / max(1, height),
    )


def fingerprint_pil(
    src: Image.Image,
    *,
    flatten: tuple[int, int, int] = (128, 128, 128),
    with_crops: bool = True,
) -> ImageFingerprint | None:
    try:
        img = _to_rgb(src, flatten)
        width, height = img.size
        if width < 8 or height < 8:
            return None
        fp = _core_fingerprint(img)
        if with_crops and width >= 64 and height >= 64:
            crops: list[ImageFingerprint] = []
            for scale in CROP_SCALES:
                cw, ch = int(round(width * scale)), int(round(height * scale))
                x0, y0 = (width - cw) // 2, (height - ch) // 2
                crops.append(_core_fingerprint(img.crop((x0, y0, x0 + cw, y0 + ch))))
            fp.crops = tuple(crops)
        return fp
    except Exception:
        return None


def fingerprint_image_bytes(data: bytes) -> ImageFingerprint | None:
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            return fingerprint_pil(img)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None


def fingerprint_file(path: Any) -> ImageFingerprint | None:
    try:
        with open(path, "rb") as fh:
            return fingerprint_image_bytes(fh.read())
    except OSError:
        return None


@dataclass
class Comparison:
    match: bool
    score: float
    phash_dist: int
    dhash_dist: int
    ahash_dist: int
    gray_cos: float
    color_delta: float  # 0..1, mean abs RGB difference / 255
    method: str = "perceptual"

    def as_dict(self) -> dict[str, Any]:
        return {
            "match": self.match,
            "score": round(self.score, 4),
            "phash_dist": self.phash_dist,
            "dhash_dist": self.dhash_dist,
            "ahash_dist": self.ahash_dist,
            "gray_cos": round(self.gray_cos, 4),
            "color_delta": round(self.color_delta, 4),
            "method": self.method,
        }


# Matching thresholds, tuned on hCaptcha images (see tests/test_imghash.py).
PHASH_STRONG = 6          # nearly identical structure
PHASH_LOOSE = 12          # candidate for correlation check
GRAY_COS_STRONG = 0.86    # structure correlation needed with PHASH_STRONG
GRAY_COS_ALONE = 0.985    # correlation high enough even if hashes drift (crops)
COLOR_DELTA_OK = 0.24     # colour shift tolerance for strong matches
COLOR_DELTA_ALONE = 0.11


def compare_fingerprints(ref: ImageFingerprint, cand: ImageFingerprint) -> Comparison:
    main = _compare_core(ref, cand)
    if main.match or (not cand.crops and not ref.crops):
        return main
    best = main
    # Reference may be a crop of the candidate (crop candidate's center),
    # or carry padding/borders (crop the reference's center).
    for idx, crop in enumerate(cand.crops):
        res = _compare_core(ref, crop)
        if res.match and (not best.match or res.score > best.score):
            res.method = f"crop-cand:{CROP_SCALES[idx]:.2f}"
            best = res
    for idx, crop in enumerate(ref.crops):
        res = _compare_core(crop, cand)
        if res.match and (not best.match or res.score > best.score):
            res.method = f"crop-ref:{CROP_SCALES[idx]:.2f}"
            best = res
    return best


def _compare_core(ref: ImageFingerprint, cand: ImageFingerprint) -> Comparison:
    ph = _popcount64(ref.phash ^ cand.phash)
    dh = _popcount64(ref.dhash ^ cand.dhash)
    ah = _popcount64(ref.ahash ^ cand.ahash)
    color_delta = (
        abs(ref.color[0] - cand.color[0]) + abs(ref.color[1] - cand.color[1]) + abs(ref.color[2] - cand.color[2])
    ) / (3.0 * 255.0)

    # Fast reject: if both hashes are far apart, skip the (cheap but non-zero) dot product.
    if ph > 18 and dh > 22 and ah > 22:
        score = max(0.0, 1.0 - (min(ph, dh, ah) / 64.0)) * 0.5
        return Comparison(False, score, ph, dh, ah, 0.0, color_delta)

    gray_cos = sum(a * b for a, b in zip(ref.gray_vec, cand.gray_vec))
    aspect_ratio = max(ref.aspect, cand.aspect) / max(1e-6, min(ref.aspect, cand.aspect))

    match = False
    method = "perceptual"
    # 1. Strong structural match.
    if ph <= PHASH_STRONG and gray_cos >= GRAY_COS_STRONG and color_delta <= COLOR_DELTA_OK and aspect_ratio <= 1.35:
        match = True
        method = "phash+corr"
    # 2. Very high correlation (survives crops, overlays, hashes drifting).
    elif (
        gray_cos >= GRAY_COS_ALONE
        and color_delta <= COLOR_DELTA_ALONE
        and ph <= 16
        and dh <= 20
        and aspect_ratio <= 1.35
    ):
        match = True
        method = "corr"
    # 3. Hash-identical (exact or resized/recompressed original).
    elif ph <= 2 and gray_cos >= 0.80:
        match = True
        method = "phash-exact"
    elif dh <= 2 and ah <= 4 and gray_cos >= 0.85:
        match = True
        method = "dhash-exact"

    score = 0.45 * max(0.0, gray_cos) + 0.35 * (1.0 - min(1.0, ph / 64.0)) + 0.20 * (1.0 - min(1.0, color_delta * 2.5))
    if aspect_ratio > 1.6:
        score *= 0.8
    return Comparison(match, max(0.0, min(1.0, score)), ph, dh, ah, gray_cos, color_delta, method)


def best_match(
    ref: ImageFingerprint,
    candidates: Iterable[tuple[str, ImageFingerprint]],
    *,
    threshold: float = 0.0,
) -> tuple[str | None, Comparison | None]:
    """Return (key, comparison) of the best matching candidate (or None)."""
    best_key: str | None = None
    best_cmp: Comparison | None = None
    for key, fp in candidates:
        cmp = compare_fingerprints(ref, fp)
        if not cmp.match:
            continue
        if best_cmp is None or cmp.score > best_cmp.score:
            best_key, best_cmp = key, cmp
    if best_cmp is not None and best_cmp.score >= threshold:
        return best_key, best_cmp
    return None, None


@dataclass
class CompressedReference:
    data: bytes
    mime: str
    width: int
    height: int
    original_width: int = 0
    original_height: int = 0
    original_bytes: int = 0
    sha256: str = ""
    fingerprint: ImageFingerprint | None = None
    source_format: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "mime": self.mime,
            "width": self.width,
            "height": self.height,
            "original_width": self.original_width,
            "original_height": self.original_height,
            "original_bytes": self.original_bytes,
            "compressed_bytes": len(self.data),
            "sha256": self.sha256[:16],
            "source_format": self.source_format,
        }


def compress_reference(
    data: bytes,
    *,
    max_side: int = 512,
    quality: int = 78,
    max_input_bytes: int = 12_000_000,
) -> CompressedReference:
    """Decode, downscale and re-encode a reference image as compact JPEG.

    Raises ValueError with a friendly message when the bytes are not a usable image.
    """
    if not data:
        raise ValueError("empty reference image")
    if len(data) > max_input_bytes:
        raise ValueError(f"reference image too large ({len(data)} bytes > {max_input_bytes})")
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "?").upper()
            img.load()
            img = ImageOps.exif_transpose(img)
            orig_w, orig_h = img.size
            if orig_w < 8 or orig_h < 8:
                raise ValueError("reference image is too small")
            rgb = _to_rgb(img, flatten=(255, 255, 255))
            w, h = rgb.size
            scale = min(1.0, float(max_side) / float(max(w, h)))
            if scale < 1.0:
                rgb = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=quality, optimize=True, progressive=False)
            jpg = out.getvalue()
            # Re-open the compressed JPEG so the fingerprint matches what is stored/searched.
            with Image.open(io.BytesIO(jpg)) as re:
                fp = fingerprint_pil(re)
            return CompressedReference(
                data=jpg,
                mime="image/jpeg",
                width=rgb.size[0],
                height=rgb.size[1],
                original_width=orig_w,
                original_height=orig_h,
                original_bytes=len(data),
                sha256=hashlib.sha256(jpg).hexdigest(),
                fingerprint=fp,
                source_format=fmt,
            )
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"not a readable image: {exc}") from exc


def compress_reference_file(path: Any, **kwargs: Any) -> CompressedReference:
    with open(path, "rb") as fh:
        return compress_reference(fh.read(), **kwargs)
