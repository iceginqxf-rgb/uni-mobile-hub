"""Unit and integration tests for QR helper service, API routes, and auth gate."""

from __future__ import annotations

import io
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import Flask
from PIL import Image

from android.adb_client import AdbClient
from android.device_models import AndroidDevice
from api.qr_api import bp as qr_bp
from app import _install_auth_gate
from ios.device_models import IOSDevice
from services import qr_service as qr_mod
from services.adapter_registry import AdapterRegistry
from services.runtime_state import state


def _make_png_bytes(color=(12, 180, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _clean_state():
    state.devices.clear()
    state.controllers.clear()
    state.streams.clear()
    qr_mod.clear_public_images()
    yield
    state.devices.clear()
    state.controllers.clear()
    state.streams.clear()
    qr_mod.clear_public_images()


def test_push_album_android_normalizes_and_triggers_mediastore(monkeypatch):
    pushed: list[tuple[str, str, str]] = []
    shell_cmds: list[str] = []

    class _FakeAdb(AdbClient):
        def __init__(self):
            super().__init__(adb_bin="adb")

        def shell(self, serial, cmd, timeout=15):
            shell_cmds.append(cmd)
            return ""

        def push_file(self, serial, local_path, dst_path):
            with open(local_path, "rb") as fh:
                data = fh.read()
            assert data.startswith(b"\x89PNG\r\n\x1a\n")
            pushed.append((serial, local_path, dst_path))

    class _FakeAndroidAdapter:
        source_id = "android"
        platform = "android"

        def __init__(self):
            self.adb = _FakeAdb()

        def push_gallery_image(self, udid, local_path, filename):
            dst = self.adb.push_to_gallery(udid, local_path, filename)
            return {"dst_path": dst, "pushed": True, "gallery_scanned": True}

    reg = AdapterRegistry({})
    reg.register(_FakeAndroidAdapter(), "android")
    state.upsert_device(AndroidDevice(udid="and-1", name="Redmi", connected=True))
    monkeypatch.setattr(qr_mod, "get_adapter", lambda udid=None: reg.adapter_for(udid) if udid else reg)

    app = Flask(__name__)
    app.register_blueprint(qr_bp)
    client = app.test_client()

    # Upload JPEG bytes to verify Pillow normalizes to PNG
    jpg_buf = io.BytesIO()
    Image.new("RGB", (32, 32), (255, 0, 0)).save(jpg_buf, format="JPEG")
    resp = client.post(
        "/api/devices/and-1/qr/push-album",
        data={"file": (io.BytesIO(jpg_buf.getvalue()), "sample.jpg")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert body["data"]["platform"] == "android"
    assert body["data"]["pushed"] is True
    assert body["data"]["gallery_scanned"] is True
    assert body["data"]["dst_path"].startswith("/sdcard/Pictures/UniMobileHub/qr_")
    assert len(pushed) == 1
    assert any("mkdir -p /sdcard/Pictures/UniMobileHub" in c for c in shell_cmds)
    assert any("content call --uri content://media/external/file --method scan_file" in c for c in shell_cmds)
    assert any("am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE" in c for c in shell_cmds)


def test_push_album_ios_safari_shortcut_and_clipboard(monkeypatch):
    opened_urls: list[str] = []
    pasteboard_images: list[bytes] = []

    class _FakeWda:
        def open_url(self, url):
            opened_urls.append(url)

        def set_pasteboard_image(self, png_bytes):
            pasteboard_images.append(png_bytes)

    class _FakeRegistry:
        def controller(self, udid):
            assert udid == "ios-1"
            return _FakeWda()

    state.upsert_device(IOSDevice(udid="ios-1", name="iPhone", connected=True))
    monkeypatch.setattr(qr_mod, "get_adapter", lambda udid=None: _FakeRegistry())
    monkeypatch.setattr(qr_mod, "_detect_lan_ipv4", lambda: "192.0.2.10")

    app = Flask(__name__)
    app.register_blueprint(qr_bp)
    client = app.test_client()
    png = _make_png_bytes()

    # 1. Safari mode (default)
    r_safari = client.post(
        "/api/devices/ios-1/qr/push-album",
        data={"file": (io.BytesIO(png), "qr.png"), "ios_mode": "safari"},
        content_type="multipart/form-data",
        base_url="http://127.0.0.1:5001",
    )
    assert r_safari.status_code == 200
    d_safari = r_safari.get_json()["data"]
    assert d_safari["platform"] == "ios"
    assert d_safari["mode"] == "safari"
    assert d_safari["image_url"].startswith("http://192.0.2.10:5001/api/qr/public/")
    assert d_safari["page_url"].startswith("http://192.0.2.10:5001/api/qr/public/")
    assert opened_urls[-1] == d_safari["page_url"]

    tok = urlsplit(d_safari["page_url"]).path.rsplit("/", 1)[-1]
    page_resp = client.get(f"/api/qr/public/{tok}")
    assert page_resp.status_code == 200
    assert "长按图片" in page_resp.get_data(as_text=True)

    img_resp = client.get(f"/api/qr/public/{tok}.png")
    assert img_resp.status_code == 200
    assert img_resp.mimetype == "image/png"
    assert img_resp.data.startswith(b"\x89PNG\r\n\x1a\n")

    # 2. Shortcut mode
    r_short = client.post(
        "/api/devices/ios-1/qr/push-album",
        data={"file": (io.BytesIO(png), "qr.png"), "ios_mode": "shortcut", "shortcut_name": "SaveQR"},
        content_type="multipart/form-data",
        base_url="http://127.0.0.1:5001",
    )
    assert r_short.status_code == 200
    d_short = r_short.get_json()["data"]
    assert d_short["mode"] == "shortcut"
    parsed = urlsplit(opened_urls[-1])
    assert parsed.scheme == "shortcuts"
    assert parsed.netloc == "run-shortcut"
    qs = parse_qs(parsed.query)
    assert qs["name"] == ["SaveQR"]
    assert qs["input"] == ["text"]
    assert qs["text"] == [d_short["image_url"]]

    # 3. Clipboard mode
    r_clip = client.post(
        "/api/devices/ios-1/qr/push-album",
        data={"file": (io.BytesIO(png), "qr.png"), "ios_mode": "clipboard"},
        content_type="multipart/form-data",
    )
    assert r_clip.status_code == 200
    assert r_clip.get_json()["data"]["mode"] == "clipboard"
    assert len(pasteboard_images) == 1
    assert pasteboard_images[0].startswith(b"\x89PNG\r\n\x1a\n")


def test_clipboard_image_endpoint_platform_checks(monkeypatch):
    pasteboard_images: list[bytes] = []

    class _FakeWda:
        def set_pasteboard_image(self, png_bytes):
            pasteboard_images.append(png_bytes)

    class _FakeRegistry:
        def controller(self, _udid):
            return _FakeWda()

    state.upsert_device(AndroidDevice(udid="and-1", name="Redmi", connected=True))
    state.upsert_device(IOSDevice(udid="ios-1", name="iPhone", connected=True))
    monkeypatch.setattr(qr_mod, "get_adapter", lambda udid=None: _FakeRegistry())

    app = Flask(__name__)
    app.register_blueprint(qr_bp)
    client = app.test_client()
    png = _make_png_bytes()

    r_and = client.post(
        "/api/devices/and-1/qr/clipboard-image",
        data={"file": (io.BytesIO(png), "qr.png")},
        content_type="multipart/form-data",
    )
    assert r_and.status_code == 400
    assert r_and.get_json()["success"] is False

    r_ios = client.post(
        "/api/devices/ios-1/qr/clipboard-image",
        data={"file": (io.BytesIO(png), "qr.png")},
        content_type="multipart/form-data",
    )
    assert r_ios.status_code == 200
    assert r_ios.get_json()["data"]["pushed"] is True
    assert len(pasteboard_images) == 1


def test_open_url_validates_schemes_and_rejects_unsafe(monkeypatch):
    opened: list[str] = []

    class _FakeCtrl:
        def open_url(self, url):
            opened.append(url)

    class _FakeRegistry:
        def controller(self, _udid):
            return _FakeCtrl()

    state.upsert_device(IOSDevice(udid="ios-1", name="iPhone", connected=True))
    monkeypatch.setattr(qr_mod, "get_adapter", lambda udid=None: _FakeRegistry())

    app = Flask(__name__)
    app.register_blueprint(qr_bp)
    client = app.test_client()

    valid_urls = [
        "https://example.com/qr?id=1",
        "snssdk1128://aweme/detail/12345",
        "xhsdiscover://item/abc",
        "kwai://work/999",
        "weixin://dl/scan",
    ]
    for u in valid_urls:
        r = client.post("/api/devices/ios-1/qr/open-url", json={"url": u})
        assert r.status_code == 200, f"failed for {u}: {r.get_json()}"
        assert r.get_json()["data"] == {"url": u, "opened": True}

    assert opened == valid_urls

    bad_urls = [
        "",
        "   ",
        "not-a-url",
        "javascript:alert(1)",
        "javascript://alert(1)",
        "file:///etc/passwd",
        "data:text/html,<script>alert(1)</script>",
        "https://example.com/\nline2",
    ]
    for bad in bad_urls:
        r = client.post("/api/devices/ios-1/qr/open-url", json={"url": bad})
        assert r.status_code == 400, f"expected 400 for {bad!r}"


def test_auth_gate_allows_public_qr_get_and_blocks_unauthenticated_post(monkeypatch):
    from services import auth_service

    monkeypatch.setattr(auth_service, "current_user", lambda: None)

    app = Flask(__name__)
    app.register_blueprint(qr_bp)
    _install_auth_gate(app)
    client = app.test_client()

    # Protected control route must return 401 when unauthenticated
    r_post = client.post("/api/devices/ios-1/qr/open-url", json={"url": "https://example.com"})
    assert r_post.status_code == 401

    # Public QR image & HTML GET routes must bypass login
    tok = qr_mod.store_public_image(_make_png_bytes(), ttl_sec=60)
    assert client.get(f"/api/qr/public/{tok}.png").status_code == 200
    assert client.get(f"/api/qr/public/{tok}").status_code == 200

    # Invalid or expired tokens return 404
    assert client.get("/api/qr/public/not-a-valid-token.png").status_code == 404
    assert client.get("/api/qr/public/" + ("0" * 32) + ".png").status_code == 404
    expired_tok = qr_mod.store_public_image(_make_png_bytes(), ttl_sec=1)
    qr_mod._token_store[expired_tok] = (_make_png_bytes(), qr_mod.time.monotonic() - 1)
    assert client.get(f"/api/qr/public/{expired_tok}.png").status_code == 404


def test_resolve_public_base_url(monkeypatch):
    monkeypatch.setattr(qr_mod, "_detect_lan_ipv4", lambda: "192.0.2.55")
    assert qr_mod.resolve_public_base_url("http://127.0.0.1:5001/") == "http://192.0.2.55:5001"
    assert qr_mod.resolve_public_base_url("http://localhost:5001/") == "http://192.0.2.55:5001"
    assert qr_mod.resolve_public_base_url("http://192.0.2.8:5001/") == "http://192.0.2.8:5001"
    assert (
        qr_mod.resolve_public_base_url("http://127.0.0.1:5001/", override="https://hub.example.com/")
        == "https://hub.example.com"
    )
