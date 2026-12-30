"""Ship encoded HEVC access units to the browser. No JPEG, no re-encode.

The Socket.IO payload matches the WebCodecs path: one ``stream:hevc-config``
(codec string + base64 hvcC) and then ``stream:hevc`` frames whose ``packet``
bytes are ``frame_access_unit`` output.
"""

from __future__ import annotations

import base64
import io
import threading
import time
from contextlib import suppress
from typing import Callable, Optional

from ios.screen_transport.base import BaseScreenTransport
from services.stream_bridge import _emit_safe
from utils.logging_setup import get_logger

_log = get_logger(__name__)


class EncodedStreamSession:
    def __init__(
        self,
        udid: str,
        transport: BaseScreenTransport,
        on_unhealthy: Optional[Callable[[str], None]] = None,
    ):
        self.udid = udid
        self.transport = transport
        self.on_unhealthy = on_unhealthy
        self.provider_name = getattr(transport, "name", "hevc")
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._frames = 0
        self._frame_seq = 0
        self._frame_lock = threading.Lock()
        self._codec: str = ""
        self._description: Optional[bytes] = None
        self._gop: list[bytes] = []
        self._latest_ts: float = 0.0
        self._frame_size: tuple[int, int] = (0, 0)

    @property
    def frame_seq(self) -> int:
        with self._frame_lock:
            return self._frame_seq

    @property
    def frame_size(self) -> tuple[int, int]:
        with self._frame_lock:
            return self._frame_size

    def _update_frame_size(self, w: int, h: int) -> None:
        if w <= 0 or h <= 0:
            return
        with self._frame_lock:
            self._frame_size = (int(w), int(h))
        try:
            from services.runtime_state import state

            dev = state.get_device(self.udid)
            if dev:
                orient = "LANDSCAPE" if w > h else "PORTRAIT"
                if dev.screen_width != w or dev.screen_height != h or dev.orientation != orient:
                    dev.screen_width, dev.screen_height = int(w), int(h)
                    dev.orientation = orient
        except Exception:  # noqa: BLE001 — best-effort geometry sync
            pass

    def _probe_frame_size(self, codec: str, description: bytes, key_au: bytes) -> None:
        try:
            import av

            codec_name = (
                "hevc"
                if any(k in (codec or "").lower() for k in ("hev", "hvc", "265"))
                else "h264"
            )
            ctx = av.CodecContext.create(codec_name, "r")
            ctx.extradata = description
            frame = None
            for f in ctx.decode(av.Packet(key_au)):
                frame = f
                break
            if frame is None:
                for f in ctx.decode(None):
                    frame = f
                    break
            if frame is not None:
                self._update_frame_size(frame.width, frame.height)
        except Exception as exc:  # noqa: BLE001 — never disrupt video stream
            _log.debug("frame size probe skipped for %s: %s", self.udid[:8], exc)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.transport.start()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"hevc-bridge-{self.udid[:8]}", daemon=True
        )
        self._thread.start()
        _emit_safe(
            "stream:started",
            {
                "udid": self.udid,
                "provider": self.provider_name,
                "hid_touch": bool(getattr(self.transport, "supports_hid_touch", lambda: False)()),
            },
            self.udid,
        )

    def _run(self) -> None:
        misses = 0
        last_config: Optional[tuple[str, bytes]] = None
        need_size_probe = False
        while not self._stop.is_set():
            packet = self.transport.read_packet()
            if self._stop.is_set():
                break
            if packet is None:
                misses += 1
                if misses >= 30 or not self.transport.health():
                    _log.warning("hevc stream %s unhealthy, stopping", self.udid[:8])
                    # Close the tunnel before recovery. ``_on_unhealthy`` also
                    # releases, and a second ``stop`` on the transport is safe.
                    self.release()
                    _emit_safe(
                        "stream:error",
                        {
                            "udid": self.udid,
                            "code": "SCREEN_PROVIDER_FAILED",
                            "message": "HEVC transport stopped delivering frames",
                        },
                        self.udid,
                    )
                    if self.on_unhealthy:
                        self.on_unhealthy(self.udid)
                    break
                continue
            misses = 0
            if (
                packet.codec_string
                and packet.description
                and (packet.codec_string, packet.description) != last_config
            ):
                _emit_safe(
                    "stream:hevc-config",
                    {
                        "udid": self.udid,
                        "codec": packet.codec_string,
                        "description": base64.b64encode(packet.description).decode("ascii"),
                    },
                    self.udid,
                )
                last_config = (packet.codec_string, packet.description)
                need_size_probe = True
            if last_config is None:
                continue
            if len(packet.data) > 5:
                au = packet.data[5:]
                with self._frame_lock:
                    if packet.codec:
                        self._codec = packet.codec
                    if packet.description:
                        self._description = packet.description
                    if packet.keyframe:
                        self._gop = [au]
                    elif self._gop and len(self._gop) < 120:
                        self._gop.append(au)
                    self._latest_ts = time.monotonic()
                    self._frame_seq += 1
                if need_size_probe and packet.keyframe and packet.description:
                    need_size_probe = False
                    self._probe_frame_size(packet.codec, packet.description, au)
            self._frames += 1
            _emit_safe(
                "stream:hevc",
                {"udid": self.udid, "packet": packet.data},
                self.udid,
            )

    def request_keyframe(self) -> None:
        with suppress(Exception):
            self.transport.request_keyframe()

    def release(self) -> None:
        """Close the device tunnel without joining this session thread.

        The unhealthy path runs on this thread. Joining it here would deadlock.
        ``stop`` still joins when a different thread asks the session to end.
        """
        self._stop.set()
        with suppress(Exception):
            self.transport.stop()

    def stop(self) -> None:
        self.release()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)

    def latest_frame_info(self, max_age: float = 5.0) -> Optional[tuple[bytes, int, float]]:
        """Decode the latest cached GOP frame and return ``(jpeg, frame_seq, ts)``."""
        with self._frame_lock:
            codec = self._codec
            description = self._description
            gop = list(self._gop)
            ts = self._latest_ts
            seq = self._frame_seq
        if not gop or not description or (time.monotonic() - ts) > max_age:
            return None
        try:
            import av  # lazy import so non-video tests stay lightweight

            codec_name = (
                "hevc"
                if any(k in codec.lower() for k in ("hev", "hvc", "265"))
                else "h264"
            )
            ctx = av.CodecContext.create(codec_name, "r")
            ctx.extradata = description
            last_frame = None
            for au in gop:
                for frame in ctx.decode(av.Packet(au)):
                    last_frame = frame
            for frame in ctx.decode(None):
                last_frame = frame
            if last_frame is None:
                return None
            self._update_frame_size(last_frame.width, last_frame.height)
            img = last_frame.to_image()
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85)
            return (buf.getvalue(), seq, ts)
        except Exception as exc:  # noqa: BLE001 — fallback best-effort
            _log.debug("latest_jpeg decode failed for %s: %s", self.udid[:8], exc)
            return None

    def latest_jpeg(self, max_age: float = 5.0) -> Optional[bytes]:
        """Decode the latest cached GOP frame to JPEG bytes (best-effort)."""
        info = self.latest_frame_info(max_age=max_age)
        return info[0] if info is not None else None

    def status(self) -> dict:
        alive = self._thread is not None and self._thread.is_alive()
        return {
            "udid": self.udid,
            "running": alive,
            "provider": self.provider_name,
            "frames": self._frames,
            "healthy": self.transport.health() if alive else False,
        }
