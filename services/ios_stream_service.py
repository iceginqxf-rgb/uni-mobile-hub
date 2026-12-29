"""Stream orchestration: choose provider, start/stop, fallback + self-heal.

If a provider dies mid-stream (e.g. WDA's MJPEG socket drops during heavy
input), the session thread reports it via ``on_unhealthy``. We then auto-recover
by restarting the stream on the **screenshot** provider (no long-lived socket,
so it survives input bursts), bounded by ``IOS_STREAM_MAX_RECOVERY`` so a truly
dead device can't spin forever. A user-initiated stop cancels recovery; a
user-initiated start resets the budget.
"""

from __future__ import annotations

import threading
import time
from contextlib import suppress
from typing import Optional

from ios.screen_transport.policy import resolve_screen_provider
from services import get_adapter
from services.encoded_stream import EncodedStreamSession
from services.runtime_state import state
from services.stream_bridge import StreamSession
from utils.app_errors import AppError, ErrorCode
from utils.logging_setup import get_logger

_log = get_logger(__name__)


class IOSStreamService:
    def __init__(self, config: dict):
        self.config = config
        self.max_fps = int(config.get("IOS_STREAM_MAX_FPS", 15))
        self.max_recovery = int(config.get("IOS_STREAM_MAX_RECOVERY", 3))
        self._lock = threading.Lock()
        self._recovery_count: dict[str, int] = {}
        self._stream_params: dict[str, dict] = {}
        self._no_recover: set[str] = set()  # udids the user explicitly stopped

    def _avfoundation_enabled(self) -> bool:
        if str(self.config.get("IOS_ENABLE_AVFOUNDATION", "0")) != "1":
            return False
        try:
            from ios.screen_transport.avfoundation_macos import avfoundation_api_available

            return avfoundation_api_available()
        except ImportError:
            return False

    def _is_zero_wda(self, udid: str) -> bool:
        if str(self.config.get("IOS_ZERO_WDA", "0")) != "1":
            return False
        from ios.esp32_hid import esp32_hid_registry

        return esp32_hid_registry.is_configured(udid)

    def choose_provider(self, udid: str, provider: Optional[str]) -> str:
        dev = state.get_device(udid)
        if dev and getattr(dev, "platform", "ios") != "ios":
            return (provider or str(self.config.get("ANDROID_SCREEN_PROVIDER", "scrcpy"))).lower()
        version = dev.ios_version if dev else ""
        return resolve_screen_provider(
            provider,
            version,
            default=str(self.config.get("IOS_SCREEN_PROVIDER", "mjpeg")),
            avfoundation_enabled=self._avfoundation_enabled(),
            zero_wda=self._is_zero_wda(udid),
        )

    @staticmethod
    def _clamp_fps(fps: Optional[int]) -> Optional[int]:
        if fps is None:
            return None
        try:
            return max(1, min(30, int(fps)))
        except (TypeError, ValueError):
            return None

    def start_stream(
        self,
        udid: str,
        provider: Optional[str] = None,
        fps: Optional[int] = None,
        _recovery: bool = False,
    ) -> dict:
        adapter = get_adapter()
        zero_wda = self._is_zero_wda(udid)
        if zero_wda:
            dev = state.get_device(udid)
            if not dev or not dev.connected:
                adapter.connect(udid)
        elif not adapter.check_wda(udid):
            _log.info("stream %s: WDA not answering — re-establishing before stream", udid)
            try:
                adapter.connect(udid)
            except AppError as exc:
                _log.warning("stream %s: re-establish failed (%s)", udid, exc.code)
        self._stop_session(udid)  # clean restart (does NOT cancel recovery)
        provider_name = self.choose_provider(udid, provider)
        fps = self._clamp_fps(fps)
        session_fps = fps or self.max_fps
        with self._lock:
            self._stream_params[udid] = {"fps": fps, "provider": provider_name}
            if not _recovery:
                # A user/initial start clears the recovery budget + stop flag.
                self._recovery_count.pop(udid, None)
                self._no_recover.discard(udid)
        try:
            if provider_name in ("hevc", "avfoundation"):
                transport = (
                    adapter.make_screen_transport(udid, provider="avfoundation")
                    if provider_name == "avfoundation"
                    else adapter.make_screen_transport(udid)
                )
                session = EncodedStreamSession(
                    udid, transport, on_unhealthy=self._on_unhealthy
                )
            else:
                sp = adapter.make_screen_provider(udid, provider_name, fps=fps)
                session = StreamSession(
                    udid, sp, max_fps=session_fps, on_unhealthy=self._on_unhealthy
                )
            session.start()
        except AppError as exc:
            # Only fall back to the screenshot provider for a *real* MJPEG
            # failure (WDA is up but its MJPEG server/forward isn't usable).
            # If the device isn't connected (no WDA / no forward port), the
            # screenshot path can't work either — re-raise so the client gets
            # a clean WDA_NOT_RUNNING instead of a httpx InvalidURL crash.
            non_recoverable = {ErrorCode.WDA_NOT_RUNNING, ErrorCode.DEVICE_DISCONNECTED}
            if zero_wda:
                raise
            if provider_name in ("hevc", "avfoundation") and exc.code not in non_recoverable:
                # Native HEVC/AVFoundation is optional. Control stays on WDA;
                # picture falls back to the existing MJPEG provider in this same start.
                _log.warning("%s transport failed (%s); falling back to MJPEG", provider_name.upper(), exc.code)
                return self.start_stream(udid, provider="mjpeg", fps=fps, _recovery=_recovery)
            if provider_name not in ("screenshot",) and exc.code not in non_recoverable:
                _log.warning("Stream provider %s failed (%s); falling back to screenshot", provider_name, exc.code)
                sp = adapter.fallback_provider(udid, fps=fps)
                session = StreamSession(
                    udid, sp, max_fps=session_fps, on_unhealthy=self._on_unhealthy,
                )
                session.start()
            else:
                raise
        state.streams[udid] = session
        dev = state.get_device(udid)
        if dev:
            dev.streaming = True
            dev.screen_provider = session.provider_name
        if not zero_wda and provider_name == "avfoundation" and hasattr(adapter, "reconnect_wda_after_usb_switch"):
            try:
                adapter.reconnect_wda_after_usb_switch(udid)
            except AppError as exc:
                _log.warning("stream %s: post-avfoundation WDA re-attach failed (%s)", udid, exc.code)
        return session.status()

    def _on_unhealthy(self, udid: str) -> None:
        # Called from the dying stream thread. Close the device resource here:
        # popping the session alone leaves an HEVC tunnel (and its camera lock)
        # running until process exit. ``release`` does not join this thread.
        # Restarting stays on another thread because ``start_stream`` joins the
        # session thread and would deadlock if called from it.
        session = state.streams.pop(udid, None)
        kind = getattr(session, "provider_name", "") if session else ""
        if session is not None:
            with suppress(Exception):
                session.release()
        dev = state.get_device(udid)
        if dev:
            dev.streaming = False
        threading.Thread(
            target=self._recover, args=(udid, kind), name=f"recover-{udid}", daemon=True
        ).start()

    def _recover(self, udid: str, kind: str = "") -> None:
        with self._lock:
            if udid in self._no_recover:
                return  # user stopped it; don't resurrect
            n = self._recovery_count.get(udid, 0)
            if n >= self.max_recovery:
                _log.warning("stream %s: auto-recovery exhausted after %d tries", udid, n)
                return
            self._recovery_count[udid] = n + 1
            params = self._stream_params.get(udid) or {}
            fps = params.get("fps")
            if not kind:
                kind = params.get("provider") or ""
        time.sleep(1.0)  # let the failed provider/socket fully tear down
        dev = state.get_device(udid)
        zero_wda = self._is_zero_wda(udid)
        if not dev or not dev.connected or (not zero_wda and getattr(dev, "platform", "ios") == "ios" and not dev.local_wda_port):
            _log.info("stream %s: device gone, skipping recovery", udid)
            return
        if udid in self._no_recover:
            return
        try:
            # Zero-WDA recovers directly on AVFoundation; otherwise native
            # encoded transports drop to MJPEG, then screenshot polling.
            nxt = "avfoundation" if zero_wda else ("mjpeg" if kind in ("hevc", "avfoundation") else "screenshot")
            _log.info("stream %s: auto-recovering via %s (attempt %d/%d)",
                      udid, nxt, n + 1, self.max_recovery)
            self.start_stream(udid, provider=nxt, fps=fps, _recovery=True)
        except AppError as exc:
            _log.warning("stream %s: recovery attempt failed (%s)", udid, exc.code)

    @staticmethod
    def _stop_session(udid: str) -> None:
        """Stop the running session (internal; does not touch recovery state)."""
        session = state.streams.pop(udid, None)
        if session:
            session.stop()
        dev = state.get_device(udid)
        if dev:
            dev.streaming = False

    def stop_stream(self, udid: str) -> None:
        """User-initiated stop: cancel any pending/future auto-recovery too."""
        with self._lock:
            self._no_recover.add(udid)
            self._recovery_count.pop(udid, None)
        self._stop_session(udid)

    @staticmethod
    def get_status(udid: str) -> dict:
        session = state.streams.get(udid)
        if not session:
            return {"udid": udid, "running": False, "provider": None, "frames": 0}
        return session.status()

    @staticmethod
    def request_keyframe(udid: str) -> None:
        session = state.streams.get(udid)
        req = getattr(session, "request_keyframe", None)
        if req:
            req()

    def fallback_provider(self, udid: str) -> dict:
        """Force-switch a running stream to the screenshot fallback."""
        return self.start_stream(udid, provider="screenshot")
