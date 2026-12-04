"""Read Indian number plates out of photos and compare them with what the owner typed.

This is a consistency check, not proof: it cannot tell a real RC from an edited one.
It needs the tesseract binary; without it every read comes back 'unreadable' and the admin checks by eye.
"""
from __future__ import annotations

import os
import re
import threading
from typing import Dict, List, Optional

from .logging_config import get_logger

logger = get_logger(__name__)

try:
    import pytesseract
except ImportError:  # local dev without the package
    pytesseract = None

STATE_CODES = set(
    "AN AP AR AS BR CH CG DD DL DN GA GJ HP HR JH JK KA KL LA LD MH ML MN MP MZ NL OD OR PB PY RJ SK TN TR TS UK UP WB".split()
)
TO_LETTER = {"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G", "4": "A", "7": "T"}
TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "S": "5", "B": "8", "Z": "2", "G": "6", "A": "4", "T": "7"}
OCR_MAX_SIDE = 1800
_ocr_gate = threading.Semaphore(1)  # tesseract is memory hungry: one image at a time
WHITELIST = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
BH_RE = re.compile(r"\d{2}BH\d{4}[A-Z]{1,2}")


def normalize(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _fit(window: str, shape: str) -> Optional[tuple]:
    """Force the characters into letter/digit slots, counting how many had to change."""
    fixed, cost = [], 0
    for ch, slot in zip(window, shape):
        if slot == "L":
            if ch.isalpha():
                fixed.append(ch)
            elif ch in TO_LETTER:
                fixed.append(TO_LETTER[ch]); cost += 1
            else:
                return None
        else:
            if ch.isdigit():
                fixed.append(ch)
            elif ch in TO_DIGIT:
                fixed.append(TO_DIGIT[ch]); cost += 1
            else:
                return None
    return "".join(fixed), cost


def plates_in_text(raw: str) -> List[str]:
    """Every plausible plate in a blob of OCR text. In each line the best reading of a stretch wins
    (fewest character fixes, then longest), so one plate does not also produce shifted look-alikes."""
    found: Dict[str, int] = {}
    lines = [normalize(line) for line in (raw or "").splitlines()]
    whole = normalize(raw)
    if whole not in lines:
        lines.append(whole)
    for line in lines:
        if len(line) < 8:
            continue
        spans = []  # (cost, -length, start, plate)
        for m in BH_RE.finditer(line):
            spans.append((0, -len(m.group(0)), m.start(), m.group(0)))
        for start in range(len(line) - 7):
            for size in range(8, 12):
                window = line[start:start + size]
                if len(window) < size:
                    break
                for digits in (1, 2):
                    letters = size - 2 - digits - 4
                    if letters < 1 or letters > 3:
                        continue
                    fit = _fit(window, "L" * 2 + "D" * digits + "L" * letters + "D" * 4)
                    if fit and fit[1] <= 2 and fit[0][:2] in STATE_CODES:
                        spans.append((fit[1], -size, start, fit[0]))
        taken: List[tuple] = []
        for cost, neg, start, plate in sorted(spans):
            end = start - neg
            if any(start < e and s_ < end for s_, e in taken):
                continue
            taken.append((start, end))
            found[plate] = min(found.get(plate, 99), cost)
    return [p for p, _ in sorted(found.items(), key=lambda kv: (kv[1], kv[0]))]


def _distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def compare(typed: str, candidates: List[str]) -> Dict:
    """match = same plate; close = one character off (likely a misread); mismatch; unreadable = nothing found."""
    want = normalize(typed)
    if not candidates:
        return {"status": "unreadable", "read": []}
    if want in candidates:
        return {"status": "match", "read": candidates[:3]}
    if min(_distance(want, c) for c in candidates) <= 1:
        return {"status": "close", "read": candidates[:3]}
    return {"status": "mismatch", "read": candidates[:3]}


def _plate_crops(img, limit: int = 6) -> list:
    """Rectangles shaped like a plate, found from edges. Plates are small in a whole-vehicle photo."""
    import cv2
    import numpy as np
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.bilateralFilter(gray, 9, 75, 75), 50, 200)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    h, w = gray.shape
    boxes = []
    for c in contours:
        x, y, bw, bh = cv2.boundingRect(c)
        if bh == 0:
            continue
        aspect = bw / bh
        if 1.8 <= aspect <= 6.5 and bw >= 60 and bw * bh >= 0.002 * w * h and bw * bh <= 0.4 * w * h:
            boxes.append((bw * bh, x, y, bw, bh))
    boxes.sort(reverse=True)
    pad = 6
    return [img[max(y - pad, 0):y + bh + pad, max(x - pad, 0):x + bw + pad] for _, x, y, bw, bh in boxes[:limit]]


def _variants(gray) -> list:
    import cv2
    h, w = gray.shape
    if w < 900:
        scale = 900 / w
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    _, otsu = cv2.threshold(clahe, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return [clahe, otsu, cv2.bitwise_not(otsu)]


def _ocr(image, psm: int, whitelist: bool) -> str:
    config = f"--psm {psm}" + (f" -c tessedit_char_whitelist={WHITELIST}" if whitelist else "")
    try:
        return pytesseract.image_to_string(image, config=config, timeout=10)
    except Exception as e:  # tesseract missing, timeout, bad image
        logger.warning(f"OCR call failed: {e}")
        return ""


def ocr_available() -> bool:
    if pytesseract is None or os.getenv("PLATE_OCR_ENABLED", "true").lower() == "false":
        return False  # switch it off with PLATE_OCR_ENABLED=false if the server runs short of memory
    try:
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def read_plates(image_bytes: bytes, document: bool = False) -> List[str]:
    """Candidate plates in an image. document=True is for the RC, where the number is printed text on a page."""
    if not ocr_available():
        return []
    with _ocr_gate:
        return _read_plates(image_bytes, document)


def _read_plates(image_bytes: bytes, document: bool) -> List[str]:
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return []
    if max(img.shape[:2]) > OCR_MAX_SIDE:
        scale = OCR_MAX_SIDE / max(img.shape[:2])
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    texts: List[str] = []
    if document:
        for variant in _variants(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))[:2]:
            texts.append(_ocr(variant, 6, False))
            texts.append(_ocr(variant, 11, False))
    else:
        for crop in _plate_crops(img):
            for variant in _variants(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)):
                texts.append(_ocr(variant, 7, True))
        if not any(plates_in_text(t) for t in texts):
            texts.append(_ocr(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), 11, True))
    merged: Dict[str, int] = {}
    for t in texts:
        for rank, p in enumerate(plates_in_text(t)):
            merged[p] = merged.get(p, 0) + 1
    return [p for p, _ in sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))]
