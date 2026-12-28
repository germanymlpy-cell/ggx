"""Question cleanup, canonicalisation, fuzzy matching and type labels."""

from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata
from typing import Iterable

# Homoglyphs hCaptcha sprinkles into requester_question to break naive filters.
HOMOGLYPHS: dict[str, str] = {
    # Cyrillic lowercase look-alikes
    "\u0430": "a", "\u0441": "c", "\u0435": "e", "\u043e": "o", "\u0440": "p",
    "\u0445": "x", "\u0443": "y", "\u0501": "d", "\u0456": "i", "\u0455": "s",
    "\u0458": "j", "\u04bb": "h", "\u0442": "t", "\u04af": "y", "\u04b3": "x",
    "\u051b": "q", "\u051d": "w", "\u0475": "v", "\u04cf": "l", "\u0261": "g",
    # Cyrillic uppercase look-alikes
    "\u0410": "A", "\u0412": "B", "\u0415": "E", "\u041a": "K", "\u041c": "M",
    "\u041d": "H", "\u041e": "O", "\u0420": "P", "\u0421": "C", "\u0422": "T",
    "\u0423": "Y", "\u0425": "X", "\u0406": "I", "\u0408": "J", "\u0405": "S",
    # Greek look-alikes
    "\u03bf": "o", "\u03b1": "a", "\u03b5": "e", "\u03b9": "i", "\u03ba": "k",
    "\u03bd": "v", "\u03c1": "p", "\u03c4": "t", "\u03c5": "u", "\u03c7": "x",
    "\u03b7": "n", "\u03b2": "b", "\u0391": "A", "\u0392": "B", "\u0395": "E",
    "\u0396": "Z", "\u0397": "H", "\u0399": "I", "\u039a": "K", "\u039c": "M",
    "\u039d": "N", "\u039f": "O", "\u03a1": "P", "\u03a4": "T", "\u03a5": "Y",
    "\u03a7": "X",
    # Misc
    "\u0269": "i", "\u0457": "i", "\u00a0": " ",
}

NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12",
}
STOP_WORDS = {"please", "the", "a", "an", "on"}

# Allowed challenge families. image_label_binary and anything unknown is ignored.
ALLOWED_REQUEST_TYPES = ("image_drag_drop", "image_label_area_select")
SKIPPED_REQUEST_TYPES = ("image_label_binary",)

KIND_DRAG = "drag_drop"
KIND_VIDEO = "video"
KIND_AREA = "area_select"

KIND_LABELS = {
    KIND_DRAG: "Drag & Drop",
    KIND_VIDEO: "Video",
    KIND_AREA: "Area Select",
}


def clean_question(raw: str | None) -> str:
    """Fix confusable unicode and normalise whitespace for display."""
    if not raw:
        return ""
    text = unicodedata.normalize("NFKC", str(raw))
    text = "".join(HOMOGLYPHS.get(ch, ch) for ch in text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


normalize_question = clean_question


def canonicalize_question(raw: str | None) -> str:
    """Aggressive canonical form used only for matching/fingerprinting.

    Examples:
      "Please click on the TWO tiles that break the pattern!"
        -> "click 2 tiles that break pattern"
    """
    text = clean_question(raw).lower()
    text = text.replace("&", " and ")
    # keep only ascii letters/digits, split the rest
    text = re.sub(r"[^a-z0-9]+", " ", text)
    tokens: list[str] = []
    for token in text.split():
        token = NUMBER_WORDS.get(token, token)
        if token in STOP_WORDS:
            continue
        tokens.append(token)
    # small synonym normalisation that is safe for this domain
    joined = " ".join(tokens)
    joined = re.sub(r"\b(click|select)\s+every\b", r"\1 all", joined)
    joined = re.sub(r"\bchoose\b", "select", joined)
    joined = re.sub(r"\b(pick)\b", "select", joined)
    joined = re.sub(r"\bidentical\b", "matching", joined)
    joined = re.sub(r"\bsame\b", "matching", joined)
    return joined


def token_set(key: str) -> set[str]:
    return set(key.split())


def question_similarity(a_key: str, b_key: str) -> float:
    """Blend sequence similarity with token Jaccard; 0..1."""
    if not a_key or not b_key:
        return 0.0
    if a_key == b_key:
        return 1.0
    seq = difflib.SequenceMatcher(None, a_key, b_key).ratio()
    ta, tb = token_set(a_key), token_set(b_key)
    if not ta or not tb:
        return seq
    jac = len(ta & tb) / len(ta | tb)
    # Containment handles short prompt + longer wording with the same core.
    contain = len(ta & tb) / min(len(ta), len(tb))
    if contain >= 0.9 and min(len(ta), len(tb)) >= 3:
        return max(seq, jac, 0.9)
    return max(seq, jac)


def best_match(
    key: str,
    candidates: Iterable[tuple[str, int]],
    threshold: float = 0.86,
) -> tuple[int | None, float]:
    """Return best matching (value, score) for canonical keys."""
    best_val: int | None = None
    best_score = 0.0
    for cand_key, val in candidates:
        score = question_similarity(key, cand_key)
        if score > best_score:
            best_score = score
            best_val = val
    if best_score >= threshold:
        return best_val, best_score
    return None, best_score


def kind_from(request_type: str | None, is_video: bool) -> str:
    if is_video:
        return KIND_VIDEO
    if request_type == "image_drag_drop":
        return KIND_DRAG
    if request_type == "image_label_area_select":
        return KIND_AREA
    return str(request_type or "unknown")


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind.replace("_", " ").title())


def type_short(request_type: str | None, is_video: bool) -> str:
    if is_video:
        return "video / image_label_area_select"
    if request_type == "image_drag_drop":
        return "drag and drop / image_drag_drop"
    if request_type == "image_label_area_select":
        return "image area select / image_label_area_select"
    return str(request_type or "unknown")


def type_display(request_type: str | None, is_video: bool) -> str:
    if request_type == "image_drag_drop":
        return "Drag & Drop"
    if request_type == "image_label_area_select":
        return "Video · Area Select" if is_video else "Area Select"
    if request_type == "image_label_binary":
        return "Grid Select"
    return str(request_type or "unknown")


def challenge_fingerprint(canonical_key: str, is_video: bool) -> str:
    raw = f"{int(bool(is_video))}|{canonical_key}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:20]


def is_allowed_type(request_type: str | None) -> bool:
    return str(request_type or "") in ALLOWED_REQUEST_TYPES
