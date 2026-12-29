"""Coordinate mapping: display(px) → device(px) with letterbox + scaling."""

import pytest

from ios.device_models import IOSDevice
from services.ios_control_service import IOSControlService
from services.request_validators import map_display_to_device
from services.runtime_state import state
from utils.app_errors import AppError


def test_exact_same_size_identity():
    x, y = map_display_to_device(100, 200, 390, 844, 390, 844)
    assert (x, y) == (100, 200)


def test_uniform_scale_no_letterbox():
    # Display is exactly half the device, same aspect → no bars.
    x, y = map_display_to_device(50, 100, 195, 422, 390, 844)
    assert (x, y) == (100, 200)


def test_letterbox_horizontal_bars():
    # Device 390x844 (tall) shown in a 390x844-ratio... use a wider display box
    # so there are left/right bars; a click on the left bar clamps to x=0.
    # display 800x844, device 390x844 → scale=1 (height-bound), content_w=390,
    # offset_x=(800-390)/2=205. Click at display x=205 → device x≈0.
    x, y = map_display_to_device(205, 100, 800, 844, 390, 844)
    assert x == 0
    assert 0 <= y <= 844


def test_click_in_bar_clamps_in_range():
    x, y = map_display_to_device(0, 0, 800, 844, 390, 844)
    assert 0 <= x < 390
    assert 0 <= y < 844


def test_center_maps_to_center():
    x, y = map_display_to_device(195, 422, 390, 844, 390, 844)
    assert abs(x - 195) <= 1
    assert abs(y - 422) <= 1


def test_zero_dimension_raises():
    with pytest.raises(AppError):
        map_display_to_device(10, 10, 0, 844, 390, 844)


def test_resolve_point_refreshes_stale_portrait_and_square_geometry():
    class _StubCtrl:
        def __init__(self, size):
            self.size = size
            self.calls = 0

        def get_window_size(self):
            self.calls += 1
            return self.size

    svc = IOSControlService()
    IOSControlService._last_geom_refresh.clear()
    try:
        # 1. Stale portrait cached size (768x1024) while video frame is 4:3 landscape
        dev = state.upsert_device(
            IOSDevice(udid="ipad-1", name="iPad", screen_width=768, screen_height=1024, orientation="PORTRAIT")
        )
        ctrl = _StubCtrl((1024, 768))
        tx, ty = svc._resolve_point(
            "ipad-1",
            ctrl,
            {
                "x": 400,
                "y": 300,
                "display_width": 800,
                "display_height": 600,
                "video_width": 1440,
                "video_height": 1080,
            },
            "x",
            "y",
        )
        assert ctrl.calls == 1
        assert (dev.screen_width, dev.screen_height) == (1024, 768)
        assert (tx, ty) == (512, 384)

        # 2. Stale square cached size (1024x1024) must also refresh to 1024x768
        dev.screen_width, dev.screen_height = 1024, 1024
        ctrl2 = _StubCtrl((1024, 768))
        tx2, ty2 = svc._resolve_point(
            "ipad-1",
            ctrl2,
            {"x": 400, "y": 540, "display_width": 800, "display_height": 600},
            "x",
            "y",
        )
        assert ctrl2.calls == 1
        assert (dev.screen_width, dev.screen_height) == (1024, 768)
        assert (tx2, ty2) == (512, 691)

        # 3. Matching landscape size inside a narrow tall split pane must NOT refresh
        ctrl3 = _StubCtrl((768, 1024))
        # display 400x700 with 4:3 content (1024x768): scale = 400/1024 = 0.390625,
        # content = 400x300, offset_y = 200 -> center is at display (200, 350)
        tx3, ty3 = svc._resolve_point(
            "ipad-1",
            ctrl3,
            {
                "x": 200,
                "y": 350,
                "display_width": 400,
                "display_height": 700,
                "video_width": 1440,
                "video_height": 1080,
            },
            "x",
            "y",
        )
        assert ctrl3.calls == 0
        assert (tx3, ty3) == (512, 384)
    finally:
        state.devices.clear()
        IOSControlService._last_geom_refresh.clear()
