"""Which screen path to use. HEVC is only offered on iOS 27+.

AN userspace RSD tunnel exists from iOS 17.4, and the display service shows up
once a developer image is mounted. Starting it is a different question: on
iOS 18.6.2, ``startmediastream`` returns code 9021, "Remote control requires
iOS 27.0 or later on this device." Anything older stays on WDA MJPEG.
"""

from __future__ import annotations

from typing import Optional

_HEVC_MIN = (27, 0, 0)


def parse_ios_version(text: str) -> tuple[int, int, int]:
    parts: list[int] = []
    for raw in (text or "").split("."):
        digits = ""
        for ch in raw:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def hevc_supported_ios(version: str) -> bool:
    return parse_ios_version(version) >= _HEVC_MIN


def resolve_screen_provider(
    requested: Optional[str],
    ios_version: str,
    default: str = "mjpeg",
    *,
    avfoundation_enabled: bool = False,
    zero_wda: bool = False,
) -> str:
    """Map a client request onto ``hevc`` / ``avfoundation`` / ``mjpeg`` / ``screenshot``.

    In ``zero_wda`` mode with AVFoundation enabled, always prefer
    ``avfoundation`` regardless of iOS version (no WDA/DDI/go-ios needed).
    """
    if zero_wda and avfoundation_enabled:
        return "avfoundation"
    name = (requested or default or "mjpeg").strip().lower()
    fallback_below_27 = "avfoundation" if avfoundation_enabled else "mjpeg"
    if name == "auto":
        name = "hevc" if hevc_supported_ios(ios_version) else fallback_below_27
    elif name == "hevc" and not hevc_supported_ios(ios_version):
        name = fallback_below_27
    elif name == "avfoundation" and not avfoundation_enabled:
        name = "mjpeg"
    if name not in ("hevc", "avfoundation", "mjpeg", "screenshot"):
        name = "mjpeg"
    return name
