"""QR code helper business logic: album push, iOS pasteboard/Safari/Shortcut, URL open."""

from __future__ import annotations

import io
import os
import re
import secrets
import socket
import tempfile
import threading
import time
from typing import Optional
from urllib.parse import quote, urlsplit, urlunsplit

from PIL import Image, UnidentifiedImageError

from services import get_adapter
from services.runtime_state import state
from utils.app_errors import AppError, ErrorCode
from utils.logging_setup import get_logger

_log = get_logger(__name__)

_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_DEFAULT_TTL_SEC = 300
_MAX_STORED_ITEMS = 64
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_BLOCKED_SCHEMES = {"file", "javascript", "data"}
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

_store_lock = threading.Lock()
_token_store: dict[str, tuple[bytes, float]] = {}


def _prune_expired(now: float) -> None:
    expired = [tok for tok, (_data, exp) in _token_store.items() if exp <= now]
    for tok in expired:
        _token_store.pop(tok, None)


def store_public_image(png_bytes: bytes, ttl_sec: int = _DEFAULT_TTL_SEC) -> str:
    """Store a temporary PNG image in memory under an unguessable hex token."""
    now = time.monotonic()
    with _store_lock:
        _prune_expired(now)
        while len(_token_store) >= _MAX_STORED_ITEMS:
            oldest = min(_token_store.items(), key=lambda item: item[1][1])[0]
            _token_store.pop(oldest, None)
        token = secrets.token_hex(16)
        _token_store[token] = (png_bytes, now + max(1, int(ttl_sec)))
        return token


def get_public_image(token: str) -> Optional[bytes]:
    """Retrieve a temporary public PNG by token if valid and unexpired."""
    if not _TOKEN_RE.fullmatch(token or ""):
        return None
    now = time.monotonic()
    with _store_lock:
        entry = _token_store.get(token)
        if entry is None:
            return None
        data, expires_at = entry
        if expires_at <= now:
            _token_store.pop(token, None)
            return None
        return data


def clear_public_images() -> None:
    """Clear stored public QR images (primarily for test isolation)."""
    with _store_lock:
        _token_store.clear()


def normalize_qr_image(raw: bytes) -> bytes:
    """Validate an uploaded image buffer and normalize it to PNG bytes."""
    if not raw:
        raise AppError(ErrorCode.BAD_REQUEST, "image file is empty")
    if len(raw) > _MAX_IMAGE_BYTES:
        raise AppError(ErrorCode.BAD_REQUEST, "image file exceeds 10 MB limit")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                converted = img.convert("RGBA")
            elif img.mode != "RGB":
                converted = img.convert("RGB")
            else:
                converted = img
            out = io.BytesIO()
            converted.save(out, format="PNG")
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise AppError(ErrorCode.BAD_REQUEST, f"invalid image file: {exc}") from exc


def validate_open_url(url: str) -> str:
    """Validate an external or app-scheme URL safe to open on a device."""
    clean = (url or "").strip()
    if not clean:
        raise AppError(ErrorCode.BAD_REQUEST, "url is required")
    if len(clean) > 4096 or any(ch in clean for ch in ("\r", "\n", "\x00")):
        raise AppError(ErrorCode.BAD_REQUEST, "invalid url")
    if not _URL_SCHEME_RE.match(clean):
        raise AppError(ErrorCode.BAD_REQUEST, "url must include a valid scheme (e.g. https://)")
    scheme = clean.split(":", 1)[0].lower()
    if scheme in _BLOCKED_SCHEMES:
        raise AppError(ErrorCode.BAD_REQUEST, f"url scheme '{scheme}' is not allowed")
    return clean


def _detect_lan_ipv4() -> Optional[str]:
    """Best-effort host LAN IPv4 discovery without sending packets."""
    for target in (("192.0.2.1", 80), ("8.8.8.8", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and ip != "0.0.0.0":
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    return None


def resolve_public_base_url(request_host_url: str, override: str = "") -> str:
    """Resolve a phone-reachable base URL (rewriting loopback hosts to host LAN IP)."""
    if (override or "").strip():
        return override.strip().rstrip("/")
    parsed = urlsplit((request_host_url or "").strip())
    host = (parsed.hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        lan_ip = _detect_lan_ipv4()
        if lan_ip:
            netloc = f"{lan_ip}:{parsed.port}" if parsed.port else lan_ip
            return urlunsplit((parsed.scheme or "http", netloc, parsed.path.rstrip("/"), "", "")).rstrip("/")
    return (request_host_url or "").strip().rstrip("/")


class QrService:
    @staticmethod
    def _require_device(udid: str):
        dev = state.get_device(udid)
        if not dev:
            raise AppError(ErrorCode.NO_IOS_DEVICE, f"Device {udid} not found")
        return dev

    def push_album(
        self,
        udid: str,
        raw_image: bytes,
        *,
        public_base_url: str,
        ios_mode: str = "safari",
        shortcut_name: str = "SaveQR",
        filename: str = "",
    ) -> dict:
        png_bytes = normalize_qr_image(raw_image)
        dev = self._require_device(udid)
        platform = (getattr(dev, "platform", "ios") or "ios").lower()

        if platform == "android":
            safe_name = f"qr_{int(time.time() * 1000)}.png"
            fd, tmp_path = tempfile.mkstemp(prefix="umh_qr_", suffix=".png")
            os.close(fd)
            try:
                with open(tmp_path, "wb") as fh:
                    fh.write(png_bytes)
                adapter = get_adapter(udid)
                if hasattr(adapter, "push_gallery_image"):
                    res = adapter.push_gallery_image(udid, tmp_path, safe_name)
                else:
                    dst = f"/sdcard/Pictures/UniMobileHub/{safe_name}"
                    res = adapter.file_push(udid, tmp_path, dst)
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return {
                "platform": "android",
                "mode": "album",
                "pushed": True,
                "dst_path": res.get("dst_path", f"/sdcard/Pictures/UniMobileHub/{safe_name}"),
                "gallery_scanned": bool(res.get("gallery_scanned", False)),
            }

        mode = (ios_mode or "safari").strip().lower()
        if mode not in ("safari", "shortcut", "clipboard"):
            raise AppError(
                ErrorCode.BAD_REQUEST,
                f"unknown ios_mode '{ios_mode}' (safari/shortcut/clipboard)",
            )
        ctrl = get_adapter().controller(udid)
        if mode == "clipboard":
            ctrl.set_pasteboard_image(png_bytes)
            return {
                "platform": "ios",
                "mode": "clipboard",
                "pushed": True,
            }

        token = store_public_image(png_bytes)
        base = (public_base_url or "").rstrip("/")
        png_url = f"{base}/api/qr/public/{token}.png"
        page_url = f"{base}/api/qr/public/{token}"
        if mode == "shortcut":
            sname = (shortcut_name or "SaveQR").strip()[:80] or "SaveQR"
            target_url = (
                f"shortcuts://run-shortcut?name={quote(sname, safe='')}"
                f"&input=text&text={quote(png_url, safe='')}"
            )
            ctrl.open_url(target_url)
            return {
                "platform": "ios",
                "mode": "shortcut",
                "pushed": True,
                "shortcut_name": sname,
                "image_url": png_url,
                "page_url": page_url,
                "ttl_seconds": _DEFAULT_TTL_SEC,
            }

        ctrl.open_url(page_url)
        return {
            "platform": "ios",
            "mode": "safari",
            "pushed": True,
            "image_url": png_url,
            "page_url": page_url,
            "ttl_seconds": _DEFAULT_TTL_SEC,
        }

    def clipboard_image(self, udid: str, raw_image: bytes) -> dict:
        png_bytes = normalize_qr_image(raw_image)
        dev = self._require_device(udid)
        platform = (getattr(dev, "platform", "ios") or "ios").lower()
        if platform == "android":
            raise AppError(
                ErrorCode.BAD_REQUEST,
                "Image clipboard is only supported on iOS; use push-album on Android",
            )
        get_adapter().controller(udid).set_pasteboard_image(png_bytes)
        return {"platform": "ios", "mode": "clipboard", "pushed": True}

    def open_url(self, udid: str, url: str) -> dict:
        clean_url = validate_open_url(url)
        self._require_device(udid)
        get_adapter().controller(udid).open_url(clean_url)
        return {"url": clean_url, "opened": True}


qr_service = QrService()
