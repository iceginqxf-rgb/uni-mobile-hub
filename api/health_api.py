"""Health + environment check endpoint."""

from __future__ import annotations

import platform
import sys

from flask import Blueprint

from api import api
from services import get_adapter

bp = Blueprint("health", __name__, url_prefix="/api")


def _hevc_available() -> bool:
    try:
        from ios.screen_transport.hevc_rsd import hevc_api_available

        return hevc_api_available()
    except ImportError:
        return False


def _avfoundation_available() -> bool:
    try:
        from ios.screen_transport.avfoundation_macos import avfoundation_api_available

        return avfoundation_api_available()
    except ImportError:
        return False


@bp.get("/health")
@api
def health():
    adapter = get_adapter()
    cfg = getattr(adapter, "config", {}) or {}
    hevc_enabled = str(cfg.get("IOS_ENABLE_HEVC", "0")) == "1"
    avf_enabled = str(cfg.get("IOS_ENABLE_AVFOUNDATION", "0")) == "1"
    return {
        "status": "ok",
        "platform": "ios",
        "host_os": platform.system(),
        "python": sys.version.split()[0],
        "pymobiledevice3_available": adapter.is_backend_available(),
        "webrtc_enabled": bool(getattr(adapter, "webrtc", None) and adapter.webrtc.enabled),
        "hevc_available": hevc_enabled and _hevc_available(),
        "avfoundation_available": avf_enabled and _avfoundation_available(),
        "zero_wda": str(cfg.get("IOS_ZERO_WDA", "0")) == "1",
    }
