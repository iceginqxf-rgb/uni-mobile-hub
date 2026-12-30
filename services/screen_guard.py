"""Pre-tap screen guard: lock-screen detection, system popup hard-stop & safe update deferral.

Inspects the current screen frame via native macOS Apple Vision OCR (with
injectable ``ocr_fn`` for unit tests/replay and graceful cross-platform
degradation when OCR is unavailable) before any touch/gesture is dispatched:

1. Lock screen detected -> hard-stop on step 1 with ``status="locked"`` and
   zero touch commands sent.
2. System-level popup detected (software update, Update Tonight, passcode /
   Apple ID verification, Trust This Computer, etc.) -> hard-stop with
   ``status="system_popup"``, inline base64 JPEG, persisted JPEG + JSON report,
   and structured log entry.
3. Pure software-update prompt -> ONLY when ``allow_dismiss_update_popup`` is
   explicitly enabled, no credential/passcode/Apple ID/lock signals exist, and
   a UNIQUE high-confidence (>= 0.85) whitelisted defer button (e.g. ``稍后``,
   ``关闭``, ``Later``) with zero forbidden words is identified -> tap its
   normalized center, recapture & re-verify, and report the exact button. Any
   ambiguity or post-tap persistence hard-stops immediately.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from services import ocr_service
from services.touch_recovery import TouchStatus, touch_recovery_service
from utils.image_utils import to_data_url
from utils.logging_setup import get_logger

_log = get_logger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GUARD_DIR = _REPO_ROOT / "logs" / "guard"
DEFAULT_OCR_LANGUAGES: Tuple[str, ...] = ("zh-Hans", "zh-Hant", "en-US")
DEFAULT_OCR_LEVEL = "fast"
DEFAULT_SAFE_DEFER_MIN_CONFIDENCE = 0.85
DEFAULT_POST_DISMISS_WAIT_S = 0.35

LOCK_SCREEN_MESSAGE = "检测到设备处于锁屏状态，已停止点击，请人工解锁后再操作"

# ── Lock screen rules ────────────────────────────────────────────────────────
# Explicit strong phrases (simplified/traditional Chinese + English).
LOCK_STRONG_PHRASES: Tuple[str, ...] = (
    "向上轻扫以解锁",
    "向上轻扫以打开",
    "向上滑动以解锁",
    "滑动来解锁",
    "滑动以解锁",
    "轻点以解锁",
    "按下主屏幕按钮以打开",
    "按下主屏幕按钮以解锁",
    "输入锁屏密码",
    "输入 iphone 密码",
    "输入iphone密码",
    "输入 ipad 密码",
    "输入ipad密码",
    "iphone 已停用",
    "iphone 不可用",
    "安全锁定",
    # Traditional Chinese
    "向上滑動以解鎖",
    "向上輕掃以解鎖",
    "滑動來解鎖",
    "輕點以解鎖",
    "輸入鎖屏密碼",
    "輸入 iphone 密碼",
    "輸入iphone密碼",
    "輸入 ipad 密碼",
    "輸入ipad密碼",
    # English
    "swipe up to open",
    "swipe up to unlock",
    "slide to unlock",
    "press home to open",
    "press home to unlock",
    "tap to unlock",
    "enter passcode",
    "enter iphone passcode",
    "enter ipad passcode",
    "iphone unavailable",
    "security lockout",
)

# Auxiliary biometric lock cues: alone they appear in unlocked iOS Settings
# ("面容 ID 与密码") and normal apps, so they only indicate lock screen when
# paired with another lock-screen layout/unlock cue (large top clock, keypad, etc.).
LOCK_AUX_PHRASES: Tuple[str, ...] = (
    "面容 id",
    "面容id",
    "触控 id",
    "触控id",
    "face id",
    "touch id",
)

# Standalone lock/passcode action labels (matched as exact/short labels so
# normal body paragraphs containing e.g. "emergency" are not false-flagged).
LOCK_EXACT_STRONG_LABELS: frozenset[str] = frozenset({
    "紧急呼叫",
    "緊急通話",
    "emergency",
    "emergency call",
})

LOCK_KEYPAD_COMPANION_LABELS: frozenset[str] = frozenset({
    "紧急呼叫",
    "緊急通話",
    "emergency",
    "emergency call",
    "取消",
    "cancel",
    "删除",
    "刪除",
    "delete",
    "输入密码",
    "輸入密碼",
    "输入锁屏密码",
    "輸入鎖屏密碼",
    "密码",
    "密碼",
    "passcode",
    "enter passcode",
})

_TIME_RE = re.compile(r"^\s*(?:[01]?\d|2[0-3]):[0-5]\d\s*$")
_DATE_ZH_RE = re.compile(
    r"(?:\d{1,2}\s*月\s*\d{1,2}\s*日|星期[一二三四五六日天]|周[一二三四五六日天]|週[一二三四五六日天])"
)
_DATE_EN_RE = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"mon|tue|wed|thu|fri|sat|sun)\b.*"
    r"(?:\b(?:january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b|\b\d{1,2}\b)"
    r"|\b(?:january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+\d{1,2}\b",
    re.IGNORECASE,
)
_KEYPAD_DIGIT_RE = re.compile(r"^\s*([0-9])(?:\s+[a-z]{3,4})?\s*$", re.IGNORECASE)

# ── System popup rules ───────────────────────────────────────────────────────
# High-risk / credential / verification / overnight-update prompts:
# ALWAYS hard-stop; NEVER auto-click any button even when
# allow_dismiss_update_popup=True.
AUTH_HIGH_RISK_KEYWORDS: Tuple[str, ...] = (
    "输入密码以在今晚更新",
    "今晚更新",
    "输入 iphone 密码",
    "输入iphone密码",
    "输入 ipad 密码",
    "输入ipad密码",
    "输入锁屏密码",
    "输入 apple id 密码",
    "输入apple id密码",
    "apple id 验证",
    "apple id验证",
    "验证 apple id",
    "验证apple id",
    "双重认证",
    "信任此电脑",
    # Traditional Chinese
    "輸入密碼以在今晚更新",
    "輸入 iphone 密碼",
    "輸入iphone密碼",
    "輸入 ipad 密碼",
    "輸入ipad密碼",
    "輸入鎖屏密碼",
    "輸入 apple id 密碼",
    "輸入apple id密碼",
    "apple id 驗證",
    "apple id驗證",
    "驗證 apple id",
    "驗證apple id",
    "雙重認證",
    "信任此電腦",
    # English
    "update tonight",
    "install tonight",
    "apple id password",
    "verification required",
    "enter passcode",
    "trust this computer",
    "sign in to icloud",
    "two-factor authentication",
)

# Bare password phrases that also appear in ordinary app login/payment forms.
# Only trigger system_popup ("auth") when corroborated by system context
# (system/update/Apple keywords, dimmed centered modal card, or iOS alert buttons).
GENERIC_PASSWORD_KEYWORDS: Tuple[str, ...] = (
    "输入密码",
    "輸入密碼",
    "enter password",
)

SYSTEM_POPUP_CONTEXT_CJK: Tuple[str, ...] = (
    "软件更新",
    "系统更新",
    "軟體更新",
    "系統更新",
    "现在更新",
    "立即安装",
    "下载并安装",
    "現在更新",
    "立即安裝",
    "下載並安裝",
    "今晚更新",
    "锁屏",
    "鎖屏",
    "苹果",
    "蘋果",
)

SYSTEM_POPUP_CONTEXT_ASCII_RE = re.compile(
    r"\b(?:apple|icloud|iphone|ipad|ios|beta|software\s+update|system\s+update|"
    r"update\s+now|install\s+now|update\s+tonight|install\s+tonight|app\s+store|itunes|passcode)\b",
    re.IGNORECASE,
)

SYSTEM_ALERT_BUTTON_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("取消", "好"),
    ("取消", "继续"),
    ("取消", "繼續"),
    ("取消", "更新"),
    ("稍后", "好"),
    ("稍后", "继续"),
    ("稍後", "好"),
    ("稍後", "繼續"),
    ("稍后提醒", "好"),
    ("以后", "好"),
    ("不信任", "信任"),
    ("cancel", "ok"),
    ("cancel", "continue"),
    ("cancel", "update"),
    ("later", "continue"),
    ("not now", "ok"),
    ("not now", "continue"),
    ("don't trust", "trust"),
)

# Extra credential/security guard tokens checked before allowing any safe defer.
CREDENTIAL_GUARD_TOKENS: Tuple[str, ...] = (
    "apple id",
    "icloud",
    "密码",
    "密碼",
    "passcode",
    "password",
    "验证",
    "驗證",
    "verification",
    "双重认证",
    "雙重認證",
    "信任此电脑",
    "信任此電腦",
    "trust this computer",
    "今晚更新",
    "update tonight",
    "install tonight",
)

# Pure software/system update prompt keywords.
UPDATE_POPUP_KEYWORDS: Tuple[str, ...] = (
    "软件更新",
    "系统更新",
    "ios beta",
    "beta 更新",
    "beta更新",
    "有可用的软件更新",
    "现在更新",
    "立即安装",
    "下载并安装",
    # Traditional Chinese
    "軟體更新",
    "系統更新",
    "有可用的軟體更新",
    "現在更新",
    "立即安裝",
    "下載並安裝",
    # English
    "software update",
    "update available",
    "update now",
    "install now",
    "download and install",
)

# Safe defer button exact whitelist (normalized lowercase, collapsed whitespace).
SAFE_DEFER_BUTTON_WHITELIST: frozenset[str] = frozenset({
    "稍后",
    "稍后提醒",
    "稍后再说",
    "以后",
    "关闭",
    "稍後",
    "稍後提醒",
    "稍後再說",
    "關閉",
    "later",
    "remind me later",
    "not now",
    "close",
})

# Forbidden action tokens: any button matching or containing these must NEVER
# be selected as a safe defer button.
FORBIDDEN_BUTTON_WORDS: Tuple[str, ...] = (
    "现在更新",
    "今晚更新",
    "立即安装",
    "下载并安装",
    "安装",
    "更新",
    "继续",
    "好",
    "确定",
    "允许",
    "信任",
    # Traditional Chinese
    "現在更新",
    "立即安裝",
    "下載並安裝",
    "安裝",
    "繼續",
    "確定",
    "允許",
    # English
    "update now",
    "install now",
    "update tonight",
    "install tonight",
    "download and install",
    "install",
    "update",
    "continue",
    "ok",
    "allow",
    "trust",
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _env_float(name: str, default: float, *, lo: float = 0.0, hi: float = 1.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(lo, min(hi, val))


def _norm_text(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).lower()


def _normalize_ocr_items(raw_items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for entry in raw_items or []:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        x = float(entry.get("x") or 0.0)
        y = float(entry.get("y") or 0.0)
        w = float(entry.get("w") or 0.0)
        h = float(entry.get("h") or 0.0)
        cx = float(entry["cx"]) if entry.get("cx") is not None else (x + w / 2.0)
        cy = float(entry["cy"]) if entry.get("cy") is not None else (y + h / 2.0)
        conf = float(entry.get("confidence") if entry.get("confidence") is not None else 1.0)
        items.append({
            "text": text,
            "confidence": round(max(0.0, min(1.0, conf)), 4),
            "x": round(max(0.0, min(1.0, x)), 4),
            "y": round(max(0.0, min(1.0, y)), 4),
            "w": round(max(0.0, min(1.0, w)), 4),
            "h": round(max(0.0, min(1.0, h)), 4),
            "cx": round(max(0.0, min(1.0, cx)), 4),
            "cy": round(max(0.0, min(1.0, cy)), 4),
        })
    return items


def _dedupe_preserve(values: Sequence[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


# ── Visual style auxiliary analysis (PIL) ────────────────────────────────────
def analyze_popup_visual_style(image_bytes: Optional[bytes]) -> Dict[str, Any]:
    """Lightweight PIL heuristic detecting a centered modal card over a dimmed backdrop.

    Used strictly as supporting evidence (``popup["visual_style"]``) written into
    the guard report so normal app screens are never false-blocked on pixel
    heuristics alone.
    """
    if not image_bytes:
        return {
            "analyzed": False,
            "centered_card": False,
            "dim_background": False,
            "center_luma": None,
            "outer_luma": None,
            "luma_contrast": None,
        }
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            if w < 16 or h < 16:
                return {
                    "analyzed": False,
                    "centered_card": False,
                    "dim_background": False,
                    "center_luma": None,
                    "outer_luma": None,
                    "luma_contrast": None,
                }
            gray = img.convert("L").resize((96, 160))
            px = gray.tobytes()
            gw, gh = gray.size

            center_vals: List[int] = []
            outer_vals: List[int] = []
            for row in range(gh):
                ny = row / float(gh)
                row_off = row * gw
                in_cy = 0.30 <= ny <= 0.70
                in_outer_y = (0.05 <= ny <= 0.22) or (0.78 <= ny <= 0.95)
                for col in range(gw):
                    nx = col / float(gw)
                    val = px[row_off + col]
                    if in_cy and 0.16 <= nx <= 0.84:
                        center_vals.append(val)
                    elif in_outer_y or nx <= 0.08 or nx >= 0.92:
                        outer_vals.append(val)

            if not center_vals or not outer_vals:
                return {
                    "analyzed": False,
                    "centered_card": False,
                    "dim_background": False,
                    "center_luma": None,
                    "outer_luma": None,
                    "luma_contrast": None,
                }

            center_mean = sum(center_vals) / float(len(center_vals))
            outer_mean = sum(outer_vals) / float(len(outer_vals))
            luma_diff = center_mean - outer_mean
            contrast = abs(luma_diff)

            # iOS modal alert over dimmed scrim: outer area is noticeably dimmer
            # than the central card (works for both light-mode and dark-mode cards).
            dim_background = (outer_mean < 130.0 and luma_diff >= 22.0) or (
                outer_mean < 70.0 and luma_diff >= 12.0
            )
            centered_card = bool(dim_background or (contrast >= 32.0 and outer_mean < 160.0))
            return {
                "analyzed": True,
                "centered_card": centered_card,
                "dim_background": bool(dim_background),
                "center_luma": round(center_mean, 1),
                "outer_luma": round(outer_mean, 1),
                "luma_contrast": round(contrast, 1),
            }
    except Exception:  # noqa: BLE001
        return {
            "analyzed": False,
            "centered_card": False,
            "dim_background": False,
            "center_luma": None,
            "outer_luma": None,
            "luma_contrast": None,
        }


# ── Pure classification rules ────────────────────────────────────────────────
def _detect_large_top_clock(items: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for item in items:
        text = str(item.get("text") or "").strip()
        if not _TIME_RE.match(text):
            continue
        cx = float(item.get("cx", 0.0))
        cy = float(item.get("cy", 0.0))
        h = float(item.get("h", 0.0))
        # Large centered lock-screen clock; excludes top-left status bar time
        # (cx < 0.25, cy < 0.05, h ~ 0.015-0.025) and mid-screen app timestamps.
        if 0.25 <= cx <= 0.75 and 0.06 <= cy <= 0.42 and h >= 0.04:
            return item
    return None


def _detect_lock_date_line(items: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for item in items:
        text = str(item.get("text") or "").strip()
        cx = float(item.get("cx", 0.0))
        cy = float(item.get("cy", 0.0))
        if not (0.15 <= cx <= 0.85 and 0.04 <= cy <= 0.42):
            continue
        if _DATE_ZH_RE.search(text) or _DATE_EN_RE.search(text):
            return item
    return None


def _detect_passcode_keypad(items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    digits_found: Dict[str, Dict[str, Any]] = {}
    row_buckets: set[int] = set()
    for item in items:
        text = str(item.get("text") or "").strip()
        m = _KEYPAD_DIGIT_RE.match(text)
        if not m:
            continue
        cy = float(item.get("cy", 0.0))
        if cy < 0.28:
            continue
        digit = m.group(1)
        if digit not in digits_found:
            digits_found[digit] = item
            row_buckets.add(int(round(cy * 10)))
    is_grid = len(digits_found) >= 6 and len(row_buckets) >= 3
    return {
        "present": is_grid,
        "digits": sorted(digits_found.keys()),
        "rows": len(row_buckets),
    }


def classify_lock_screen(
    ocr_items: Sequence[Dict[str, Any]],
    *,
    frame_meta: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Return lock-screen classification dict or ``None`` if not locked.

    Anti-false-positive policy:
    - A time string alone (e.g. ``15:30`` inside a normal app) NEVER triggers.
    - Triggers only if:
      (a) strong lock-screen phrase / exact emergency label matches; OR
      (b) large centered top clock + (date line OR passcode numeric keypad); OR
      (c) passcode numeric keypad + companion label (紧急呼叫/取消/输入密码/etc.).
    """
    _ = frame_meta
    items = _normalize_ocr_items(ocr_items)
    if not items:
        return None

    signals: List[str] = []
    matched_keywords: List[str] = []

    strong_hit = False
    aux_hit = False
    aux_keywords: List[str] = []
    keypad_companion_hit = False
    companion_labels: List[str] = []

    for item in items:
        nt = _norm_text(item["text"])
        if not nt:
            continue
        for phrase in LOCK_STRONG_PHRASES:
            if phrase in nt:
                strong_hit = True
                matched_keywords.append(item["text"])
                signals.append(f"strong_phrase:{phrase}")
        for phrase in LOCK_AUX_PHRASES:
            if phrase in nt:
                aux_hit = True
                aux_keywords.append(item["text"])
                signals.append(f"aux_phrase:{phrase}")
        if nt in LOCK_EXACT_STRONG_LABELS:
            strong_hit = True
            matched_keywords.append(item["text"])
            signals.append(f"strong_label:{nt}")
        if nt in LOCK_KEYPAD_COMPANION_LABELS:
            keypad_companion_hit = True
            companion_labels.append(item["text"])

    clock_item = _detect_large_top_clock(items)
    date_item = _detect_lock_date_line(items)
    keypad = _detect_passcode_keypad(items)

    if clock_item is not None:
        signals.append(f"large_clock:{clock_item['text']}")
    if date_item is not None:
        signals.append(f"date_line:{date_item['text']}")
    if keypad["present"]:
        signals.append(f"passcode_keypad:{len(keypad['digits'])}digits")

    clock_plus_layout = bool(clock_item is not None and (date_item is not None or keypad["present"]))
    keypad_plus_cue = bool(keypad["present"] and keypad_companion_hit)
    # Biometric labels ("Face ID" / "面容 ID" / "Touch ID" / "触控 ID") only indicate
    # a lock screen when accompanied by lock-screen layout cues (large top clock or
    # passcode keypad), avoiding false positives on unlocked Settings or app prompts.
    aux_plus_lock_context = bool(aux_hit and (clock_item is not None or keypad["present"]))
    if aux_plus_lock_context:
        matched_keywords.extend(aux_keywords)
    if keypad_plus_cue:
        for lbl in companion_labels:
            matched_keywords.append(lbl)
            signals.append(f"keypad_cue:{_norm_text(lbl)}")

    if not (strong_hit or clock_plus_layout or keypad_plus_cue or aux_plus_lock_context):
        return None

    return {
        "locked": True,
        "signals": _dedupe_preserve(signals),
        "matched_keywords": _dedupe_preserve(matched_keywords),
        "has_large_clock": clock_item is not None,
        "has_date_line": date_item is not None,
        "has_passcode_keypad": keypad["present"],
    }


def _is_forbidden_button_text(text: str) -> bool:
    nt = _norm_text(text)
    if not nt:
        return True
    for word in FORBIDDEN_BUTTON_WORDS:
        if nt == word:
            return True
        if word.isascii():
            if len(word) >= 2 and re.search(rf"\b{re.escape(word)}\b", nt):
                return True
        elif len(word) >= 2 and word in nt:
            return True
    return False


def _is_safe_defer_button_text(text: str) -> bool:
    nt = _norm_text(text)
    if nt not in SAFE_DEFER_BUTTON_WHITELIST:
        return False
    return not _is_forbidden_button_text(nt)


def _extract_popup_buttons(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buttons: List[Dict[str, Any]] = []
    for item in items:
        text = item["text"]
        nt = _norm_text(text)
        if not nt or len(text) > 28:
            continue
        is_safe = _is_safe_defer_button_text(text)
        is_forb = _is_forbidden_button_text(text)
        # Include any recognized button word or short centered modal button item
        in_modal_band = 0.22 <= float(item["cy"]) <= 0.90 and float(item["w"]) <= 0.85
        if is_safe or is_forb or (in_modal_band and len(text) <= 14):
            buttons.append({
                "text": text,
                "cx": item["cx"],
                "cy": item["cy"],
                "confidence": item["confidence"],
                "x": item["x"],
                "y": item["y"],
                "w": item["w"],
                "h": item["h"],
                "safe_defer": is_safe,
                "forbidden": is_forb,
            })
    return buttons


def classify_system_popup(
    ocr_items: Sequence[Dict[str, Any]],
    *,
    image_bytes: Optional[bytes] = None,
    frame_meta: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Classify system-level popups from OCR items (+ optional PIL visual evidence).

    Categories:
    - ``"auth"``: high-risk / credential / passcode / Apple ID / Trust / Update Tonight
      (ALWAYS hard-stop, never auto-clicked).
    - ``"update"``: pure software/system update prompt (hard-stop by default; eligible
      for safe defer ONLY when policy & strict button checks all pass).
    """
    _ = frame_meta
    items = _normalize_ocr_items(ocr_items)
    if not items:
        return None

    full_text = "\n".join(i["text"] for i in items)
    norm_full = _norm_text(full_text)

    auth_matches: List[str] = []
    update_matches: List[str] = []
    credential_signals: List[str] = []
    generic_pw_matches: List[str] = []

    for kw in AUTH_HIGH_RISK_KEYWORDS:
        if kw in norm_full:
            auth_matches.append(kw)
    for kw in UPDATE_POPUP_KEYWORDS:
        if kw in norm_full:
            update_matches.append(kw)
    for tok in CREDENTIAL_GUARD_TOKENS:
        if tok in norm_full:
            credential_signals.append(tok)
    for kw in GENERIC_PASSWORD_KEYWORDS:
        if kw in norm_full:
            generic_pw_matches.append(kw)

    visual_style = analyze_popup_visual_style(image_bytes)
    buttons = _extract_popup_buttons(items)

    # Generic password prompts ("输入密码" / "輸入密碼" / "enter password") require
    # corroborating system-popup context so ordinary app login/payment forms are not
    # false-blocked.
    if generic_pw_matches and not auth_matches:
        has_system_kw = (
            bool(update_matches)
            or any(tok in norm_full for tok in SYSTEM_POPUP_CONTEXT_CJK)
            or bool(SYSTEM_POPUP_CONTEXT_ASCII_RE.search(norm_full))
        )
        has_modal_visual = bool(
            visual_style.get("centered_card") and visual_style.get("dim_background")
        )
        norm_labels = {_norm_text(i["text"]) for i in items if len(i["text"]) <= 18}
        has_alert_buttons = any(
            a in norm_labels and b in norm_labels for a, b in SYSTEM_ALERT_BUTTON_PAIRS
        )
        if has_system_kw or has_modal_visual or has_alert_buttons:
            auth_matches.extend(generic_pw_matches)

    if not auth_matches and not update_matches:
        return None

    category = "auth" if (auth_matches or credential_signals) else "update"
    matched_keywords = _dedupe_preserve(auth_matches + update_matches)

    return {
        "category": category,
        "matched_keywords": matched_keywords,
        "auth_keywords": _dedupe_preserve(auth_matches),
        "update_keywords": _dedupe_preserve(update_matches),
        "credential_signals": _dedupe_preserve(credential_signals),
        "buttons": buttons,
        "text": full_text,
        "visual_style": visual_style,
    }


def pick_safe_defer_button(
    popup: Optional[Dict[str, Any]],
    ocr_items: Sequence[Dict[str, Any]],
    *,
    min_confidence: float = DEFAULT_SAFE_DEFER_MIN_CONFIDENCE,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Select the unique, high-confidence safe defer button for a pure update popup.

    Returns ``(button_dict, "ok")`` ONLY when EVERY condition holds:
    1. ``popup["category"] == "update"`` with zero auth/credential/lock signals.
    2. Exact whitelist match in ``SAFE_DEFER_BUTTON_WHITELIST``.
    3. Zero forbidden action words inside the candidate button text.
    4. Exactly ONE candidate button across the entire frame (uniqueness).
    5. Confidence >= ``min_confidence`` (default 0.85) and valid normalized coords.

    Otherwise returns ``(None, reason_code)`` so the caller hard-stops.
    """
    if not popup or popup.get("category") != "update":
        return None, "not_pure_update_popup"
    if popup.get("auth_keywords") or popup.get("credential_signals"):
        return None, "credential_or_high_risk_signal_present"

    items = _normalize_ocr_items(ocr_items)
    if classify_lock_screen(items) is not None:
        return None, "lock_screen_signal_present"

    whitelist_hits: List[Dict[str, Any]] = []
    for item in items:
        text = item["text"]
        if _is_safe_defer_button_text(text):
            whitelist_hits.append(item)

    if len(whitelist_hits) == 0:
        return None, "no_safe_defer_button"
    if len(whitelist_hits) > 1:
        return None, f"ambiguous_defer_buttons({len(whitelist_hits)})"

    btn = whitelist_hits[0]
    conf = float(btn.get("confidence") or 0.0)
    if conf < float(min_confidence):
        return None, f"low_confidence({conf:.2f}<{min_confidence:.2f})"

    cx = float(btn.get("cx", -1.0))
    cy = float(btn.get("cy", -1.0))
    if not (0.0 < cx < 1.0 and 0.0 < cy < 1.0):
        return None, "invalid_button_coordinates"

    return {
        "text": btn["text"],
        "cx": round(cx, 4),
        "cy": round(cy, 4),
        "confidence": round(conf, 4),
        "x": btn["x"],
        "y": btn["y"],
        "w": btn["w"],
        "h": btn["h"],
    }, "ok"


# ── Artifact persistence & structured reporting ──────────────────────────────
_ARTIFACT_SEQ_LOCK = threading.Lock()
_ARTIFACT_SEQ = 0


def _next_artifact_stamp() -> str:
    global _ARTIFACT_SEQ
    with _ARTIFACT_SEQ_LOCK:
        _ARTIFACT_SEQ = (_ARTIFACT_SEQ + 1) % 10000
        seq = _ARTIFACT_SEQ
    now = datetime.now()
    return f"{now.strftime('%Y%m%d-%H%M%S')}-{now.microsecond // 1000:03d}-{seq:04d}"


def _safe_udid_slug(udid: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(udid or "unknown")).strip("_")
    return (slug or "unknown")[:48]


def _save_guard_artifacts(
    *,
    udid: str,
    frame_bytes: Optional[bytes],
    payload: Dict[str, Any],
    artifact_dir: Optional[Path | str],
) -> Optional[str]:
    if not frame_bytes:
        return None
    target_dir = Path(artifact_dir) if artifact_dir is not None else DEFAULT_GUARD_DIR
    stamp = _next_artifact_stamp()
    stem = f"{_safe_udid_slug(udid)}-{stamp}"
    jpg_path = target_dir / f"{stem}.jpg"
    json_path = target_dir / f"{stem}.json"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        jpg_path.write_bytes(frame_bytes)
        record = {
            k: v
            for k, v in payload.items()
            if k not in ("screenshot", "after_screenshot") and not str(k).startswith("_")
        }
        record["timestamp"] = datetime.now().isoformat(timespec="milliseconds")
        record["udid"] = udid
        record["screenshot_path"] = str(jpg_path)
        json_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(jpg_path)
    except OSError as exc:
        _log.warning("failed to save screen_guard artifacts in %s: %s", target_dir, exc)
        return None


def _emit_guard_log(udid: str, stage: str, result: Dict[str, Any]) -> None:
    popup = result.get("popup") or {}
    log_obj = {
        "event": "screen_guard",
        "udid": udid,
        "stage": stage,
        "status": result.get("status"),
        "blocked": bool(result.get("blocked")),
        "hard_stop": bool(result.get("hard_stop")),
        "reason": result.get("reason"),
        "action_taken": result.get("action_taken"),
        "signals": result.get("signals"),
        "popup_category": popup.get("category") if isinstance(popup, dict) else None,
        "matched_keywords": popup.get("matched_keywords") if isinstance(popup, dict) else result.get("matched_keywords"),
        "tapped_button": result.get("tapped_button"),
        "screenshot_path": result.get("screenshot_path"),
        "elapsed_ms": result.get("elapsed_ms"),
    }
    line = json.dumps(log_obj, ensure_ascii=False)
    if result.get("blocked"):
        _log.warning("screen_guard %s", line)
    else:
        _log.info("screen_guard %s", line)


def _format_lock_report(lock_info: Dict[str, Any], ocr_text: str, screenshot_path: Optional[str]) -> str:
    sigs = "、".join(lock_info.get("signals") or []) or "未知"
    snippet = re.sub(r"\s+", " ", ocr_text or "").strip()[:120]
    parts = [
        LOCK_SCREEN_MESSAGE,
        f"命中锁屏信号：{sigs}",
    ]
    if snippet:
        parts.append(f"OCR文本：{snippet}")
    if screenshot_path:
        parts.append(f"截图已保存：{screenshot_path}")
    return "；".join(parts)


def _format_popup_hard_stop_report(
    popup: Dict[str, Any],
    *,
    defer_reason: str,
    screenshot_path: Optional[str],
) -> str:
    cat = popup.get("category") or "unknown"
    cat_zh = "高危凭据/验证弹窗" if cat == "auth" else ("系统更新提示弹窗" if cat == "update" else "系统级弹窗")
    kws = "、".join(popup.get("matched_keywords") or []) or "无"
    btns = "、".join(b["text"] for b in (popup.get("buttons") or [])[:8]) or "无"
    vis = popup.get("visual_style") or {}
    vis_desc = (
        f"居中卡片={vis.get('centered_card')}, 外围压暗={vis.get('dim_background')}"
        if vis.get("analyzed")
        else "未分析"
    )
    parts = [
        f"检测到{cat_zh}（category={cat}），已原地硬停并禁止点击任意按钮",
        f"命中关键词：{kws}",
        f"识别按钮：{btns}",
        f"视觉特征：{vis_desc}",
        f"未自动推迟原因：{defer_reason}",
    ]
    if screenshot_path:
        parts.append(f"截图已保存：{screenshot_path}")
    return "；".join(parts)


def _format_dismissed_report(
    popup: Dict[str, Any],
    btn: Dict[str, Any],
    *,
    screenshot_path: Optional[str],
) -> str:
    kws = "、".join(popup.get("matched_keywords") or []) or "无"
    parts = [
        (
            f"检测到纯系统更新提示弹窗，已按安全推迟策略点击按钮「{btn['text']}」"
            f"（归一化坐标 nx={btn['cx']:.4f}, ny={btn['cy']:.4f}，置信度={btn['confidence']:.2f}），"
            "复核确认弹窗已关闭"
        ),
        f"命中关键词：{kws}",
    ]
    if screenshot_path:
        parts.append(f"截图已保存：{screenshot_path}")
    return "；".join(parts)


def _format_dismiss_failed_report(
    btn: Dict[str, Any],
    after_status: str,
    *,
    screenshot_path: Optional[str],
) -> str:
    parts = [
        (
            f"已尝试点击纯更新弹窗的安全推迟按钮「{btn['text']}」"
            f"（归一化坐标 nx={btn['cx']:.4f}, ny={btn['cy']:.4f}，置信度={btn['confidence']:.2f}），"
            f"但复核后仍处于拦截状态（status={after_status}），已原地硬停，请人工处理"
        ),
    ]
    if screenshot_path:
        parts.append(f"截图已保存：{screenshot_path}")
    return "；".join(parts)


# ── ScreenGuard service ──────────────────────────────────────────────────────
OcrCallable = Callable[..., Dict[str, Any]]


class ScreenGuardService:
    """Stateful facade holding optional OCR/artifact overrides for tests & runtime."""

    def __init__(
        self,
        *,
        ocr_fn: Optional[OcrCallable] = None,
        artifact_dir: Optional[Path | str] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._ocr_fn: Optional[OcrCallable] = ocr_fn
        self._artifact_dir: Optional[Path] = Path(artifact_dir) if artifact_dir is not None else None

    def set_ocr_fn(self, fn: Optional[OcrCallable]) -> None:
        with self._lock:
            self._ocr_fn = fn

    def get_ocr_fn(self) -> Optional[OcrCallable]:
        with self._lock:
            return self._ocr_fn

    def set_artifact_dir(self, path: Optional[Path | str]) -> None:
        with self._lock:
            self._artifact_dir = Path(path) if path is not None else None

    def get_artifact_dir(self) -> Path:
        with self._lock:
            if self._artifact_dir is not None:
                return self._artifact_dir
        env_dir = os.environ.get("AGENT_GUARD_LOG_DIR", "").strip()
        return Path(env_dir) if env_dir else DEFAULT_GUARD_DIR

    @staticmethod
    def resolve_fail_closed(fail_closed: Optional[bool] = None) -> bool:
        if fail_closed is not None:
            return bool(fail_closed)
        return _env_bool("AGENT_PRECHECK_FAIL_CLOSED", False)

    @staticmethod
    def resolve_allow_dismiss_update_popup(allow_dismiss_update_popup: Optional[bool] = None) -> bool:
        if allow_dismiss_update_popup is not None:
            return bool(allow_dismiss_update_popup)
        return _env_bool("AGENT_ALLOW_DISMISS_UPDATE_POPUP", False)

    def _invoke_ocr(
        self,
        frame_bytes: Optional[bytes],
        *,
        ocr_fn: Optional[OcrCallable] = None,
        level: Optional[str] = None,
        languages: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        if not frame_bytes:
            return {
                "available": False,
                "reason": "no_frame",
                "error": "No screen frame available for precheck",
                "items": [],
                "full_text": "",
                "elapsed_ms": 0,
            }

        eff_level = (
            str(level or os.environ.get("AGENT_PRECHECK_OCR_LEVEL") or DEFAULT_OCR_LEVEL).strip().lower()
        )
        eff_level = "accurate" if eff_level == "accurate" else "fast"
        eff_langs = list(languages) if languages else list(DEFAULT_OCR_LANGUAGES)

        fn = ocr_fn if ocr_fn is not None else self.get_ocr_fn()
        if fn is not None:
            try:
                try:
                    raw = fn(frame_bytes, level=eff_level, languages=eff_langs)
                except TypeError:
                    raw = fn(frame_bytes)
            except Exception as exc:  # noqa: BLE001
                return {
                    "available": False,
                    "reason": "ocr_error",
                    "error": str(exc),
                    "items": [],
                    "full_text": "",
                    "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
                }
            if not isinstance(raw, dict):
                return {
                    "available": False,
                    "reason": "ocr_invalid_result",
                    "error": "OCR callable did not return a dict",
                    "items": [],
                    "full_text": "",
                    "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
                }
            items = _normalize_ocr_items(raw.get("items") or [])
            full_text = str(raw.get("full_text") or "\n".join(i["text"] for i in items))
            return {
                "available": True,
                "items": items,
                "full_text": full_text,
                "engine": str(raw.get("engine") or "injected_ocr"),
                "level": eff_level,
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }

        # Default production path: macOS Apple Vision OCR helper
        if sys.platform != "darwin":
            return {
                "available": False,
                "reason": "non_macos",
                "error": "Apple Vision OCR is only supported on macOS hosts",
                "items": [],
                "full_text": "",
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }
        if not ocr_service._BIN_PATH.exists() and not ocr_service._SWIFT_SRC.exists():
            return {
                "available": False,
                "reason": "ocr_binary_missing",
                "error": f"Apple Vision OCR binary and source missing: {ocr_service._BIN_PATH}",
                "items": [],
                "full_text": "",
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }

        # Validate image dimensions before spawning helper subprocess so tiny
        # 1x1 test fixtures or corrupt frames never slow down or error out.
        try:
            from PIL import Image  # type: ignore

            with Image.open(io.BytesIO(frame_bytes)) as img:
                iw, ih = img.size
            if iw < 8 or ih < 8:
                return {
                    "available": True,
                    "items": [],
                    "full_text": "",
                    "engine": "skip_tiny_image",
                    "level": eff_level,
                    "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
                }
        except Exception as exc:  # noqa: BLE001
            return {
                "available": False,
                "reason": "invalid_image",
                "error": f"Invalid frame image: {exc}",
                "items": [],
                "full_text": "",
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }

        try:
            raw = ocr_service.run_ocr(frame_bytes, level=eff_level, languages=eff_langs)
        except Exception as exc:  # noqa: BLE001
            return {
                "available": False,
                "reason": "ocr_error",
                "error": str(exc),
                "items": [],
                "full_text": "",
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }

        items = _normalize_ocr_items(raw.get("items") or [])
        full_text = str(raw.get("full_text") or "\n".join(i["text"] for i in items))
        return {
            "available": True,
            "items": items,
            "full_text": full_text,
            "engine": str(raw.get("engine") or "apple_vision"),
            "level": eff_level,
            "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
        }

    def precheck_frame(
        self,
        frame_bytes: Optional[bytes],
        *,
        udid: str = "",
        ocr_fn: Optional[OcrCallable] = None,
        ocr_level: Optional[str] = None,
        languages: Optional[Sequence[str]] = None,
        allow_dismiss_update_popup: Optional[bool] = None,
        fail_closed: Optional[bool] = None,
        min_defer_confidence: Optional[float] = None,
        artifact_dir: Optional[Path | str] = None,
        save_artifacts: bool = True,
        source: str = "unknown",
        stage: str = "precheck",
    ) -> Dict[str, Any]:
        """Classify a single screen frame without executing any touch."""
        t0 = time.monotonic()
        eff_fail_closed = self.resolve_fail_closed(fail_closed)
        eff_allow_dismiss = self.resolve_allow_dismiss_update_popup(allow_dismiss_update_popup)
        eff_min_conf = (
            float(min_defer_confidence)
            if min_defer_confidence is not None
            else _env_float("AGENT_PRECHECK_DEFER_MIN_CONF", DEFAULT_SAFE_DEFER_MIN_CONFIDENCE, lo=0.5, hi=1.0)
        )
        eff_artifact_dir = Path(artifact_dir) if artifact_dir is not None else self.get_artifact_dir()

        ocr_res = self._invoke_ocr(frame_bytes, ocr_fn=ocr_fn, level=ocr_level, languages=languages)
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))

        if not ocr_res["available"]:
            g_status = "no_frame" if ocr_res["reason"] == "no_frame" else "ocr_unavailable"
            if eff_fail_closed:
                screenshot_url = to_data_url(frame_bytes, "image/jpeg") if frame_bytes else None
                res: Dict[str, Any] = {
                    "ok": False,
                    "status": g_status,
                    "guard_status": g_status,
                    "blocked": True,
                    "hard_stop": True,
                    "tap_executed": False,
                    "changed": False,
                    "reason": ocr_res["reason"],
                    "error": ocr_res.get("error"),
                    "message": f"点击前预检不可用（{g_status}），已按 fail_closed 策略硬停",
                    "report": f"点击前预检不可用（{g_status}: {ocr_res.get('error') or ocr_res['reason']}），已按严格模式（fail_closed）硬停，未发送点击。",
                    "screenshot": screenshot_url,
                    "screenshot_path": None,
                    "ocr_text": "",
                    "source": source,
                    "elapsed_ms": elapsed_ms,
                }
                if save_artifacts and frame_bytes:
                    res["screenshot_path"] = _save_guard_artifacts(
                        udid=udid, frame_bytes=frame_bytes, payload=res, artifact_dir=eff_artifact_dir
                    )
                _emit_guard_log(udid, stage, res)
                return res
            return {
                "ok": True,
                "status": TouchStatus.OK.value,
                "guard_status": g_status,
                "blocked": False,
                "hard_stop": False,
                "reason": ocr_res["reason"],
                "error": ocr_res.get("error"),
                "ocr_text": "",
                "source": source,
                "elapsed_ms": elapsed_ms,
            }

        items = ocr_res["items"]
        full_text = ocr_res["full_text"]

        # Step 1: Lock screen check (highest priority; NEVER tap)
        lock_info = classify_lock_screen(items)
        if lock_info is not None:
            screenshot_url = to_data_url(frame_bytes, "image/jpeg") if frame_bytes else None
            res = {
                "ok": False,
                "status": TouchStatus.LOCKED.value,
                "guard_status": TouchStatus.LOCKED.value,
                "locked": True,
                "blocked": True,
                "hard_stop": True,
                "tap_executed": False,
                "changed": False,
                "reason": "lock_screen_detected",
                "message": LOCK_SCREEN_MESSAGE,
                "signals": lock_info["signals"],
                "matched_keywords": lock_info["matched_keywords"],
                "ocr_text": full_text,
                "screenshot": screenshot_url,
                "screenshot_path": None,
                "report": "",
                "source": source,
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }
            saved_path = (
                _save_guard_artifacts(udid=udid, frame_bytes=frame_bytes, payload=res, artifact_dir=eff_artifact_dir)
                if save_artifacts
                else None
            )
            res["screenshot_path"] = saved_path
            res["report"] = _format_lock_report(lock_info, full_text, saved_path)
            if saved_path:
                # Re-sync report into saved json file
                try:
                    json_path = Path(saved_path).with_suffix(".json")
                    if json_path.exists():
                        data = json.loads(json_path.read_text(encoding="utf-8"))
                        data["report"] = res["report"]
                        json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError:
                    pass
            _emit_guard_log(udid, stage, res)
            return res

        # Step 2: System popup check
        popup = classify_system_popup(items, image_bytes=frame_bytes)
        if popup is not None:
            candidate_btn: Optional[Dict[str, Any]] = None
            defer_reason = "policy_disabled"
            if eff_allow_dismiss:
                candidate_btn, defer_reason = pick_safe_defer_button(
                    popup, items, min_confidence=eff_min_conf
                )
            elif popup.get("category") == "auth":
                defer_reason = "high_risk_auth_popup_always_hard_stop"

            screenshot_url = to_data_url(frame_bytes, "image/jpeg") if frame_bytes else None
            res = {
                "ok": False,
                "status": TouchStatus.SYSTEM_POPUP.value,
                "guard_status": TouchStatus.SYSTEM_POPUP.value,
                "blocked": True,
                "hard_stop": True,
                "tap_executed": False,
                "changed": False,
                "reason": "system_popup_detected",
                "message": "检测到系统级弹窗，已原地硬停并禁止点击",
                "popup": popup,
                "matched_keywords": popup["matched_keywords"],
                "action_taken": "none",
                "tapped_button": None,
                "defer_candidate": candidate_btn,
                "defer_reason": defer_reason,
                "ocr_text": full_text,
                "screenshot": screenshot_url,
                "screenshot_path": None,
                "report": "",
                "source": source,
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }
            if candidate_btn is None:
                saved_path = (
                    _save_guard_artifacts(
                        udid=udid, frame_bytes=frame_bytes, payload=res, artifact_dir=eff_artifact_dir
                    )
                    if save_artifacts
                    else None
                )
                res["screenshot_path"] = saved_path
                res["report"] = _format_popup_hard_stop_report(
                    popup, defer_reason=defer_reason, screenshot_path=saved_path
                )
                if saved_path:
                    try:
                        json_path = Path(saved_path).with_suffix(".json")
                        if json_path.exists():
                            data = json.loads(json_path.read_text(encoding="utf-8"))
                            data["report"] = res["report"]
                            json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    except OSError:
                        pass
                _emit_guard_log(udid, stage, res)
            else:
                res["report"] = _format_popup_hard_stop_report(
                    popup, defer_reason="eligible_for_safe_defer", screenshot_path=None
                )
            return res

        return {
            "ok": True,
            "status": TouchStatus.OK.value,
            "guard_status": TouchStatus.OK.value,
            "blocked": False,
            "hard_stop": False,
            "ocr_text": full_text,
            "source": source,
            "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
        }

    def guard_before_touch(
        self,
        udid: str,
        frame_bytes: Optional[bytes],
        *,
        tap_fn: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        capture_fn: Optional[Callable[..., Any]] = None,
        ocr_fn: Optional[OcrCallable] = None,
        ocr_level: Optional[str] = None,
        languages: Optional[Sequence[str]] = None,
        allow_dismiss_update_popup: Optional[bool] = None,
        fail_closed: Optional[bool] = None,
        min_defer_confidence: Optional[float] = None,
        artifact_dir: Optional[Path | str] = None,
        save_artifacts: bool = True,
        source: str = "unknown",
        stage: str = "precheck",
        prefer_stream: Optional[bool] = None,
        post_dismiss_wait: float = DEFAULT_POST_DISMISS_WAIT_S,
    ) -> Dict[str, Any]:
        """Full pre-touch guard including optional safe-defer dismissal & re-verification."""
        t0 = time.monotonic()
        eff_allow_dismiss = self.resolve_allow_dismiss_update_popup(allow_dismiss_update_popup)
        eff_artifact_dir = Path(artifact_dir) if artifact_dir is not None else self.get_artifact_dir()

        pre = self.precheck_frame(
            frame_bytes,
            udid=udid,
            ocr_fn=ocr_fn,
            ocr_level=ocr_level,
            languages=languages,
            allow_dismiss_update_popup=eff_allow_dismiss,
            fail_closed=fail_closed,
            min_defer_confidence=min_defer_confidence,
            artifact_dir=eff_artifact_dir,
            save_artifacts=save_artifacts,
            source=source,
            stage=stage,
        )

        if not pre.get("blocked"):
            return pre

        candidate_btn = pre.get("defer_candidate")
        if (
            not eff_allow_dismiss
            or pre.get("status") != TouchStatus.SYSTEM_POPUP.value
            or not candidate_btn
        ):
            pre.pop("defer_candidate", None)
            return pre

        # Safe defer click is explicitly authorized and unambiguous
        from services.ios_control_service import ios_control_service

        do_tap = tap_fn or (lambda dev_id, body: ios_control_service.tap(dev_id, body))
        do_capture = capture_fn or (
            lambda dev_id: touch_recovery_service.capture_frame(
                dev_id,
                prefer_stream=prefer_stream,
            )
        )

        tapped_button = {
            "text": candidate_btn["text"],
            "cx": candidate_btn["cx"],
            "cy": candidate_btn["cy"],
            "confidence": candidate_btn["confidence"],
            "x": candidate_btn["x"],
            "y": candidate_btn["y"],
            "w": candidate_btn["w"],
            "h": candidate_btn["h"],
        }

        try:
            do_tap(udid, {"nx": tapped_button["cx"], "ny": tapped_button["cy"]})
        except Exception as exc:  # noqa: BLE001
            popup = pre["popup"]
            fail_res: Dict[str, Any] = {
                "ok": False,
                "status": TouchStatus.SYSTEM_POPUP.value,
                "guard_status": TouchStatus.SYSTEM_POPUP.value,
                "blocked": True,
                "hard_stop": True,
                "dismissed": False,
                "changed": False,
                "tap_executed": False,
                "defer_tap_executed": False,
                "action_taken": "tapped_safe_defer_error",
                "tapped_button": tapped_button,
                "reason": "safe_defer_tap_failed",
                "error": str(exc),
                "message": f"安全推迟按钮「{tapped_button['text']}」点击失败，已原地硬停",
                "popup": popup,
                "matched_keywords": popup["matched_keywords"],
                "ocr_text": pre.get("ocr_text", ""),
                "screenshot": pre.get("screenshot"),
                "screenshot_path": None,
                "report": "",
                "source": source,
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
            }
            saved = (
                _save_guard_artifacts(
                    udid=udid, frame_bytes=frame_bytes, payload=fail_res, artifact_dir=eff_artifact_dir
                )
                if save_artifacts
                else None
            )
            fail_res["screenshot_path"] = saved
            fail_res["report"] = _format_dismiss_failed_report(
                tapped_button, f"tap_error:{exc}", screenshot_path=saved
            )
            _emit_guard_log(udid, stage, fail_res)
            return fail_res

        if post_dismiss_wait > 0:
            time.sleep(post_dismiss_wait)

        after_raw: Optional[bytes] = None
        after_source = source
        try:
            cap = do_capture(udid)
            if isinstance(cap, dict):
                after_raw = cap.get("bytes")
                after_source = str(cap.get("source") or source)
            elif isinstance(cap, (bytes, bytearray)):
                after_raw = bytes(cap)
        except Exception as exc:  # noqa: BLE001
            after_raw = None
            _log.warning("post-defer recapture failed for %s: %s", udid[:8], exc)

        # Re-verify with allow_dismiss_update_popup=False so it can never loop.
        after_pre = self.precheck_frame(
            after_raw,
            udid=udid,
            ocr_fn=ocr_fn,
            ocr_level=ocr_level,
            languages=languages,
            allow_dismiss_update_popup=False,
            fail_closed=True,
            artifact_dir=eff_artifact_dir,
            save_artifacts=False,
            source=after_source,
            stage=f"{stage}_after_defer",
        )

        popup = pre["popup"]
        if not after_pre.get("blocked"):
            dismissed_res: Dict[str, Any] = {
                "ok": True,
                "status": TouchStatus.UPDATE_POPUP_DISMISSED.value,
                "guard_status": TouchStatus.UPDATE_POPUP_DISMISSED.value,
                "blocked": False,
                "hard_stop": False,
                "dismissed": True,
                "changed": True,
                "tap_executed": False,
                "defer_tap_executed": True,
                "action_taken": "tapped_safe_defer",
                "tapped_button": tapped_button,
                "reason": "update_popup_dismissed",
                "message": f"已点击安全推迟按钮「{tapped_button['text']}」并关闭系统更新提示弹窗",
                "popup": popup,
                "matched_keywords": popup["matched_keywords"],
                "ocr_text": pre.get("ocr_text", ""),
                "screenshot": pre.get("screenshot"),
                "after_screenshot": to_data_url(after_raw, "image/jpeg") if after_raw else None,
                "screenshot_path": None,
                "report": "",
                "source": after_source,
                "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
                "_after_frame": after_raw,
            }
            saved = (
                _save_guard_artifacts(
                    udid=udid, frame_bytes=frame_bytes, payload=dismissed_res, artifact_dir=eff_artifact_dir
                )
                if save_artifacts
                else None
            )
            dismissed_res["screenshot_path"] = saved
            dismissed_res["report"] = _format_dismissed_report(
                popup, tapped_button, screenshot_path=saved
            )
            if saved:
                try:
                    json_path = Path(saved).with_suffix(".json")
                    if json_path.exists():
                        data = json.loads(json_path.read_text(encoding="utf-8"))
                        data["report"] = dismissed_res["report"]
                        json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError:
                    pass
            _emit_guard_log(udid, stage, dismissed_res)
            return dismissed_res

        # Popup persisted, or a new popup/lock screen appeared -> HARD STOP
        after_status = str(after_pre.get("status") or TouchStatus.SYSTEM_POPUP.value)
        final_status = (
            TouchStatus.LOCKED.value
            if after_status == TouchStatus.LOCKED.value
            else TouchStatus.SYSTEM_POPUP.value
        )
        hard_res: Dict[str, Any] = {
            "ok": False,
            "status": final_status,
            "guard_status": final_status,
            "locked": final_status == TouchStatus.LOCKED.value,
            "blocked": True,
            "hard_stop": True,
            "dismissed": False,
            "changed": False,
            "tap_executed": False,
            "defer_tap_executed": True,
            "action_taken": "tapped_safe_defer_failed",
            "tapped_button": tapped_button,
            "reason": "post_defer_recheck_blocked",
            "after_status": after_status,
            "message": (
                LOCK_SCREEN_MESSAGE
                if final_status == TouchStatus.LOCKED.value
                else "尝试推迟更新弹窗后仍检测到系统弹窗，已原地硬停"
            ),
            "popup": after_pre.get("popup") or popup,
            "signals": after_pre.get("signals") or [],
            "matched_keywords": (after_pre.get("popup") or popup).get("matched_keywords", []),
            "ocr_text": after_pre.get("ocr_text") or pre.get("ocr_text", ""),
            "screenshot": to_data_url(after_raw, "image/jpeg") if after_raw else pre.get("screenshot"),
            "screenshot_path": None,
            "report": "",
            "source": after_source,
            "elapsed_ms": int(round((time.monotonic() - t0) * 1000)),
        }
        saved = (
            _save_guard_artifacts(
                udid=udid,
                frame_bytes=after_raw or frame_bytes,
                payload=hard_res,
                artifact_dir=eff_artifact_dir,
            )
            if save_artifacts
            else None
        )
        hard_res["screenshot_path"] = saved
        hard_res["report"] = _format_dismiss_failed_report(
            tapped_button, after_status, screenshot_path=saved
        )
        if saved:
            try:
                json_path = Path(saved).with_suffix(".json")
                if json_path.exists():
                    data = json.loads(json_path.read_text(encoding="utf-8"))
                    data["report"] = hard_res["report"]
                    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
        _emit_guard_log(udid, stage, hard_res)
        return hard_res


screen_guard = ScreenGuardService()


def precheck_frame(frame_bytes: Optional[bytes], **kwargs: Any) -> Dict[str, Any]:
    """Module-level shortcut to ``screen_guard.precheck_frame``."""
    return screen_guard.precheck_frame(frame_bytes, **kwargs)


def guard_before_touch(udid: str, frame_bytes: Optional[bytes], **kwargs: Any) -> Dict[str, Any]:
    """Module-level shortcut to ``screen_guard.guard_before_touch``."""
    return screen_guard.guard_before_touch(udid, frame_bytes, **kwargs)


def touch_recovery_guard_hook(
    udid: str,
    raw_jpeg: Optional[bytes],
    **kwargs: Any,
) -> Optional[Dict[str, Any]]:
    """Hook registered with ``touch_recovery_service`` to guard every touch/retest."""
    stage = str(kwargs.get("stage") or "precheck")
    source = str(kwargs.get("source") or "unknown")
    prefer_stream = kwargs.get("prefer_stream")
    allow_dismiss = kwargs.get("allow_dismiss_update_popup")
    fail_closed = kwargs.get("fail_closed")
    ocr_fn = kwargs.get("ocr_fn")
    ocr_level = kwargs.get("ocr_level")
    artifact_dir = kwargs.get("artifact_dir")
    post_dismiss_wait = kwargs.get("post_dismiss_wait", DEFAULT_POST_DISMISS_WAIT_S)

    res = screen_guard.guard_before_touch(
        udid,
        raw_jpeg,
        ocr_fn=ocr_fn,
        ocr_level=ocr_level,
        allow_dismiss_update_popup=allow_dismiss,
        fail_closed=fail_closed,
        artifact_dir=artifact_dir,
        source=source,
        stage=stage,
        prefer_stream=prefer_stream,
        post_dismiss_wait=post_dismiss_wait,
    )
    if res.get("blocked") or res.get("status") == TouchStatus.UPDATE_POPUP_DISMISSED.value:
        return res
    return None


def install_touch_recovery_guard() -> None:
    """Register the TASK-2 screen guard hook with ``touch_recovery_service``."""
    touch_recovery_service.set_screen_guard_hook(touch_recovery_guard_hook)


# Register automatically on import so all touch_recovery & Agent API entry points
# inherit pre-touch lock-screen and system-popup protection out of the box.
if touch_recovery_service.get_screen_guard_hook() is None:
    install_touch_recovery_guard()
