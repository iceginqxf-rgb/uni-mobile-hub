"""Unified AI Agent HTTP API (/api/v1/agent/*).

Provides a flat, cross-OS REST surface for pure-vision AI agents with:
  - Static Bearer Token or X-Agent-Token auth (alongside normal login sessions)
  - Automatic device discovery, reservation check/claim, and connection on demand
  - Normalized 0.0..1.0 coordinates (nx/ny) across Android and iOS screens
"""

from __future__ import annotations

import time
from contextlib import suppress
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from flask import Blueprint, Response, request

from api import api
from ios.esp32_hid import esp32_hid_registry
from services import auth_service, get_adapter, ocr_service
from services import reservation_service as reservations
from services.ios_app_service import IOSAppService
from services.ios_control_service import ios_control_service
from services.screen_guard import screen_guard
from services.touch_recovery import TouchStatus, touch_recovery_service
from services.request_validators import require
from services.reservation_service import ReservationError
from services.runtime_state import state
from utils.app_errors import AppError, ErrorCode
from utils.image_utils import (
    image_diff_metrics,
    parse_norm_rect,
    process_agent_image,
    to_data_url,
)

bp = Blueprint("agent", __name__, url_prefix="/api/v1/agent")

_AUTO_CLAIM_MINUTES = 60
_AUTO_EXTEND_BELOW_SEC = 1800
_MAX_BATCH_STEPS = 20
_SCROLL_COORDS = {
    "down": (0.5, 0.75, 0.5, 0.25),
    "up": (0.5, 0.25, 0.5, 0.75),
    "right": (0.8, 0.5, 0.2, 0.5),
    "left": (0.2, 0.5, 0.8, 0.5),
}


def _body() -> dict:
    return request.get_json(silent=True) or {}


def _as_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _as_int(val: Any, default: int, *, lo: int = 0, hi: int = 4096) -> int:
    if val is None or val == "":
        return default
    try:
        n = int(float(val))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _as_float(val: Any, default: float, *, lo: float = 0.0, hi: float = 60.0) -> float:
    if val is None or val == "":
        return default
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _parse_rect_param(raw: Any, name: str) -> Optional[Tuple[float, float, float, float]]:
    if raw is None or raw == "":
        return None
    try:
        return parse_norm_rect(raw)
    except ValueError as exc:
        raise AppError(ErrorCode.BAD_REQUEST, f"Invalid {name}: {exc}") from exc


def _resolve_claim_user(user: dict) -> Optional[dict]:
    """Map synthetic static-token user (id=0) to a real active admin row ID."""
    if int(user.get("id") or 0) > 0:
        return user
    try:
        from services.app_db import get_conn

        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT id FROM users "
                "WHERE is_active = 1 AND role IN ('super_admin', 'admin') "
                "ORDER BY CASE role WHEN 'super_admin' THEN 0 ELSE 1 END, id ASC "
                "LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        return {**user, "id": int(row["id"])}
    except Exception:
        return None


def _reservation_info(res: Optional[dict]) -> Optional[dict]:
    if not res:
        return None
    remaining: Optional[int] = None
    with suppress(Exception):
        exp = datetime.fromisoformat(str(res["expires_at"]))
        remaining = max(0, int((exp - datetime.now()).total_seconds()))
    return {
        "username": res.get("username"),
        "expires_at": res.get("expires_at"),
        "remaining_sec": remaining,
    }


def _is_zero_wda_device(udid: str) -> bool:
    try:
        adapter = get_adapter(udid)
        fn = getattr(adapter, "is_zero_wda", None)
        return bool(callable(fn) and fn(udid))
    except Exception:
        return False


def _ensure_ready(udid: str, *, require_wda: bool = True):
    dev = state.get_device(udid)
    if dev is None:
        get_adapter().discover()
        dev = state.get_device(udid)
    if dev is None:
        raise AppError(ErrorCode.NOT_FOUND, f"Device '{udid}' is offline or not connected")

    user = auth_service.current_user()
    if not user:
        raise AppError(ErrorCode.UNAUTHORIZED, "Authentication required")

    claim_user = _resolve_claim_user(user)
    eff_user_id = int(claim_user["id"]) if claim_user else int(user.get("id") or 0)
    res = reservations.get(udid)
    if res is not None and res["user_id"] != user["id"] and res["user_id"] != eff_user_id and not auth_service.is_admin(user):
        raise ReservationError(f"设备已被 {res['username']} 占用")
    if res is None and claim_user is not None:
        with suppress(ReservationError):
            reservations.claim(udid, claim_user, minutes=_AUTO_CLAIM_MINUTES)
    elif res is not None and claim_user is not None:
        owns_res = (res["user_id"] == eff_user_id) or (res.get("username") == user.get("username"))
        info = _reservation_info(res)
        rem = info["remaining_sec"] if info else None
        if owns_res and rem is not None and rem < _AUTO_EXTEND_BELOW_SEC:
            with suppress(ReservationError):
                reservations.claim(udid, claim_user, minutes=_AUTO_CLAIM_MINUTES)

    if not dev.connected and (require_wda or _is_zero_wda_device(udid)):
        get_adapter(udid).connect(udid)
    state.touch(udid)
    return state.get_device(udid) or dev


def _screenshot_prefs(udid: str, source: str = "auto") -> Tuple[bool, bool]:
    dev_obj = state.get_device(udid)
    zero_wda = bool(
        (not dev_obj or not getattr(dev_obj, "local_wda_port", None))
        and esp32_hid_registry.is_configured(udid)
    )
    prefer_stream = source == "stream" or zero_wda
    need_wda = not zero_wda and not (prefer_stream and state.streams.get(udid) is not None)
    return prefer_stream, need_wda


def _normalize_app_id(body: dict) -> str:
    app_id = str(body.get("app") or body.get("bundle_id") or body.get("package") or "").strip()
    if not app_id:
        raise AppError(ErrorCode.BAD_REQUEST, "Missing required field: app (or bundle_id / package)")
    return app_id


def _encode_processed_frame(
    raw: bytes,
    *,
    max_dim: int = 0,
    crop: Optional[Tuple[float, float, float, float]] = None,
    grid: bool = False,
    grid_step: float = 0.1,
    quality: int = 82,
) -> Tuple[bytes, Tuple[int, int], Tuple[int, int]]:
    return process_agent_image(
        raw,
        max_dim=max_dim,
        crop=crop,
        grid=grid,
        grid_step=grid_step,
        quality=quality,
    )


def _build_device_status(dev, *, refresh_hid: bool = False) -> Dict[str, Any]:
    udid = dev.udid
    hid: Dict[str, Any] = {"configured": False, "active_channel": "adb" if dev.platform == "android" else "wda"}
    with suppress(Exception):
        hid = ios_control_service.hid_status(udid, refresh=refresh_hid)
    res = None
    with suppress(Exception):
        res = reservations.get(udid)
    res_info = _reservation_info(res)
    reserved = res is not None

    sess = state.streams.get(udid)
    has_fresh_frame = False
    if sess is not None and hasattr(sess, "latest_jpeg"):
        with suppress(Exception):
            has_fresh_frame = sess.latest_jpeg(max_age=5.0) is not None
    wda_running = bool(getattr(dev, "wda_running", False))
    streaming = bool(getattr(dev, "streaming", False))
    stream_ready = bool(has_fresh_frame or streaming or (dev.platform == "android" and dev.connected) or wda_running)

    if hid.get("configured") and hid.get("active_channel") == "hid":
        sub_touch = hid.get("sub_touch")
        touch_ready = bool(
            hid.get("online")
            and hid.get("ble_connected")
            and hid.get("ble_encrypted", True)
            and (sub_touch is None or sub_touch != 0)
        )
        touch_desc = (
            "触摸可用"
            if touch_ready
            else ("触摸离线(HID板未连接)" if not hid.get("online") else "触摸未就绪(请检查蓝牙/执行自愈)")
        )
    elif dev.platform == "android":
        touch_ready = bool(dev.connected)
        touch_desc = "触摸可用" if touch_ready else "ADB未连接"
    else:
        touch_ready = bool(wda_running and dev.connected)
        touch_desc = "触摸可用(WDA)" if touch_ready else "触摸未就绪(WDA未运行)"

    res_desc = f"占用中({res_info['username']})" if (reserved and res_info) else "未占用"
    stream_desc = "流正常" if stream_ready else "无画面"
    ready = bool(reserved and stream_ready and touch_ready)
    summary = f"{res_desc} · {stream_desc} · {touch_desc}"
    return {
        "reserved": reserved,
        "reservation": res_info,
        "stream_ready": stream_ready,
        "touch_ready": touch_ready,
        "ready": ready,
        "summary": summary,
        "hid": hid,
    }


def _wait_for_stable_frame(
    udid: str,
    *,
    prefer_stream: bool,
    timeout: float = 2.5,
    interval: float = 0.35,
    threshold: float = 0.5,
    pixel_pct_threshold: float = 1.0,
) -> Tuple[bytes, str, bool, float]:
    deadline = time.monotonic() + max(0.2, min(2.5, timeout))
    shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
    prev_raw = shot["bytes"]
    src = str(shot.get("source") or "wda")
    last_diff = 0.0
    while time.monotonic() < deadline:
        time.sleep(max(0.15, min(1.0, interval)))
        cur = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
        cur_raw = cur["bytes"]
        src = str(cur.get("source") or src)
        metrics = image_diff_metrics(
            prev_raw,
            cur_raw,
            threshold=threshold,
            pixel_pct_threshold=pixel_pct_threshold,
            local_pct_threshold=999.0,
        )
        prev_raw = cur_raw
        last_diff = float(metrics["diff_score"])
        if not metrics["changed"]:
            return prev_raw, src, True, last_diff
    return prev_raw, src, False, last_diff


@bp.route("/devices", methods=["GET"])
@api
def agent_list_devices():
    rescan = _as_bool(request.args.get("rescan"), False)
    cached_list = state.list_devices()
    is_cached = bool(cached_list and not rescan)
    devices = cached_list if is_cached else get_adapter().discover()
    enriched = []
    for d in devices:
        item = d.to_dict()
        st = _build_device_status(d, refresh_hid=False)
        item.update({
            "reserved": st["reserved"],
            "reservation": st["reservation"],
            "stream_ready": st["stream_ready"],
            "touch_ready": st["touch_ready"],
            "ready": st["ready"],
            "summary": st["summary"],
            "hid_channel": st["hid"].get("active_channel"),
        })
        enriched.append(item)
    return {"devices": enriched, "cached": is_cached}


@bp.route("/devices/<udid>/screenshot", methods=["GET", "POST"])
def agent_screenshot(udid: str):
    body = _body() if request.method == "POST" else {}
    fmt = str(request.args.get("format") or body.get("format") or "").strip().lower()
    source = str(request.args.get("source") or body.get("source") or "auto").strip().lower()
    max_dim = _as_int(
        request.args.get("max_dim") or request.args.get("compress") or body.get("max_dim") or body.get("compress"),
        0,
        lo=0,
        hi=4096,
    )
    quality = _as_int(request.args.get("quality") or body.get("quality"), 82, lo=30, hi=95)
    grid = _as_bool(request.args.get("grid") if "grid" in request.args else body.get("grid"), False)
    grid_step = _as_float(
        request.args.get("grid_step") if "grid_step" in request.args else body.get("grid_step"),
        0.1,
        lo=0.05,
        hi=0.2,
    )
    crop_raw = request.args.get("crop") if "crop" in request.args else body.get("crop")
    prefer_stream, need_wda = _screenshot_prefs(udid, source)

    if request.method == "POST" or fmt == "json":
        @api
        def _json_shot():
            crop = _parse_rect_param(crop_raw, "crop")
            dev = _ensure_ready(udid, require_wda=need_wda)
            shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
            raw = shot["bytes"]
            shot_source = shot.get("source", "wda")
            out_bytes, out_sz, orig_sz = _encode_processed_frame(
                raw, max_dim=max_dim, crop=crop, grid=grid, grid_step=grid_step, quality=quality
            )
            return {
                "image": to_data_url(out_bytes, "image/jpeg"),
                "source": shot_source,
                "width": dev.screen_width,
                "height": dev.screen_height,
                "image_size": list(out_sz),
                "original_size": list(orig_sz),
                "bytes": len(out_bytes),
                "grid": grid,
                "grid_step": grid_step if grid else None,
                "cropped": crop is not None,
                "platform": dev.platform,
            }

        return _json_shot()

    try:
        crop = _parse_rect_param(crop_raw, "crop")
        dev = _ensure_ready(udid, require_wda=need_wda)
        shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
        raw = shot["bytes"]
        shot_source = shot.get("source", "wda")
        out_bytes, out_sz, orig_sz = _encode_processed_frame(
            raw, max_dim=max_dim, crop=crop, grid=grid, grid_step=grid_step, quality=quality
        )
    except Exception as exc:
        @api
        def _err():
            raise exc

        return _err()

    headers = {
        "Cache-Control": "no-store",
        "X-Device-Platform": dev.platform or "ios",
        "X-Screenshot-Source": shot_source,
        "X-Image-Bytes": str(len(out_bytes)),
    }
    if dev.screen_width and dev.screen_height:
        headers["X-Device-Width"] = str(dev.screen_width)
        headers["X-Device-Height"] = str(dev.screen_height)
    if out_sz[0] and out_sz[1]:
        headers["X-Image-Width"] = str(out_sz[0])
        headers["X-Image-Height"] = str(out_sz[1])
    if orig_sz[0] and orig_sz[1]:
        headers["X-Original-Width"] = str(orig_sz[0])
        headers["X-Original-Height"] = str(orig_sz[1])
    return Response(out_bytes, mimetype="image/jpeg", headers=headers)


@bp.get("/devices/<udid>/status")
@api
def agent_status(udid: str):
    dev = _ensure_ready(udid, require_wda=False)
    refresh = request.args.get("refresh") == "1"
    st = _build_device_status(dev, refresh_hid=refresh)
    return {
        "udid": dev.udid,
        "name": getattr(dev, "marketing", None) or dev.name,
        "platform": dev.platform,
        "os_version": getattr(dev, "os_version", None) or getattr(dev, "ios_version", ""),
        "connected": bool(dev.connected),
        "wda_running": bool(getattr(dev, "wda_running", False)),
        "streaming": bool(getattr(dev, "streaming", False)),
        "screen_provider": getattr(dev, "screen_provider", None),
        "screen_width": dev.screen_width,
        "screen_height": dev.screen_height,
        "orientation": getattr(dev, "orientation", "PORTRAIT"),
        **st,
    }


@bp.get("/devices/<udid>/hid")
@api
def agent_hid_status(udid: str):
    _ensure_ready(udid, require_wda=False)
    return ios_control_service.hid_status(udid, refresh=(request.args.get("refresh") == "1"))


@bp.post("/devices/<udid>/hid/mode")
@api
def agent_hid_mode(udid: str):
    _ensure_ready(udid, require_wda=False)
    body = _body()
    require(body, "mode")
    return ios_control_service.set_hid_mode(udid, str(body["mode"]))


@bp.post("/devices/<udid>/hid/orientation")
@api
def agent_hid_orientation(udid: str):
    _ensure_ready(udid, require_wda=False)
    body = _body()
    require(body, "orientation")
    return ios_control_service.set_hid_orientation(udid, str(body["orientation"]))


@bp.post("/devices/<udid>/hid/heal")
@api
def agent_hid_heal(udid: str):
    _ensure_ready(udid, require_wda=False)
    body = _body()
    kwargs: Dict[str, Any] = {
        "full": _as_bool(body.get("full"), True),
        "refresh_zoom": _as_bool(body.get("refresh_zoom"), True),
        "verify_touch": _as_bool(body.get("verify_touch"), True),
    }
    if body.get("retest_point") is not None:
        kwargs["retest_point"] = body.get("retest_point")
    if body.get("probe_mode") is not None:
        kwargs["probe_mode"] = str(body.get("probe_mode"))
    caller_app = str(body.get("app") or body.get("bundle_id") or "").strip()
    if caller_app:
        kwargs["caller_app"] = caller_app
    return ios_control_service.hid_heal(udid, **kwargs)


@bp.post("/devices/<udid>/hid/unlock")
@api
def agent_hid_unlock(udid: str):
    _ensure_ready(udid, require_wda=False)
    body = _body()
    return ios_control_service.hid_unlock(udid, str(body.get("passcode") or ""))


@bp.post("/devices/<udid>/hid/combo")
@api
def agent_hid_combo(udid: str):
    _ensure_ready(udid, require_wda=False)
    body = _body()
    require(body, "key")
    return ios_control_service.hid_combo(
        udid,
        body.get("modifiers") or [],
        str(body["key"]),
        int(body.get("hold_ms") or 40),
    )


_GUARDED_BATCH_ACTIONS = frozenset({
    "tap",
    "double_tap",
    "doubletap",
    "long_press",
    "longpress",
    "swipe",
    "scroll",
    "tap_text",
})


def _parse_guard_options(
    body: Optional[dict],
    *,
    fallback_body: Optional[dict] = None,
) -> Tuple[bool, Optional[bool], Optional[bool]]:
    src = body if isinstance(body, dict) else {}
    fb = fallback_body if isinstance(fallback_body, dict) else {}
    skip_guard = _as_bool(
        src["skip_guard"] if "skip_guard" in src else fb.get("skip_guard"),
        False,
    )
    allow_raw = (
        src["allow_dismiss_update_popup"]
        if "allow_dismiss_update_popup" in src
        else fb.get("allow_dismiss_update_popup")
    )
    allow_dismiss = None if allow_raw is None else _as_bool(allow_raw, False)
    fc_raw = src["fail_closed"] if "fail_closed" in src else fb.get("fail_closed")
    fail_closed = None if fc_raw is None else _as_bool(fc_raw, False)
    return skip_guard, allow_dismiss, fail_closed


def _public_guard_dict(guard: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in guard.items() if not str(k).startswith("_")}


def _run_action_guard(
    udid: str,
    *,
    prefer_stream: bool,
    stage: str,
    before_raw: Optional[bytes] = None,
    source: str = "unknown",
    skip_guard: bool = False,
    allow_dismiss_update_popup: Optional[bool] = None,
    fail_closed: Optional[bool] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[bytes], str]:
    """Run pre-touch lock-screen & system-popup guard before dispatching a touch/gesture."""
    if skip_guard or touch_recovery_service.get_screen_guard_hook() is None:
        return None, before_raw, source

    raw = before_raw
    shot_source = source
    if raw is None:
        try:
            meta = touch_recovery_service.capture_frame(udid, prefer_stream=prefer_stream)
            raw = meta.get("bytes")
            shot_source = str(meta.get("source") or shot_source)
        except Exception:  # noqa: BLE001
            if not screen_guard.resolve_fail_closed(fail_closed):
                return None, None, shot_source
            raw = None

    guard = touch_recovery_service.run_screen_guard(
        udid,
        raw,
        stage=stage,
        source=shot_source,
        prefer_stream=prefer_stream,
        allow_dismiss_update_popup=allow_dismiss_update_popup,
        fail_closed=fail_closed,
    )
    return guard, raw, shot_source


@bp.post("/devices/<udid>/tap")
@api
def agent_tap(udid: str):
    body = _body()
    source = str(body.get("source") or "auto").strip().lower()
    prefer_stream, _ = _screenshot_prefs(udid, source)
    skip_guard, allow_dismiss, fail_closed = _parse_guard_options(body)
    _ensure_ready(udid, require_wda=not esp32_hid_registry.should_use_hid(udid))
    guard, _, _ = _run_action_guard(
        udid,
        prefer_stream=prefer_stream,
        stage="tap",
        skip_guard=skip_guard,
        allow_dismiss_update_popup=allow_dismiss,
        fail_closed=fail_closed,
    )
    if guard is not None:
        return _public_guard_dict(guard)
    return ios_control_service.tap(udid, body)


def _resolve_tap_norm_xy(dev, body: dict, tap_res: Any) -> Optional[Tuple[float, float]]:
    if isinstance(tap_res, dict) and tap_res.get("nx") is not None and tap_res.get("ny") is not None:
        return (float(tap_res["nx"]), float(tap_res["ny"]))
    if body.get("nx") is not None and body.get("ny") is not None:
        return (float(body["nx"]), float(body["ny"]))
    sw = float(getattr(dev, "screen_width", 0) or 0)
    sh = float(getattr(dev, "screen_height", 0) or 0)
    if sw > 0 and sh > 0 and body.get("x") is not None and body.get("y") is not None:
        return (max(0.0, min(1.0, float(body["x"]) / sw)), max(0.0, min(1.0, float(body["y"]) / sh)))
    return None


def _run_tap_check(
    udid: str,
    dev,
    tap_body: dict,
    *,
    prefer_stream: bool,
    wait_s: float = 0.6,
    threshold: float = 0.6,
    pixel_pct_threshold: float = 1.2,
    local_pct_threshold: float = 3.0,
    max_dim: int = 900,
    quality: int = 82,
    grid: bool = False,
    grid_step: float = 0.1,
    include_image: bool = True,
    crop: Optional[Tuple[float, float, float, float]] = None,
    region: Optional[Tuple[float, float, float, float]] = None,
    before_raw: Optional[bytes] = None,
    auto_recover: bool = True,
    caller_app: Optional[str] = None,
    app_name: Optional[str] = None,
    failure_threshold: Optional[int] = None,
    skip_guard: bool = False,
    allow_dismiss_update_popup: Optional[bool] = None,
    fail_closed: Optional[bool] = None,
) -> Dict[str, Any]:
    shot_source = "wda"
    before_meta: Dict[str, Any] = {"bytes": before_raw, "source": shot_source, "frame_seq": None, "frame_ts": None}
    if before_raw is None:
        before_meta = touch_recovery_service.capture_frame(udid, prefer_stream=prefer_stream)
        before_raw = before_meta["bytes"]
        shot_source = str(before_meta.get("source") or shot_source)

    # Precheck hook (TASK-2 seam): halt before sending tap if screen is locked / blocked
    guard = (
        None
        if skip_guard
        else touch_recovery_service.run_screen_guard(
            udid,
            before_raw,
            stage="tap_check",
            source=shot_source,
            prefer_stream=prefer_stream,
            allow_dismiss_update_popup=allow_dismiss_update_popup,
            fail_closed=fail_closed,
        )
    )
    if guard is not None:
        after_guard_frame = guard.get("_after_frame")
        resp_guard: Dict[str, Any] = {
            **_public_guard_dict(guard),
            "source": str(guard.get("source") or shot_source),
            "grid": grid,
            "grid_step": grid_step if grid else None,
            "cropped": crop is not None,
        }
        img_frame = after_guard_frame or before_raw
        if include_image and img_frame:
            out_bytes, out_sz, orig_sz = _encode_processed_frame(
                img_frame, max_dim=max_dim, crop=crop, grid=grid, grid_step=grid_step, quality=quality
            )
            resp_guard.update({
                "image": to_data_url(out_bytes, "image/jpeg"),
                "image_size": list(out_sz),
                "original_size": list(orig_sz),
                "bytes": len(out_bytes),
            })
        return resp_guard

    tap_res = ios_control_service.tap(udid, tap_body)
    time.sleep(wait_s)
    after_meta = touch_recovery_service.capture_frame(udid, prefer_stream=prefer_stream)
    after_raw = after_meta["bytes"]
    shot_source = str(after_meta.get("source") or shot_source)

    tap_xy = _resolve_tap_norm_xy(dev, tap_body, tap_res)
    metrics = image_diff_metrics(
        before_raw,
        after_raw,
        region=region,
        tap_xy=tap_xy,
        threshold=threshold,
        pixel_pct_threshold=pixel_pct_threshold,
        local_pct_threshold=local_pct_threshold,
    )
    stale, stale_info = touch_recovery_service.is_stream_stale(udid, before_meta, after_meta)

    resp: Dict[str, Any] = {
        "ok": True,
        "status": TouchStatus.OK.value,
        "tap": [round(tap_xy[0], 4), round(tap_xy[1], 4)] if tap_xy else None,
        "result": tap_res,
        "changed": bool(metrics["changed"] and not stale),
        "diff_score": metrics["diff_score"],
        "changed_pct": metrics["changed_pct"],
        "local_changed_pct": metrics["local_changed_pct"],
        "source": shot_source,
        "grid": grid,
        "grid_step": grid_step if grid else None,
        "cropped": crop is not None,
    }

    if stale:
        fg = ios_control_service.get_foreground_app(udid, caller_app=caller_app)
        diag = touch_recovery_service.diagnose_failure(
            udid,
            caller_app=caller_app,
            prefer_stream=prefer_stream,
            stream_already_stale=True,
            stream_stale_info=stale_info,
        )
        touch_recovery_service.write_diagnostic_log(
            udid=udid,
            app=fg,
            diagnosis_status=TouchStatus.STREAM_STALE.value,
            heal_before_retest={"trigger": metrics, "stale_info": stale_info},
            heal_after_retest=None,
            ladder_steps=[],
            recovered_at_step=None,
            final_status=TouchStatus.STREAM_STALE.value,
            needs_human=False,
            manual_action=None,
        )
        resp.update({
            "ok": False,
            "status": TouchStatus.STREAM_STALE.value,
            "foreground": fg,
            "diagnosis": diag,
            "consecutive_unchanged": touch_recovery_service.get_failure_streak(udid),
        })
    elif metrics["changed"]:
        touch_recovery_service.record_tap_outcome(udid, changed=True)
        resp["status"] = TouchStatus.OK.value
        resp["consecutive_unchanged"] = 0
    else:
        streak = touch_recovery_service.record_tap_outcome(udid, changed=False)
        eff_threshold = (
            max(1, int(failure_threshold))
            if failure_threshold is not None
            else touch_recovery_service.failure_threshold
        )
        resp["consecutive_unchanged"] = streak
        if streak < eff_threshold:
            resp["status"] = TouchStatus.UNCHANGED.value
        elif auto_recover:
            rec = touch_recovery_service.recover(
                udid,
                retest_point=tap_xy,
                caller_app=caller_app,
                app_name=app_name,
                prefer_stream=prefer_stream,
                wait_s=min(wait_s, 0.5),
                trigger_metrics=metrics,
            )
            if rec.get("blocked"):
                resp.update({
                    **rec,
                    "source": shot_source,
                    "grid": grid,
                    "grid_step": grid_step if grid else None,
                    "cropped": crop is not None,
                })
            else:
                if rec.get("after_bytes"):
                    after_raw = rec["after_bytes"]
                resp.update({
                    "ok": bool(rec.get("ok")),
                    "status": rec["status"],
                    "consecutive_unchanged": 0 if rec.get("ok") else streak,
                    "recovered": bool(rec.get("ok")),
                    "recovered_at_step": rec.get("recovered_at_step"),
                    "failed_at_step": rec.get("failed_at_step"),
                    "needs_human": bool(rec.get("needs_human", False)),
                    "manual_action": rec.get("manual_action"),
                    "foreground": rec.get("foreground"),
                    "diagnosis": rec.get("diagnosis"),
                    "ladder_steps": rec.get("ladder_steps"),
                })
        else:
            diag = touch_recovery_service.diagnose_failure(
                udid,
                caller_app=caller_app,
                prefer_stream=prefer_stream,
                wait_s=min(wait_s, 0.5),
            )
            if diag.get("blocked"):
                resp.update({**diag["guard"]})
            else:
                touch_recovery_service.write_diagnostic_log(
                    udid=udid,
                    app=diag["foreground"],
                    diagnosis_status=diag["status"],
                    heal_before_retest={"trigger": metrics, "system_probe": diag.get("system_probe")},
                    heal_after_retest=None,
                    ladder_steps=[],
                    recovered_at_step=None,
                    final_status=diag["status"],
                    needs_human=False,
                    manual_action=None,
                )
                resp.update({
                    "ok": False,
                    "status": diag["status"],
                    "foreground": diag["foreground"],
                    "diagnosis": diag,
                })

    if include_image and after_raw:
        out_bytes, out_sz, orig_sz = _encode_processed_frame(
            after_raw, max_dim=max_dim, crop=crop, grid=grid, grid_step=grid_step, quality=quality
        )
        resp.update({
            "image": to_data_url(out_bytes, "image/jpeg"),
            "image_size": list(out_sz),
            "original_size": list(orig_sz),
            "bytes": len(out_bytes),
        })
    return resp


@bp.post("/devices/<udid>/tap_check")
@api
def agent_tap_check(udid: str):
    """Atomic closed-loop tap: before -> tap -> wait -> after -> diff + layered diagnosis & recovery."""
    body = _body()
    source = str(body.get("source") or "auto").strip().lower()
    wait_s = _as_float(body.get("wait"), 0.6, lo=0.1, hi=5.0)
    threshold = _as_float(body.get("threshold"), 0.6, lo=0.0, hi=100.0)
    pixel_pct_threshold = _as_float(body.get("pixel_pct_threshold"), 1.2, lo=0.0, hi=100.0)
    local_pct_threshold = _as_float(body.get("local_pct_threshold"), 3.0, lo=0.0, hi=100.0)
    max_dim = _as_int(body.get("max_dim") if "max_dim" in body else body.get("compress"), 900, lo=0, hi=4096)
    quality = _as_int(body.get("quality"), 82, lo=30, hi=95)
    grid = _as_bool(body.get("grid"), False)
    grid_step = _as_float(body.get("grid_step"), 0.1, lo=0.05, hi=0.2)
    include_image = _as_bool(body.get("include_image"), True)
    crop = _parse_rect_param(body.get("crop"), "crop")
    region = _parse_rect_param(body.get("region"), "region")
    auto_recover = _as_bool(body.get("auto_recover"), True)
    caller_app = str(body.get("app") or body.get("bundle_id") or "").strip() or None
    app_name = str(body.get("app_name") or "").strip() or None
    fail_threshold = (
        _as_int(body.get("failure_threshold"), 2, lo=1, hi=10)
        if body.get("failure_threshold") is not None
        else None
    )

    skip_guard, allow_dismiss, fail_closed = _parse_guard_options(body)
    prefer_stream, need_shot_wda = _screenshot_prefs(udid, source)
    need_tap_wda = not esp32_hid_registry.should_use_hid(udid)
    dev = _ensure_ready(udid, require_wda=(need_shot_wda or need_tap_wda))
    return _run_tap_check(
        udid, dev, body,
        prefer_stream=prefer_stream, wait_s=wait_s,
        threshold=threshold, pixel_pct_threshold=pixel_pct_threshold,
        local_pct_threshold=local_pct_threshold,
        max_dim=max_dim, quality=quality, grid=grid, grid_step=grid_step,
        include_image=include_image, crop=crop, region=region,
        auto_recover=auto_recover, caller_app=caller_app, app_name=app_name,
        failure_threshold=fail_threshold,
        skip_guard=skip_guard,
        allow_dismiss_update_popup=allow_dismiss,
        fail_closed=fail_closed,
    )


@bp.route("/devices/<udid>/ocr", methods=["GET", "POST"])
@api
def agent_ocr(udid: str):
    """Run native Apple Vision OCR and return text elements with normalized 0..1 coords."""
    body = _body() if request.method == "POST" else {}
    source = str(request.args.get("source") or body.get("source") or "auto").strip().lower()
    level = str(request.args.get("level") or body.get("level") or "accurate").strip().lower()
    region_raw = request.args.get("region") if "region" in request.args else body.get("region")
    region = _parse_rect_param(region_raw, "region")
    include_image = _as_bool(
        request.args.get("include_image") if "include_image" in request.args else body.get("include_image"),
        False,
    )
    max_dim = _as_int(request.args.get("max_dim") or body.get("max_dim") or body.get("compress"), 900, lo=0, hi=4096)
    quality = _as_int(request.args.get("quality") or body.get("quality"), 82, lo=30, hi=95)
    grid = _as_bool(request.args.get("grid") if "grid" in request.args else body.get("grid"), False)
    grid_step = _as_float(
        request.args.get("grid_step") if "grid_step" in request.args else body.get("grid_step"),
        0.1,
        lo=0.05,
        hi=0.2,
    )

    prefer_stream, need_wda = _screenshot_prefs(udid, source)
    _ensure_ready(udid, require_wda=need_wda)
    shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
    raw = shot["bytes"]
    shot_source = str(shot.get("source") or "wda")
    result = ocr_service.run_ocr(raw, level=level, region=region)
    resp: Dict[str, Any] = {"ok": True, "source": shot_source, **result}
    if include_image:
        out_bytes, out_sz, orig_sz = _encode_processed_frame(
            raw, max_dim=max_dim, grid=grid, grid_step=grid_step, quality=quality
        )
        resp.update({
            "image": to_data_url(out_bytes, "image/jpeg"),
            "image_size": list(out_sz),
            "original_size": list(orig_sz),
            "bytes": len(out_bytes),
            "grid": grid,
        })
    return resp


@bp.post("/devices/<udid>/find")
@api
def agent_find(udid: str):
    """Locate on-screen text via Apple Vision OCR and optionally tap the best match."""
    body = _body()
    query = str(body.get("query") or body.get("text") or "").strip()
    if not query:
        raise AppError(ErrorCode.BAD_REQUEST, "Missing required field: query (or text)")
    exact = _as_bool(body.get("exact"), False)
    regex = _as_bool(body.get("regex"), False)
    level = str(body.get("level") or "accurate").strip().lower()
    region = _parse_rect_param(body.get("region"), "region")
    source = str(body.get("source") or "auto").strip().lower()
    do_tap = _as_bool(body.get("tap"), False)
    include_image = _as_bool(body.get("include_image"), do_tap)
    offset_x = _as_float(body.get("offset_x"), 0.0, lo=-1.0, hi=1.0)
    offset_y = _as_float(body.get("offset_y"), 0.0, lo=-1.0, hi=1.0)
    auto_icon_offset = _as_bool(body.get("auto_icon_offset"), True)
    max_dim = _as_int(body.get("max_dim") if "max_dim" in body else body.get("compress"), 900, lo=0, hi=4096)
    quality = _as_int(body.get("quality"), 82, lo=30, hi=95)
    grid = _as_bool(body.get("grid"), False)
    grid_step = _as_float(body.get("grid_step"), 0.1, lo=0.05, hi=0.2)

    skip_guard, allow_dismiss, fail_closed = _parse_guard_options(body)
    prefer_stream, need_shot_wda = _screenshot_prefs(udid, source)
    need_tap_wda = do_tap and not esp32_hid_registry.should_use_hid(udid)
    dev = _ensure_ready(udid, require_wda=(need_shot_wda or need_tap_wda))

    shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
    raw = shot["bytes"]
    shot_source = str(shot.get("source") or "wda")

    if do_tap:
        guard, _, _ = _run_action_guard(
            udid,
            prefer_stream=prefer_stream,
            stage="find_tap",
            before_raw=raw,
            source=shot_source,
            skip_guard=skip_guard,
            allow_dismiss_update_popup=allow_dismiss,
            fail_closed=fail_closed,
        )
        if guard is not None:
            after_guard_frame = guard.get("_after_frame")
            pub_guard = _public_guard_dict(guard)
            resp_g: Dict[str, Any] = {
                **pub_guard,
                "source": str(pub_guard.get("source") or shot_source),
                "query": query,
                "found": False,
                "count": 0,
                "best": None,
                "matches": [],
                "tapped": False,
            }
            img_frame = after_guard_frame or raw
            if include_image and img_frame:
                out_bytes, out_sz, orig_sz = _encode_processed_frame(
                    img_frame, max_dim=max_dim, grid=grid, grid_step=grid_step, quality=quality
                )
                resp_g.update({
                    "image": to_data_url(out_bytes, "image/jpeg"),
                    "image_size": list(out_sz),
                    "original_size": list(orig_sz),
                    "bytes": len(out_bytes),
                    "grid": grid,
                })
            return resp_g

    found_res = _find_with_items(raw, query, exact=exact, regex=regex, region=region, level=level)
    resp: Dict[str, Any] = {
        "ok": True,
        "source": shot_source,
        "tapped": False,
        **{k: v for k, v in found_res.items() if k != "items"},
    }

    if found_res["found"] and do_tap:
        best = found_res["best"]
        tap_plan = _resolve_find_tap_point(
            best,
            found_res.get("items"),
            do_tap=True,
            offset_x=offset_x,
            offset_y=offset_y,
            auto_icon_offset=auto_icon_offset,
        )
        resp["tap_adjusted"] = tap_plan["tap_adjusted"]
        resp["tap_offset"] = tap_plan["tap_offset"]
        resp["original_point"] = tap_plan["original_point"]
        resp["tap_point"] = {"nx": tap_plan["nx"], "ny": tap_plan["ny"]}
        tc = _run_tap_check(
            udid, dev, {"nx": tap_plan["nx"], "ny": tap_plan["ny"]},
            prefer_stream=prefer_stream,
            wait_s=_as_float(body.get("wait"), 0.6, lo=0.1, hi=5.0),
            threshold=_as_float(body.get("threshold"), 0.6, lo=0.0, hi=100.0),
            max_dim=max_dim, quality=quality, grid=grid, grid_step=grid_step,
            include_image=include_image, before_raw=raw,
            skip_guard=True,
        )
        resp["tapped"] = not bool(tc.get("blocked"))
        resp["tap_check"] = tc
        if tc.get("blocked"):
            resp.update({
                "ok": False,
                "blocked": True,
                "hard_stop": bool(tc.get("hard_stop", True)),
                "status": tc.get("status"),
                "tap_executed": False,
            })
        if include_image and tc.get("image"):
            resp["image"] = tc["image"]
            resp["image_size"] = tc.get("image_size")
            resp["original_size"] = tc.get("original_size")
            resp["bytes"] = tc.get("bytes")
    elif include_image:
        out_bytes, out_sz, orig_sz = _encode_processed_frame(
            raw, max_dim=max_dim, grid=grid, grid_step=grid_step, quality=quality
        )
        resp.update({
            "image": to_data_url(out_bytes, "image/jpeg"),
            "image_size": list(out_sz),
            "original_size": list(orig_sz),
            "bytes": len(out_bytes),
            "grid": grid,
        })
    return resp


def _attach_text_items(res: Dict[str, Any], raw: bytes, level: str) -> Dict[str, Any]:
    """Attach the full OCR item list to a find_text result so callers can inspect layout."""
    if res.get("items") is not None:
        return res
    try:
        full = ocr_service.run_ocr(raw, level=level)
        res["items"] = full.get("items") or []
    except Exception:
        res["items"] = []
    return res


def _find_with_items(
    raw: bytes,
    query: str,
    *,
    exact: bool,
    regex: bool,
    region: Optional[Tuple[float, float, float, float]],
    level: str,
) -> Dict[str, Any]:
    try:
        res = ocr_service.find_text(
            raw, query, exact=exact, regex=regex, region=region, level=level, include_items=True
        )
    except TypeError:
        # Test doubles and older signatures may not know include_items.
        res = ocr_service.find_text(raw, query, exact=exact, regex=regex, region=region, level=level)
    if res.get("found"):
        return _attach_text_items(res, raw, level)
    return res


def _looks_like_home_icon_label(best: Dict[str, Any], items: list) -> bool:
    """High-confidence home-screen icon-label heuristic (avoids in-app buttons/list rows).

    Requires: short/narrow/small label not near the very top, no other OCR text
    directly above it (where the icon sits), and at least 3 aligned peer labels
    on the same row (themselves short/narrow with clear space above).
    """
    if not best:
        return False
    cx = float(best.get("cx") or 0.0)
    cy = float(best.get("cy") or 0.0)
    w = float(best.get("w") or 1.0)
    h = float(best.get("h") or 1.0)
    if len(str(best.get("text") or "").strip()) > 12:
        return False
    if w > 0.24 or h > 0.045 or cy < 0.14:
        return False
    others = [it for it in (items or []) if it is not best]

    def _blocked_above(cxx: float, cyy: float) -> bool:
        x0, x1 = cxx - 0.06, cxx + 0.06
        y0, y1 = cyy - 0.10, cyy - 0.01
        for it in others:
            icx = float(it.get("cx") or -1.0)
            icy = float(it.get("cy") or -1.0)
            if x0 <= icx <= x1 and y0 <= icy <= y1:
                return True
        return False

    if _blocked_above(cx, cy):
        return False

    def _is_label_shape(it: Dict[str, Any]) -> bool:
        return (
            len(str(it.get("text") or "").strip()) <= 12
            and float(it.get("w") or 1.0) <= 0.24
            and float(it.get("h") or 1.0) <= 0.045
        )

    peers = 0
    for it in others:
        if not _is_label_shape(it):
            continue
        if abs(float(it.get("cy") or -1.0) - cy) < 0.015 and abs(float(it.get("cx") or 0.0) - cx) > 0.04:
            if not _blocked_above(float(it.get("cx") or 0.0), float(it.get("cy") or 0.0)):
                peers += 1
    return peers >= 2


def _resolve_find_tap_point(
    best: Dict[str, Any],
    items: Optional[list],
    *,
    do_tap: bool,
    offset_x: float,
    offset_y: float,
    auto_icon_offset: bool,
) -> Dict[str, Any]:
    """Compute the effective tap point for an OCR text hit, with icon-label auto-shift."""
    cx = float(best.get("cx") or 0.5)
    cy = float(best.get("cy") or 0.5)
    tx, ty = cx, cy
    adjusted = False
    if do_tap:
        if float(offset_x) != 0.0 or float(offset_y) != 0.0:
            tx = cx + float(offset_x)
            ty = cy + float(offset_y)
            adjusted = True
        elif auto_icon_offset and items and _looks_like_home_icon_label(best, items):
            ty = max(0.02, cy - 0.055)
            adjusted = True
    tx = max(0.01, min(0.99, tx))
    ty = max(0.01, min(0.99, ty))
    return {
        "nx": round(tx, 4),
        "ny": round(ty, 4),
        "tap_adjusted": bool(adjusted),
        "tap_offset": {"dx": round(tx - cx, 4), "dy": round(ty - cy, 4)},
        "original_point": {"nx": round(cx, 4), "ny": round(cy, 4)},
    }


def _wait_for_text(
    udid: str,
    query: str,
    *,
    prefer_stream: bool,
    timeout: float = 5.0,
    interval: float = 0.4,
    region: Optional[Tuple[float, float, float, float]] = None,
    exact: bool = False,
    regex: bool = False,
    absent: bool = False,
    level: str = "accurate",
    with_items: bool = False,
) -> Tuple[bool, Optional[Dict[str, Any]], bytes, str, int]:
    deadline = time.monotonic() + max(0.2, min(15.0, timeout))
    attempts = 0
    last_raw = b""
    last_src = "wda"
    last_match: Optional[Dict[str, Any]] = None
    while True:
        shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
        last_raw = shot["bytes"]
        last_src = str(shot.get("source") or last_src)
        attempts += 1
        res = ocr_service.find_text(last_raw, query, exact=exact, regex=regex, region=region, level=level)
        if absent:
            if not res["found"]:
                return True, None, last_raw, last_src, attempts
            last_match = res.get("best")
        else:
            if res["found"]:
                best = res.get("best")
                if with_items and best is not None:
                    _attach_text_items(res, last_raw, level)
                    best = {**best, "_items": res.get("items") or []}
                return True, best, last_raw, last_src, attempts
        if time.monotonic() >= deadline:
            return False, last_match, last_raw, last_src, attempts
        time.sleep(max(0.15, min(2.0, interval)))


def _exec_batch_step(
    udid: str,
    step: dict,
    *,
    prefer_stream: bool,
    baseline_raw: Optional[bytes] = None,
) -> Tuple[dict, Optional[bytes], Optional[str]]:
    action = str(step.get("action") or step.get("cmd") or "").strip().lower().replace("-", "_")
    if not action:
        raise AppError(ErrorCode.BAD_REQUEST, "Batch step missing required field: action")
    state.touch(udid)
    if action == "tap":
        return ios_control_service.tap(udid, step), None, None
    if action in ("double_tap", "doubletap"):
        return ios_control_service.double_tap(udid, step), None, None
    if action in ("long_press", "longpress"):
        return ios_control_service.long_press(udid, step), None, None
    if action == "swipe":
        return ios_control_service.swipe(udid, step), None, None
    if action == "scroll":
        direction = str(step.get("direction") or "down").strip().lower()
        coords = _SCROLL_COORDS.get(direction)
        if not coords:
            raise AppError(ErrorCode.BAD_REQUEST, f"Invalid scroll direction: {direction}")
        return ios_control_service.swipe(
            udid,
            {
                "nx1": coords[0], "ny1": coords[1],
                "nx2": coords[2], "ny2": coords[3],
                "duration": _as_float(step.get("duration"), 0.3, lo=0.05, hi=3.0),
            },
        ), None, None
    if action in ("type", "text"):
        res = ios_control_service.input_text(udid, step)
        if step.get("enter"):
            ios_control_service.key(udid, "enter")
            res["enter"] = True
        return res, None, None
    if action == "key":
        name = str(step.get("name") or step.get("key") or "").strip().lower()
        if not name:
            raise AppError(ErrorCode.BAD_REQUEST, "Batch key step missing name/key")
        if name in _BUTTON_NAMES:
            return ios_control_service.button(udid, name), None, None
        return ios_control_service.key(udid, name), None, None
    if action == "combo":
        key = str(step.get("key") or "").strip()
        if not key:
            raise AppError(ErrorCode.BAD_REQUEST, "Batch combo step missing key")
        mods = step.get("modifiers") or []
        if isinstance(mods, str):
            mods = [m.strip() for m in mods.split(",") if m.strip()]
        return ios_control_service.hid_combo(udid, mods, key, int(step.get("hold_ms") or 40)), None, None
    if action == "sleep":
        secs = _as_float(step.get("seconds") if "seconds" in step else step.get("duration"), 0.3, lo=0.0, hi=10.0)
        time.sleep(secs)
        return {"slept": secs}, None, None
    if action == "wait_stable":
        f_raw, src, stable, diff = _wait_for_stable_frame(
            udid,
            prefer_stream=prefer_stream,
            timeout=_as_float(step.get("timeout"), 2.0, lo=0.2, hi=2.5),
            interval=_as_float(step.get("interval"), 0.35, lo=0.15, hi=1.0),
            threshold=_as_float(step.get("threshold"), 0.5, lo=0.0, hi=100.0),
        )
        return {"stable": stable, "diff_score": diff, "source": src}, f_raw, src
    if action == "wait_text":
        query = str(step.get("text") or step.get("query") or "").strip()
        if not query:
            raise AppError(ErrorCode.BAD_REQUEST, "Batch wait_text step missing text/query")
        region = _parse_rect_param(step.get("region"), "region")
        absent = _as_bool(step.get("absent"), False)
        ok, best, f_raw, src, attempts = _wait_for_text(
            udid, query,
            prefer_stream=prefer_stream,
            timeout=_as_float(step.get("timeout"), 5.0, lo=0.2, hi=15.0),
            interval=_as_float(step.get("interval"), 0.4, lo=0.15, hi=2.0),
            region=region,
            exact=_as_bool(step.get("exact"), False),
            regex=_as_bool(step.get("regex"), False),
            absent=absent,
            level=str(step.get("level") or "accurate"),
        )
        if not ok:
            verb = "disappear" if absent else "appear"
            raise AppError(ErrorCode.TIMEOUT, f"wait_text timed out waiting for '{query}' to {verb}")
        return {"found": not absent, "query": query, "best": best, "attempts": attempts, "source": src}, f_raw, src
    if action == "tap_text":
        query = str(step.get("text") or step.get("query") or "").strip()
        if not query:
            raise AppError(ErrorCode.BAD_REQUEST, "Batch tap_text step missing text/query")
        region = _parse_rect_param(step.get("region"), "region")
        optional = _as_bool(step.get("optional"), False)
        ok, best, f_raw, src, attempts = _wait_for_text(
            udid, query,
            prefer_stream=prefer_stream,
            timeout=_as_float(step.get("timeout"), 1.5, lo=0.2, hi=10.0),
            interval=_as_float(step.get("interval"), 0.4, lo=0.15, hi=2.0),
            region=region,
            exact=_as_bool(step.get("exact"), False),
            regex=_as_bool(step.get("regex"), False),
            level=str(step.get("level") or "accurate"),
            with_items=True,
        )
        if not ok or not best:
            if optional:
                return {"found": False, "skipped": True, "query": query, "attempts": attempts, "source": src}, f_raw, src
            raise AppError(ErrorCode.NOT_FOUND, f"tap_text could not find '{query}'")
        step_skip, step_allow, step_fc = _parse_guard_options(step)
        guard, _, _ = _run_action_guard(
            udid,
            prefer_stream=prefer_stream,
            stage="batch_tap_text",
            before_raw=f_raw,
            source=src,
            skip_guard=step_skip,
            allow_dismiss_update_popup=step_allow,
            fail_closed=step_fc,
        )
        if guard is not None:
            return {"_guard_halt": _public_guard_dict(guard), "query": query, "attempts": attempts}, f_raw, src
        tap_plan = _resolve_find_tap_point(
            best,
            best.get("_items"),
            do_tap=True,
            offset_x=_as_float(step.get("offset_x"), 0.0, lo=-1.0, hi=1.0),
            offset_y=_as_float(step.get("offset_y"), 0.0, lo=-1.0, hi=1.0),
            auto_icon_offset=_as_bool(step.get("auto_icon_offset"), True),
        )
        tap_res = ios_control_service.tap(udid, {"nx": tap_plan["nx"], "ny": tap_plan["ny"]})
        best_pub = {k: v for k, v in best.items() if not str(k).startswith("_")}
        return {
            "found": True,
            "tapped": True,
            "query": query,
            "best": best_pub,
            "tap": tap_res,
            "attempts": attempts,
            "tap_adjusted": tap_plan["tap_adjusted"],
            "tap_offset": tap_plan["tap_offset"],
            "original_point": tap_plan["original_point"],
            "tap_point": {"nx": tap_plan["nx"], "ny": tap_plan["ny"]},
        }, None, src
    if action == "wait_changed":
        region = _parse_rect_param(step.get("region"), "region")
        threshold = _as_float(step.get("threshold"), 0.6, lo=0.0, hi=100.0)
        timeout = _as_float(step.get("timeout"), 5.0, lo=0.2, hi=15.0)
        interval = _as_float(step.get("interval"), 0.35, lo=0.15, hi=2.0)
        base_raw = baseline_raw
        base_src = "wda"
        if base_raw is None:
            b_shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
            base_raw = b_shot["bytes"]
            base_src = str(b_shot.get("source") or base_src)
        deadline = time.monotonic() + timeout
        attempts = 0
        while True:
            cur = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
            cur_raw = cur["bytes"]
            cur_src = str(cur.get("source") or base_src)
            attempts += 1
            metrics = image_diff_metrics(base_raw, cur_raw, region=region, threshold=threshold)
            if metrics["changed"]:
                return {"changed": True, "attempts": attempts, "source": cur_src, **metrics}, cur_raw, cur_src
            if time.monotonic() >= deadline:
                raise AppError(ErrorCode.TIMEOUT, f"wait_changed timed out (diff_score={metrics['diff_score']})")
            time.sleep(interval)
    if action == "heal":
        return ios_control_service.hid_heal(
            udid,
            full=_as_bool(step.get("full"), True),
            refresh_zoom=_as_bool(step.get("refresh_zoom"), True),
            verify_touch=_as_bool(step.get("verify_touch"), True),
            retest_point=step.get("retest_point"),
        ), None, None
    raise AppError(ErrorCode.BAD_REQUEST, f"Unsupported batch action: {action}")


@bp.post("/devices/<udid>/batch")
@api
def agent_batch(udid: str):
    """Execute a multi-step (optionally conditional) action sequence in one HTTP round-trip."""
    body = _body()
    steps = body.get("steps")
    if not isinstance(steps, list) or not steps:
        raise AppError(ErrorCode.BAD_REQUEST, "Missing or empty 'steps' array")
    if len(steps) > _MAX_BATCH_STEPS:
        raise AppError(ErrorCode.BAD_REQUEST, f"Batch exceeds max {_MAX_BATCH_STEPS} steps")

    source = str(body.get("source") or "auto").strip().lower()
    wait_stable = _as_bool(body.get("wait_stable"), False)
    stable_timeout = _as_float(body.get("stable_timeout"), 2.0, lo=0.2, hi=5.0)
    step_delay = _as_float(body.get("step_delay"), 0.35, lo=0.0, hi=3.0)
    stop_on_error = _as_bool(body.get("stop_on_error"), True)
    include_final_image = _as_bool(body.get("include_final_image"), True)
    step_images_mode = str(body.get("step_images") or "none").strip().lower()
    if step_images_mode not in ("none", "failed", "all"):
        raise AppError(ErrorCode.BAD_REQUEST, "Invalid step_images (expected none/failed/all)")
    step_images_max_dim = _as_int(body.get("step_images_max_dim"), 480, lo=64, hi=1600)
    max_dim = _as_int(body.get("max_dim") if "max_dim" in body else body.get("compress"), 900, lo=0, hi=4096)
    quality = _as_int(body.get("quality"), 82, lo=30, hi=95)
    grid = _as_bool(body.get("grid"), False)
    grid_step = _as_float(body.get("grid_step"), 0.1, lo=0.05, hi=0.2)
    crop = _parse_rect_param(body.get("crop"), "crop")

    prefer_stream, need_shot_wda = _screenshot_prefs(udid, source)
    need_action_wda = not esp32_hid_registry.should_use_hid(udid)
    _ensure_ready(udid, require_wda=(need_action_wda or (include_final_image and need_shot_wda)))

    results = []
    all_ok = True
    failed_step: Optional[int] = None
    failed_action: Optional[str] = None
    failed_error: Optional[str] = None
    guard_stop: Optional[Dict[str, Any]] = None
    guard_stop_step: Optional[int] = None
    last_frame_raw: Optional[bytes] = None
    last_source: str = "wda"
    next_baseline_raw: Optional[bytes] = None

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            all_ok = False
            if failed_step is None:
                failed_step, failed_action, failed_error = idx, None, "step must be an object"
            results.append({"index": idx, "action": None, "ok": False, "error": "step must be an object"})
            if stop_on_error:
                break
            continue
        action_name = str(step.get("action") or step.get("cmd") or "").strip().lower().replace("-", "_")
        # If the next step is wait_changed, grab a pre-step baseline so fast transitions are caught.
        pre_raw: Optional[bytes] = None
        if idx + 1 < len(steps) and isinstance(steps[idx + 1], dict):
            next_act = str(steps[idx + 1].get("action") or steps[idx + 1].get("cmd") or "").strip().lower().replace("-", "_")
            if next_act == "wait_changed":
                with suppress(Exception):
                    b_shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
                    pre_raw = b_shot["bytes"]
        t0 = time.monotonic()

        step_skip, step_allow, step_fc = _parse_guard_options(step, fallback_body=body)
        if action_name in _GUARDED_BATCH_ACTIONS and not step_skip:
            guard, g_raw, g_src = _run_action_guard(
                udid,
                prefer_stream=prefer_stream,
                stage=f"batch_{action_name}",
                before_raw=pre_raw,
                source=last_source,
                skip_guard=False,
                allow_dismiss_update_popup=step_allow,
                fail_closed=step_fc,
            )
            if g_raw is not None:
                last_frame_raw = g_raw
                last_source = g_src
                if pre_raw is None:
                    pre_raw = g_raw
            if guard is not None:
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                pub_guard = _public_guard_dict(guard)
                if guard.get("_after_frame"):
                    last_frame_raw = guard["_after_frame"]
                guard_stop = pub_guard
                guard_stop_step = idx
                is_blocked = bool(pub_guard.get("blocked"))
                if is_blocked:
                    all_ok = False
                    msg = str(pub_guard.get("message") or pub_guard.get("report") or pub_guard.get("status") or "blocked")
                    failed_step, failed_action, failed_error = idx, action_name, msg
                    results.append({
                        "index": idx,
                        "action": action_name,
                        "ok": False,
                        "blocked": True,
                        "status": pub_guard.get("status"),
                        "error": msg,
                        "result": pub_guard,
                        "elapsed_ms": elapsed_ms,
                    })
                else:
                    results.append({
                        "index": idx,
                        "action": action_name,
                        "ok": True,
                        "status": pub_guard.get("status"),
                        "result": pub_guard,
                        "elapsed_ms": elapsed_ms,
                    })
                break

        step_exec = step
        if action_name == "tap_text":
            # Propagate batch-level guard options for tap_text post-wait check
            step_exec = {
                **step,
                "skip_guard": step_skip,
                **({"allow_dismiss_update_popup": step_allow} if step_allow is not None else {}),
                **({"fail_closed": step_fc} if step_fc is not None else {}),
            }

        try:
            out, f_raw, f_src = _exec_batch_step(
                udid, step_exec, prefer_stream=prefer_stream, baseline_raw=next_baseline_raw
            )
            if isinstance(out, dict) and "_guard_halt" in out:
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                pub_guard = out["_guard_halt"]
                if f_raw is not None:
                    last_frame_raw = f_raw
                if f_src:
                    last_source = f_src
                guard_stop = pub_guard
                guard_stop_step = idx
                if pub_guard.get("blocked"):
                    all_ok = False
                    msg = str(pub_guard.get("message") or pub_guard.get("report") or pub_guard.get("status") or "blocked")
                    failed_step, failed_action, failed_error = idx, action_name, msg
                    results.append({
                        "index": idx,
                        "action": action_name,
                        "ok": False,
                        "blocked": True,
                        "status": pub_guard.get("status"),
                        "error": msg,
                        "result": pub_guard,
                        "elapsed_ms": elapsed_ms,
                    })
                else:
                    results.append({
                        "index": idx,
                        "action": action_name,
                        "ok": True,
                        "status": pub_guard.get("status"),
                        "result": pub_guard,
                        "elapsed_ms": elapsed_ms,
                    })
                break

            next_baseline_raw = pre_raw
            if f_raw is not None:
                last_frame_raw = f_raw
            if f_src:
                last_source = f_src
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            entry: Dict[str, Any] = {"index": idx, "action": action_name, "ok": True, "result": out, "elapsed_ms": elapsed_ms}
            next_is_cond = False
            if idx + 1 < len(steps) and isinstance(steps[idx + 1], dict):
                na = str(steps[idx + 1].get("action") or steps[idx + 1].get("cmd") or "").strip().lower().replace("-", "_")
                next_is_cond = na in ("wait_text", "wait_changed", "wait_stable")
            if idx < len(steps) - 1 and action_name not in ("sleep", "wait_stable", "wait_text", "wait_changed") and not next_is_cond:
                eff_wait_stable = _as_bool(step.get("wait_stable"), wait_stable)
                eff_step_delay = _as_float(step.get("step_delay"), step_delay, lo=0.0, hi=3.0)
                if eff_wait_stable:
                    s_raw, s_src, stable, diff = _wait_for_stable_frame(
                        udid, prefer_stream=prefer_stream, timeout=stable_timeout
                    )
                    last_frame_raw = s_raw
                    last_source = s_src
                    entry["stable"] = stable
                    entry["diff_score"] = diff
                elif eff_step_delay > 0:
                    time.sleep(eff_step_delay)
            results.append(entry)
        except Exception as exc:  # noqa: BLE001
            all_ok = False
            msg = exc.message if isinstance(exc, AppError) else str(exc)
            if failed_step is None:
                failed_step, failed_action, failed_error = idx, action_name, msg
            results.append({"index": idx, "action": action_name, "ok": False, "error": msg})
            if stop_on_error:
                break

    if step_images_mode != "none":
        for entry in results:
            ok_step = bool(entry.get("ok"))
            if step_images_mode == "failed" and ok_step:
                continue
            with suppress(Exception):
                shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
                raw_img = shot["bytes"]
                if raw_img:
                    img_bytes, img_sz, _orig = _encode_processed_frame(
                        raw_img, max_dim=step_images_max_dim, quality=min(quality, 80)
                    )
                    entry["image"] = to_data_url(img_bytes, "image/jpeg")
                    entry["image_size"] = list(img_sz)

    resp: Dict[str, Any] = {
        "ok": all_ok,
        "executed": len(results),
        "total": len(steps),
        "results": results,
    }
    if guard_stop is not None:
        resp.update({
            "status": guard_stop.get("status"),
            "blocked": bool(guard_stop.get("blocked")),
            "hard_stop": bool(guard_stop.get("hard_stop", False)),
            "stopped_at": guard_stop_step,
            "guard": guard_stop,
        })
        for field in (
            "locked",
            "tap_executed",
            "message",
            "popup",
            "signals",
            "tapped_button",
            "action_taken",
            "report",
            "screenshot",
            "screenshot_path",
            "ocr_text",
        ):
            if field in guard_stop:
                resp[field] = guard_stop[field]
    if not all_ok and failed_step is not None:
        resp.update({
            "failed_step": failed_step,
            "failed_action": failed_action,
            "failed_error": failed_error,
            "stopped_at": failed_step if (stop_on_error or guard_stop is not None) else None,
        })
    if include_final_image:
        if last_frame_raw is None or (results and results[-1].get("action") not in ("wait_stable", "wait_text", "wait_changed")):
            with suppress(Exception):
                shot = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)
                last_frame_raw = shot["bytes"]
                last_source = str(shot.get("source") or last_source)
        if last_frame_raw is not None:
            out_bytes, out_sz, orig_sz = _encode_processed_frame(
                last_frame_raw, max_dim=max_dim, crop=crop, grid=grid, grid_step=grid_step, quality=quality
            )
            resp.update({
                "final_image": to_data_url(out_bytes, "image/jpeg"),
                "image_size": list(out_sz),
                "original_size": list(orig_sz),
                "bytes": len(out_bytes),
                "source": last_source,
                "grid": grid,
                "grid_step": grid_step if grid else None,
                "cropped": crop is not None,
            })
    return resp


@bp.post("/devices/<udid>/doubletap")
@api
def agent_doubletap(udid: str):
    body = _body()
    source = str(body.get("source") or "auto").strip().lower()
    prefer_stream, _ = _screenshot_prefs(udid, source)
    skip_guard, allow_dismiss, fail_closed = _parse_guard_options(body)
    _ensure_ready(udid, require_wda=not esp32_hid_registry.should_use_hid(udid))
    guard, _, _ = _run_action_guard(
        udid,
        prefer_stream=prefer_stream,
        stage="doubletap",
        skip_guard=skip_guard,
        allow_dismiss_update_popup=allow_dismiss,
        fail_closed=fail_closed,
    )
    if guard is not None:
        return _public_guard_dict(guard)
    return ios_control_service.double_tap(udid, body)


@bp.post("/devices/<udid>/longpress")
@api
def agent_longpress(udid: str):
    body = _body()
    source = str(body.get("source") or "auto").strip().lower()
    prefer_stream, _ = _screenshot_prefs(udid, source)
    skip_guard, allow_dismiss, fail_closed = _parse_guard_options(body)
    _ensure_ready(udid, require_wda=not esp32_hid_registry.should_use_hid(udid))
    guard, _, _ = _run_action_guard(
        udid,
        prefer_stream=prefer_stream,
        stage="longpress",
        skip_guard=skip_guard,
        allow_dismiss_update_popup=allow_dismiss,
        fail_closed=fail_closed,
    )
    if guard is not None:
        return _public_guard_dict(guard)
    return ios_control_service.long_press(udid, body)


@bp.post("/devices/<udid>/swipe")
@api
def agent_swipe(udid: str):
    body = _body()
    source = str(body.get("source") or "auto").strip().lower()
    prefer_stream, _ = _screenshot_prefs(udid, source)
    skip_guard, allow_dismiss, fail_closed = _parse_guard_options(body)
    _ensure_ready(udid, require_wda=not esp32_hid_registry.should_use_hid(udid))
    guard, _, _ = _run_action_guard(
        udid,
        prefer_stream=prefer_stream,
        stage="swipe",
        skip_guard=skip_guard,
        allow_dismiss_update_popup=allow_dismiss,
        fail_closed=fail_closed,
    )
    if guard is not None:
        return _public_guard_dict(guard)
    return ios_control_service.swipe(udid, body)


def _ocr_probe_match(image_bytes: bytes, text: str) -> Optional[bool]:
    probe = "".join(str(text).split())[:6]
    if not probe:
        return None
    try:
        res = ocr_service.find_text(image_bytes, probe, level="accurate")
        return bool(res.get("found"))
    except Exception:
        return None


@bp.post("/devices/<udid>/text")
@api
def agent_text(udid: str):
    _ensure_ready(udid, require_wda=not esp32_hid_registry.should_use_hid(udid))
    body = _body()
    text = str(body.get("text") or "")
    raw_method = str(body.get("method") or "keystroke").strip().lower()
    is_auto = raw_method == "auto"
    eff_method = "paste" if is_auto else raw_method
    verify_default = raw_method in ("paste", "auto")
    verify = _as_bool(body.get("verify"), verify_default)
    paste_delay = _as_float(body.get("paste_delay"), 0.65, lo=0.1, hi=3.0)
    verify_wait = _as_float(body.get("verify_wait"), 0.5, lo=0.1, hi=3.0)
    source = str(body.get("source") or "auto").strip().lower()
    prefer_stream, _ = _screenshot_prefs(udid, source)

    before_raw: Optional[bytes] = None
    if verify:
        with suppress(Exception):
            before_raw = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)["bytes"]

    send_body = {**body, "method": eff_method, "paste_delay": paste_delay}
    res = dict(ios_control_service.input_text(udid, send_body))

    sent_zero = bool(text) and res.get("sent") == 0

    verify_ran = False
    if verify and before_raw is not None:
        verify_ran = True
        attempts = 1 if eff_method == "paste" else 0
        changed = False
        diff_score = 0.0
        changed_pct = 0.0
        local_changed_pct: Optional[float] = None
        after_raw: Optional[bytes] = None

        def _check_once() -> None:
            nonlocal changed, diff_score, changed_pct, local_changed_pct, after_raw
            time.sleep(verify_wait)
            with suppress(Exception):
                after_raw = ios_control_service.screenshot(udid, as_base64=False, prefer_stream=prefer_stream)["bytes"]
                # Sensitive thresholds tuned for text input; local diff stays enabled.
                m = image_diff_metrics(
                    before_raw, after_raw,
                    tap_xy=(0.5, 0.5),
                    threshold=0.15,
                    pixel_pct_threshold=0.25,
                    local_pct_threshold=0.8,
                )
                changed = bool(m["changed"])
                diff_score = float(m["diff_score"])
                changed_pct = float(m["changed_pct"])
                local_changed_pct = m["local_changed_pct"]

        _check_once()

        if eff_method == "paste" and not changed:
            attempts = 2
            time.sleep(0.6)
            with suppress(Exception):
                ios_control_service.key(udid, "paste")
            _check_once()

        ocr_matched: Optional[bool] = None
        if after_raw is not None and (changed or eff_method == "paste"):
            ocr_matched = _ocr_probe_match(after_raw, text)

        fallback_used: Optional[str] = None
        if is_auto and not changed and not ocr_matched and text and not text.isascii():
            with suppress(Exception):
                fb_res = ios_control_service.input_text(udid, {**body, "method": "keystroke"})
                res["fallback_result"] = fb_res
                fallback_used = "pinyin"
                _check_once()
                if after_raw is not None:
                    ocr_matched = _ocr_probe_match(after_raw, text)

        res.update({
            "verified": bool(changed or ocr_matched),
            "changed": changed,
            "diff_score": diff_score,
            "changed_pct": changed_pct,
            "local_changed_pct": local_changed_pct,
            "ocr_matched": ocr_matched,
        })
        if eff_method == "paste":
            res["paste_verified"] = bool(changed or ocr_matched)
            res["paste_attempts"] = attempts
        if fallback_used:
            res["fallback_used"] = fallback_used

    # Never report success when nothing verifiably reached the device input field.
    if sent_zero:
        res.update({
            "ok": False,
            "verified": False,
            "status": "type_failed",
            "reason": "HID 固件报告发送字符数为 0，字未进入输入框，请确认蓝牙连接与输入焦点",
        })
    elif verify_ran and not res.get("verified"):
        res.update({
            "ok": False,
            "verified": False,
            "status": "paste_unverified" if eff_method == "paste" else "input_unverified",
            "reason": "输入前后画面无变化，字未进入输入框，请确认焦点/剪贴板同步",
        })

    if body.get("enter"):
        ios_control_service.key(udid, "enter")
        res["enter"] = True
    return res


_BUTTON_NAMES = {
    "home", "back", "recent", "appswitch", "lock", "unlock",
    "power", "wake", "sleep", "rotate", "volumeup", "volumedown", "menu",
}


@bp.post("/devices/<udid>/key")
@api
def agent_key(udid: str):
    _ensure_ready(udid, require_wda=not esp32_hid_registry.should_use_hid(udid))
    body = _body()
    name = str(body.get("name") or body.get("key") or "").strip().lower()
    if not name:
        raise AppError(ErrorCode.BAD_REQUEST, "Missing required field: name")
    if name in _BUTTON_NAMES:
        return ios_control_service.button(udid, name)
    return ios_control_service.key(udid, name)


@bp.get("/devices/<udid>/apps")
@api
def agent_apps(udid: str):
    _ensure_ready(udid)
    system = (request.args.get("system") or "").strip().lower() in ("1", "true", "yes")
    return IOSAppService.list_apps(udid, system=system)


@bp.post("/devices/<udid>/open_app")
@api
def agent_open_app(udid: str):
    body = _body()
    need_wda = not (_is_zero_wda_device(udid) or esp32_hid_registry.is_configured(udid))
    _ensure_ready(udid, require_wda=need_wda)
    return ios_control_service.launch_app(
        udid,
        _normalize_app_id(body),
        kill_existing=_as_bool(body.get("kill_existing"), False),
        app_name=str(body.get("app_name") or body.get("name") or "").strip() or None,
    )


@bp.post("/devices/<udid>/close_app")
@api
def agent_close_app(udid: str):
    body = _body()
    need_wda = not (_is_zero_wda_device(udid) or esp32_hid_registry.is_configured(udid))
    _ensure_ready(udid, require_wda=need_wda)
    return ios_control_service.terminate_app(udid, _normalize_app_id(body))


@bp.get("/devices/<udid>/touch/diagnostics")
@api
def agent_touch_diagnostics(udid: str):
    """Read-only query for recent structured touch failure diagnostics."""
    user = auth_service.current_user()
    if not user:
        raise AppError(ErrorCode.UNAUTHORIZED, "Authentication required")
    limit = _as_int(request.args.get("limit"), 50, lo=1, hi=500)
    records = touch_recovery_service.read_diagnostics(udid, limit=limit)
    return {
        "udid": udid,
        "count": len(records),
        "consecutive_unchanged": touch_recovery_service.get_failure_streak(udid),
        "records": records,
    }


@bp.post("/devices/<udid>/touch/recover")
@api
def agent_touch_recover(udid: str):
    """Run layered touch diagnosis and the 3-step automatic recovery ladder."""
    _ensure_ready(udid, require_wda=False)
    body = _body()
    source = str(body.get("source") or "auto").strip().lower()
    prefer_stream, _ = _screenshot_prefs(udid, source)
    caller_app = str(body.get("app") or body.get("bundle_id") or "").strip() or None
    app_name = str(body.get("app_name") or "").strip() or None
    retest_point = body.get("retest_point")
    if retest_point is None and body.get("nx") is not None and body.get("ny") is not None:
        retest_point = (body.get("nx"), body.get("ny"))
    wait_s = _as_float(body.get("wait"), 0.45, lo=0.05, hi=5.0)
    settle_s = _as_float(body.get("settle"), 0.8, lo=0.0, hi=10.0)
    res = touch_recovery_service.recover(
        udid,
        retest_point=retest_point,
        caller_app=caller_app,
        app_name=app_name,
        prefer_stream=prefer_stream,
        wait_s=wait_s,
        settle_s=settle_s,
    )
    return {k: v for k, v in res.items() if k != "after_bytes"}
