"""QR Code helper routes (push to album, iOS pasteboard image, open URL, temp public QR)."""

from __future__ import annotations

import html

from flask import Blueprint, Response, current_app, request

from api import api
from services.qr_service import get_public_image, qr_service, resolve_public_base_url
from utils.app_errors import AppError, ErrorCode

bp = Blueprint("qr", __name__)


@bp.post("/api/devices/<udid>/qr/push-album")
@api
def push_album(udid: str):
    f = request.files.get("file")
    if f is None:
        raise AppError(ErrorCode.BAD_REQUEST, "multipart 'file' field required")
    raw = f.read()
    ios_mode = (request.form.get("ios_mode") or "safari").strip()
    shortcut_name = (request.form.get("shortcut_name") or "SaveQR").strip()
    public_base = resolve_public_base_url(
        request.host_url,
        str(current_app.config.get("QR_PUBLIC_BASE_URL") or ""),
    )
    return qr_service.push_album(
        udid,
        raw,
        public_base_url=public_base,
        ios_mode=ios_mode,
        shortcut_name=shortcut_name,
        filename=f.filename or "",
    )


@bp.post("/api/devices/<udid>/qr/clipboard-image")
@api
def clipboard_image(udid: str):
    f = request.files.get("file")
    if f is None:
        raise AppError(ErrorCode.BAD_REQUEST, "multipart 'file' field required")
    return qr_service.clipboard_image(udid, f.read())


@bp.post("/api/devices/<udid>/qr/open-url")
@api
def open_url(udid: str):
    body = request.get_json(silent=True) or {}
    return qr_service.open_url(udid, str(body.get("url") or ""))


@bp.get("/api/qr/public/<token>.png")
def public_qr_png(token: str):
    data = get_public_image(token)
    if data is None:
        return Response("Not found or expired", status=404, mimetype="text/plain")
    return Response(
        data,
        status=200,
        mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


@bp.get("/api/qr/public/<token>")
def public_qr_page(token: str):
    data = get_public_image(token)
    if data is None:
        return Response(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>二维码已过期</title>"
            "<body style='font-family:-apple-system,sans-serif;display:flex;min-height:100vh;"
            "align-items:center;justify-content:center;background:#f5f5f7;color:#1d1d1f;margin:0'>"
            "<div style='padding:24px;text-align:center'><h2>二维码已过期或不存在</h2>"
            "<p style='color:#6e6e73'>请回到控制台重新推送</p></div></body></html>",
            status=404,
            content_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )
    safe_tok = html.escape(token, quote=True)
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>扫码助手 · UniMobileHub</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #f5f5f7;
      color: #1d1d1f;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
      padding: 20px;
      box-sizing: border-box;
    }}
    .card {{
      width: min(380px, 100%);
      background: #fff;
      border-radius: 18px;
      padding: 24px 20px;
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.08);
      text-align: center;
    }}
    img {{
      display: block;
      width: 100%;
      max-width: 280px;
      height: auto;
      margin: 0 auto 16px;
      border-radius: 8px;
      border: 1px solid #e5e5ea;
    }}
    h1 {{ font-size: 17px; margin: 0 0 8px; font-weight: 600; }}
    p {{ font-size: 14px; color: #6e6e73; margin: 0 0 16px; line-height: 1.5; }}
    a.btn {{
      display: inline-block;
      padding: 10px 18px;
      border-radius: 10px;
      background: #0071e3;
      color: #fff;
      text-decoration: none;
      font-size: 14px;
      font-weight: 500;
    }}
  </style>
</head>
<body>
  <div class="card">
    <img src="/api/qr/public/{safe_tok}.png" alt="QR Code">
    <h1>长按图片即可保存或识别</h1>
    <p>长按上方二维码 →「存储到“照片”」，随后可在微信 / 抖音 / 小红书 / 快手扫一扫中选择相册识别。</p>
    <a class="btn" href="/api/qr/public/{safe_tok}.png" download="qr.png">打开原图 / 保存</a>
  </div>
</body>
</html>"""
    return Response(
        page,
        status=200,
        content_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
