"""macOS AVFoundation / CoreMediaIO 60 FPS H.264 screen transport for iOS < 27.

When an older iPhone (e.g. iOS 15) is plugged into a Mac over USB, CoreMediaIO
exposes Apple's native QuickTime hardware screen capture stream at 60 FPS.
A lightweight Swift helper (``UMHCapture.app``) captures those frames via
``AVCaptureSession``, encodes them with ``VTCompressionSession`` (VideoToolbox
hardware H.264), and streams AVCC access units over a token-authenticated
local TCP socket. Control (tap/swipe/text) stays on WDA HTTP.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import plistlib
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
from contextlib import suppress
from queue import Empty, Full, Queue
from pathlib import Path
from typing import Callable, Optional

from ios.screen_transport.base import BaseScreenTransport, EncodedPacket
from utils.app_errors import AppError, ErrorCode
from utils.logging_setup import get_logger

_log = get_logger(__name__)

_READY_TIMEOUT = 15.0
_QUEUE_MAX = 45
_BUNDLE_ID = "com.unimobilehub.avfcapture"
_APP_NAME = "UMHCapture"
_SWIFT_SOURCE = Path(__file__).with_name("macos_avf_capture.swift")
_BUILD_LOCK = threading.Lock()

MSG_CONFIG = 0x01
MSG_KEY = 0x02
MSG_DELTA = 0x03
MSG_KEY_RESET = 0x04
MSG_ERROR = 0xFF


def _default_helper_root() -> Path:
    env_dir = os.environ.get("IOS_AVF_HELPER_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "share" / "uni-mobile-hub"


def _prebuilt_binary_exists(helper_dir: Optional[str] = None) -> bool:
    root = Path(helper_dir) if helper_dir else _default_helper_root()
    return (root / f"{_APP_NAME}.app" / "Contents" / "MacOS" / _APP_NAME).is_file()


def avfoundation_api_available(helper_dir: Optional[str] = None) -> bool:
    """True on macOS when swiftc or a prebuilt UMHCapture.app is present."""
    if sys.platform != "darwin":
        return False
    if os.path.exists("/usr/bin/swiftc") or shutil.which("swiftc") is not None:
        return True
    return _prebuilt_binary_exists(helper_dir)


def frame_avcc_access_unit(avcc: bytes, *, key: bool, reset: bool = False) -> bytes:
    """Wrap an AVCC access unit in the browser WebCodecs packet format.

    Matches :func:`ios.screen_transport.framing.frame_access_unit`:

        [uint32 BE length][uint8 type][AVCC length-prefixed NALs]
    """
    if key and reset:
        type_byte = 2
    elif key:
        type_byte = 0
    else:
        type_byte = 1
    return (len(avcc) + 1).to_bytes(4, "big") + bytes((type_byte,)) + avcc


def _render_info_plist() -> bytes:
    payload = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleExecutable": _APP_NAME,
        "CFBundleIdentifier": _BUNDLE_ID,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": _APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "LSUIElement": True,
        "NSCameraUsageDescription": (
            "uni-mobile-hub uses macOS AVFoundation to stream connected iOS screens at 60 FPS."
        ),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML)


def ensure_avf_helper_app(helper_dir: Optional[str] = None) -> Path:
    """Compile and codesign ``UMHCapture.app`` once, preserving TCC Camera grants."""
    if sys.platform != "darwin":
        raise AppError(
            ErrorCode.SCREEN_PROVIDER_FAILED,
            "AVFoundation capture is only supported on macOS",
        )
    if not _SWIFT_SOURCE.is_file():
        raise AppError(
            ErrorCode.SCREEN_PROVIDER_FAILED,
            f"Missing Swift capture source: {_SWIFT_SOURCE}",
        )

    root = Path(helper_dir) if helper_dir else _default_helper_root()
    app_dir = root / f"{_APP_NAME}.app"
    contents_dir = app_dir / "Contents"
    macos_dir = contents_dir / "MacOS"
    binary_path = macos_dir / _APP_NAME
    plist_path = contents_dir / "Info.plist"
    stamp_path = root / f"{_APP_NAME}.app.sha256"
    legacy_stamp = contents_dir / ".sha256"

    plist_bytes = _render_info_plist()
    swift_bytes = _SWIFT_SOURCE.read_bytes()
    digest = hashlib.sha256(swift_bytes + b"\0" + plist_bytes).hexdigest()

    with _BUILD_LOCK:
        if binary_path.is_file() and stamp_path.is_file():
            with suppress(OSError):
                if stamp_path.read_text(encoding="utf-8").strip() == digest:
                    return app_dir

        swiftc = "/usr/bin/swiftc" if os.path.exists("/usr/bin/swiftc") else shutil.which("swiftc")
        if not swiftc:
            raise AppError(
                ErrorCode.SCREEN_PROVIDER_FAILED,
                "swiftc is required to build UMHCapture.app on macOS",
            )

        macos_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            legacy_stamp.unlink()
        plist_path.write_bytes(plist_bytes)

        tmp_bin = macos_dir / f".{_APP_NAME}.tmp"
        compile_res = subprocess.run(
            [
                swiftc,
                "-O",
                "-parse-as-library",
                str(_SWIFT_SOURCE),
                "-o",
                str(tmp_bin),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if compile_res.returncode != 0:
            with suppress(OSError):
                tmp_bin.unlink()
            raise AppError(
                ErrorCode.SCREEN_PROVIDER_FAILED,
                f"Failed to compile UMHCapture.app: {(compile_res.stderr or compile_res.stdout).strip()[-400:]}",
            )
        os.replace(tmp_bin, binary_path)
        os.chmod(binary_path, 0o755)

        sign_res = subprocess.run(
            ["/usr/bin/codesign", "--force", "--sign", "-", "--identifier", _BUNDLE_ID, str(app_dir)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if sign_res.returncode != 0:
            raise AppError(
                ErrorCode.SCREEN_PROVIDER_FAILED,
                f"Failed to codesign UMHCapture.app: {(sign_res.stderr or sign_res.stdout).strip()[-300:]}",
            )
        stamp_path.write_text(digest + "\n", encoding="utf-8")
        return app_dir


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError("AVFoundation helper disconnected")
        buf.extend(chunk)
    return bytes(buf)


def _recv_line(sock: socket.socket, max_bytes: int = 256) -> str:
    buf = bytearray()
    while len(buf) < max_bytes:
        b = sock.recv(1)
        if not b:
            raise EOFError("AVFoundation helper disconnected before handshake")
        if b == b"\n":
            return buf.decode("utf-8", errors="replace").strip()
        buf.extend(b)
    raise ValueError("Handshake token too long")


class AvFoundationTransport(BaseScreenTransport):
    """Stream 60 FPS VideoToolbox H.264 from a USB-connected iOS device on macOS."""

    name = "avfoundation"

    def __init__(
        self,
        udid: str,
        device_name: str,
        *,
        fps: int = 60,
        bitrate: int = 4_000_000,
        exclude_names: Optional[list[str]] = None,
        helper_dir: Optional[str] = None,
        _launch_fn: Optional[Callable[[int, str], None]] = None,
    ):
        self.udid = udid
        self.device_name = device_name or udid
        self.fps = max(1, min(120, int(fps)))
        self.bitrate = max(200_000, int(bitrate))
        self.exclude_names = [n for n in (exclude_names or []) if n and n.strip()]
        self._helper_dir = helper_dir
        self._launch_fn = _launch_fn

        self._queue: Queue[EncodedPacket] = Queue(maxsize=_QUEUE_MAX)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._server_sock: Optional[socket.socket] = None
        self._client_sock: Optional[socket.socket] = None
        self._sock_lock = threading.Lock()
        self._error: Optional[BaseException] = None
        self._healthy = False
        self._codec_string: Optional[str] = None
        self._description: Optional[bytes] = None
        self._want_key = False

    def supports_hid_touch(self) -> bool:
        """AVFoundation streams video only; touch/swipe stays on WDA HTTP."""
        return False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if self._launch_fn is None and not avfoundation_api_available(self._helper_dir):
            raise AppError(
                ErrorCode.SCREEN_PROVIDER_FAILED,
                "AVFoundation transport is unavailable on this host",
            )

        app_path: Optional[Path] = None
        if self._launch_fn is None:
            app_path = ensure_avf_helper_app(self._helper_dir)

        self._stop.clear()
        self._ready.clear()
        self._error = None
        self._healthy = False
        self._codec_string = None
        self._description = None
        self._want_key = False

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(_READY_TIMEOUT)
        port = int(server.getsockname()[1])
        token = secrets.token_hex(16)
        self._server_sock = server

        self._thread = threading.Thread(
            target=self._reader_main,
            args=(server, token),
            name=f"avf-{self.udid[:8]}",
            daemon=True,
        )
        self._thread.start()

        try:
            if self._launch_fn is not None:
                self._launch_fn(port, token)
            else:
                assert app_path is not None
                cmd = [
                    "/usr/bin/open",
                    "-g",
                    "-j",
                    "-n",
                    "-a",
                    str(app_path),
                    "--args",
                    "--name",
                    self.device_name,
                    "--port",
                    str(port),
                    "--token",
                    token,
                    "--fps",
                    str(self.fps),
                    "--bitrate",
                    str(self.bitrate),
                    "--parent-pid",
                    str(os.getpid()),
                ]
                for other_name in self.exclude_names:
                    cmd.extend(["--exclude-name", other_name])
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
                if res.returncode != 0:
                    raise AppError(
                        ErrorCode.SCREEN_PROVIDER_FAILED,
                        f"Failed to launch UMHCapture.app: {(res.stderr or res.stdout).strip()[-240:]}",
                    )
        except Exception:
            self.stop()
            raise

        if not self._ready.wait(_READY_TIMEOUT):
            self.stop()
            raise AppError(
                ErrorCode.SCREEN_PROVIDER_FAILED,
                "AVFoundation stream did not produce an H.264 keyframe in time",
            )
        if self._error is not None:
            err = self._error
            self.stop()
            raise AppError(
                ErrorCode.SCREEN_PROVIDER_FAILED,
                f"AVFoundation stream failed: {err}",
            ) from err

    def stop(self) -> None:
        self._stop.set()
        self._healthy = False
        with self._sock_lock:
            client = self._client_sock
            self._client_sock = None
            server = self._server_sock
            self._server_sock = None
        if client is not None:
            with suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                client.close()
        if server is not None:
            with suppress(OSError):
                server.close()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._thread = None

    def read_packet(self) -> Optional[EncodedPacket]:
        if self._stop.is_set() and self._queue.empty():
            return None
        try:
            return self._queue.get(timeout=0.5)
        except Empty:
            return None

    def health(self) -> bool:
        alive = self._thread is not None and self._thread.is_alive()
        return bool(self._healthy and alive and not self._stop.is_set())

    def request_keyframe(self) -> None:
        with self._sock_lock:
            client = self._client_sock
            if client is None:
                return
            with suppress(OSError):
                client.sendall(b"K")

    def _enqueue(self, packet: EncodedPacket) -> None:
        if self._want_key and packet.keyframe and not packet.reset and self._description:
            raw_avcc = packet.data[5:]
            packet = EncodedPacket(
                codec=packet.codec,
                keyframe=True,
                data=frame_avcc_access_unit(raw_avcc, key=True, reset=True),
                codec_string=packet.codec_string,
                description=packet.description,
                reset=True,
            )
            self._want_key = False
        try:
            self._queue.put_nowait(packet)
            return
        except Full:
            pass
        if not packet.keyframe:
            self._want_key = True
            self.request_keyframe()
            return
        with suppress(Empty):
            self._queue.get_nowait()
        self._want_key = True
        self.request_keyframe()
        with suppress(Full):
            self._queue.put_nowait(packet)

    def _fail(self, exc: BaseException) -> None:
        self._error = exc
        self._healthy = False
        self._ready.set()

    def _reader_main(self, server: socket.socket, token: str) -> None:
        client: Optional[socket.socket] = None
        try:
            client, _ = server.accept()
            with self._sock_lock:
                self._client_sock = client
                self._server_sock = None
            with suppress(OSError):
                server.close()

            client.settimeout(5.0)
            received_token = _recv_line(client)
            if not hmac.compare_digest(received_token, token):
                raise RuntimeError("Invalid capture helper handshake token")

            client.settimeout(2.0)
            while not self._stop.is_set():
                try:
                    header = _recv_exact(client, 5)
                except TimeoutError:
                    continue
                msg_type, length = struct.unpack("!BI", header)
                if length > 16 * 1024 * 1024:
                    raise RuntimeError(f"Oversized AVFoundation packet: {length} bytes")
                payload = _recv_exact(client, length) if length else b""

                if msg_type == MSG_ERROR:
                    msg = payload.decode("utf-8", errors="replace").strip() or "Capture error"
                    raise RuntimeError(msg)

                if msg_type == MSG_CONFIG:
                    if len(payload) < 3:
                        raise RuntimeError("Malformed AVFoundation config packet")
                    codec_len = struct.unpack("!H", payload[:2])[0]
                    if 2 + codec_len >= len(payload):
                        raise RuntimeError("Malformed AVFoundation avcC payload")
                    self._codec_string = payload[2 : 2 + codec_len].decode("ascii", errors="replace")
                    self._description = payload[2 + codec_len :]
                    continue

                if msg_type in (MSG_KEY, MSG_DELTA, MSG_KEY_RESET):
                    if not self._codec_string or not self._description:
                        continue
                    is_key = msg_type != MSG_DELTA
                    is_reset = msg_type == MSG_KEY_RESET
                    framed = frame_avcc_access_unit(payload, key=is_key, reset=is_reset)
                    packet = EncodedPacket(
                        codec="h264",
                        keyframe=is_key,
                        data=framed,
                        codec_string=self._codec_string,
                        description=self._description,
                        reset=is_reset,
                    )
                    self._enqueue(packet)
                    if is_key and not self._ready.is_set():
                        self._healthy = True
                        self._ready.set()
        except Exception as exc:  # noqa: BLE001 — surfaced via start()/health
            if not self._stop.is_set():
                _log.warning("avfoundation transport %s ended: %s", self.udid[:8], exc)
                self._fail(exc)
        finally:
            self._healthy = False
            self._ready.set()
            with self._sock_lock:
                if self._client_sock is client:
                    self._client_sock = None
                if self._server_sock is server:
                    self._server_sock = None
            if client is not None:
                with suppress(OSError):
                    client.close()
            with suppress(OSError):
                server.close()
