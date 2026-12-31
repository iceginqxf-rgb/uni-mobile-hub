"""Native macOS Apple Vision OCR service with region cropping & text-to-coordinate matching."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.app_errors import AppError, ErrorCode
from utils.logging_setup import get_logger

_log = get_logger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SWIFT_SRC = _REPO_ROOT / "tools" / "mac_vision_ocr.swift"
_BIN_PATH = _REPO_ROOT / "bin" / "mac_vision_ocr"
_BUILD_LOCK = threading.Lock()
_DEFAULT_LANGS = ["zh-Hans", "en-US"]


def _ensure_binary() -> Path:
    if sys.platform != "darwin":
        raise AppError(ErrorCode.INTERNAL_ERROR, "Apple Vision OCR is only supported on macOS hosts")
    needs_build = (
        not _BIN_PATH.exists()
        or (_SWIFT_SRC.exists() and _SWIFT_SRC.stat().st_mtime > _BIN_PATH.stat().st_mtime)
    )
    if not needs_build:
        return _BIN_PATH

    with _BUILD_LOCK:
        needs_build = (
            not _BIN_PATH.exists()
            or (_SWIFT_SRC.exists() and _SWIFT_SRC.stat().st_mtime > _BIN_PATH.stat().st_mtime)
        )
        if not needs_build:
            return _BIN_PATH
        if not _SWIFT_SRC.exists():
            raise AppError(ErrorCode.INTERNAL_ERROR, f"OCR source missing: {_SWIFT_SRC}")
        _BIN_PATH.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "swiftc",
            "-O",
            "-framework", "Vision",
            "-framework", "ImageIO",
            "-framework", "CoreGraphics",
            str(_SWIFT_SRC),
            "-o", str(_BIN_PATH),
        ]
        _log.info("compiling macOS Vision OCR helper: %s", _BIN_PATH)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise AppError(ErrorCode.INTERNAL_ERROR, f"Failed to compile Vision OCR helper: {exc}") from exc
        if proc.returncode != 0 or not _BIN_PATH.exists():
            err = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise AppError(ErrorCode.INTERNAL_ERROR, f"Vision OCR compilation failed: {err}")
        return _BIN_PATH


def _crop_image_for_region(
    image_bytes: bytes,
    region: Tuple[float, float, float, float],
) -> Tuple[bytes, Tuple[float, float, float, float]]:
    from PIL import Image  # type: ignore

    rx, ry, rw, rh = region
    img = Image.open(io.BytesIO(image_bytes))
    orig_w, orig_h = img.size
    x0 = max(0, min(orig_w - 1, int(round(rx * orig_w))))
    y0 = max(0, min(orig_h - 1, int(round(ry * orig_h))))
    x1 = max(x0 + 1, min(orig_w, int(round((rx + rw) * orig_w))))
    y1 = max(y0 + 1, min(orig_h, int(round((ry + rh) * orig_h))))
    cropped = img.crop((x0, y0, x1, y1))
    if cropped.mode != "RGB":
        cropped = cropped.convert("RGB")
    buf = io.BytesIO()
    cropped.save(buf, format="JPEG", quality=92)
    actual_rect = (
        x0 / float(orig_w),
        y0 / float(orig_h),
        (x1 - x0) / float(orig_w),
        (y1 - y0) / float(orig_h),
    )
    return buf.getvalue(), actual_rect


def _round4(val: float) -> float:
    return round(max(0.0, min(1.0, float(val))), 4)


def run_ocr(
    image_bytes: bytes,
    *,
    level: str = "accurate",
    region: Optional[Tuple[float, float, float, float]] = None,
    languages: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run native Apple Vision OCR on image bytes and return normalized 0..1 boxes."""
    t0 = time.monotonic()
    norm_level = "fast" if str(level or "").strip().lower() == "fast" else "accurate"
    langs = [l.strip() for l in (languages or _DEFAULT_LANGS) if l and l.strip()] or _DEFAULT_LANGS
    bin_path = _ensure_binary()

    input_bytes = image_bytes
    offset_rect = (0.0, 0.0, 1.0, 1.0)
    if region is not None:
        input_bytes, offset_rect = _crop_image_for_region(image_bytes, region)

    cmd = [str(bin_path), "--langs", ",".join(langs)]
    if norm_level == "fast":
        cmd.append("--fast")

    try:
        proc = subprocess.run(
            cmd,
            input=input_bytes,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, f"Vision OCR execution failed: {exc}") from exc

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise AppError(ErrorCode.INTERNAL_ERROR, f"Vision OCR failed: {err}")

    try:
        raw_items = json.loads(proc.stdout.decode("utf-8", errors="replace") or "[]")
    except ValueError as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, f"Vision OCR returned invalid JSON: {exc}") from exc

    rx, ry, rw, rh = offset_rect
    items: List[Dict[str, Any]] = []
    for entry in raw_items if isinstance(raw_items, list) else []:
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        x = _round4(rx + float(entry.get("x") or 0.0) * rw)
        y = _round4(ry + float(entry.get("y") or 0.0) * rh)
        w = _round4(float(entry.get("w") or 0.0) * rw)
        h = _round4(float(entry.get("h") or 0.0) * rh)
        cx = _round4(x + w / 2.0)
        cy = _round4(y + h / 2.0)
        items.append({
            "text": text,
            "confidence": round(float(entry.get("confidence") or 0.0), 4),
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "cx": cx,
            "cy": cy,
        })

    elapsed_ms = int(round((time.monotonic() - t0) * 1000))
    return {
        "items": items,
        "full_text": "\n".join(i["text"] for i in items),
        "count": len(items),
        "engine": "apple_vision",
        "level": norm_level,
        "elapsed_ms": elapsed_ms,
    }


def _match_rank(item: Dict[str, Any], query: str, *, exact: bool, regex: bool) -> Optional[Tuple[int, int, float]]:
    text = str(item.get("text") or "")
    text_l = text.lower()
    q_l = query.lower()
    conf = float(item.get("confidence") or 0.0)
    if regex:
        try:
            m = re.search(query, text, flags=re.IGNORECASE)
        except re.error as exc:
            raise AppError(ErrorCode.BAD_REQUEST, f"Invalid regex pattern: {exc}") from exc
        if not m:
            return None
        tier = 0 if m.group(0).lower() == text_l else (1 if m.start() == 0 else 2)
        return (tier, len(text), -conf)
    if exact:
        if text_l != q_l:
            return None
        return (0, len(text), -conf)
    if text_l == q_l:
        return (0, len(text), -conf)
    if text_l.startswith(q_l):
        return (1, len(text), -conf)
    if q_l in text_l:
        return (2, len(text), -conf)
    return None


def find_text(
    image_bytes: bytes,
    query: str,
    *,
    exact: bool = False,
    regex: bool = False,
    region: Optional[Tuple[float, float, float, float]] = None,
    level: str = "accurate",
    languages: Optional[List[str]] = None,
    include_items: bool = False,
) -> Dict[str, Any]:
    """Locate text elements matching ``query`` and return ranked normalized 0..1 coords."""
    q = str(query or "").strip()
    if not q:
        raise AppError(ErrorCode.BAD_REQUEST, "Missing required query text")
    ocr = run_ocr(image_bytes, level=level, region=region, languages=languages)
    ranked: List[Tuple[Tuple[int, int, float], Dict[str, Any]]] = []
    for item in ocr["items"]:
        score = _match_rank(item, q, exact=exact, regex=regex)
        if score is not None:
            ranked.append((score, item))
    ranked.sort(key=lambda pair: pair[0])
    matches = [item for _, item in ranked]
    out = {
        "found": bool(matches),
        "query": q,
        "count": len(matches),
        "best": matches[0] if matches else None,
        "matches": matches,
        "engine": ocr["engine"],
        "level": ocr["level"],
        "elapsed_ms": ocr["elapsed_ms"],
    }
    if include_items:
        out["items"] = ocr["items"]
    return out
