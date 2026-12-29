"""Image helpers: normalize screenshots to JPEG frames, resize/crop/grid, diff, base64."""

from __future__ import annotations

import base64
import io
import math
from typing import Any, Dict, Optional, Tuple

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont, UnidentifiedImageError  # type: ignore

    _HAVE_PIL = True
except ImportError:
    _HAVE_PIL = False
    UnidentifiedImageError = OSError


def _resample_lanczos():
    if not _HAVE_PIL:
        return None
    resampling = getattr(Image, "Resampling", None)
    return resampling.LANCZOS if resampling is not None else getattr(Image, "LANCZOS", 1)


def _flat_pixels(img) -> list:
    fn = getattr(img, "get_flattened_data", None)
    return list(fn()) if callable(fn) else list(img.getdata())


def to_jpeg(data: bytes, quality: int = 70) -> bytes:
    """Best-effort convert arbitrary image bytes (PNG from WDA) to JPEG.

    Falls back to returning the original bytes if Pillow is unavailable.
    The browser <img> can render PNG too, JPEG is just smaller on the wire.
    """
    if not _HAVE_PIL:
        return data
    try:
        img = Image.open(io.BytesIO(data))
        if img.mode in ("RGBA", "P", "LA"):
            img = img.convert("RGB")
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue()
    except (OSError, ValueError, AttributeError, UnidentifiedImageError):
        return data


def image_size(data: bytes) -> Optional[Tuple[int, int]]:
    if not _HAVE_PIL:
        return None
    try:
        return Image.open(io.BytesIO(data)).size  # (w, h)
    except (OSError, ValueError, AttributeError, UnidentifiedImageError):
        return None


def to_data_url(data: bytes, mime: str = "image/jpeg") -> str:
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def parse_norm_rect(raw: Any) -> Optional[Tuple[float, float, float, float]]:
    """Parse a normalized ``(x, y, w, h)`` rectangle in ``0.0..1.0`` space.

    Accepts ``None``/``""``, comma-separated string ``"x,y,w,h"``,
    list/tuple of 4 floats, or dict ``{"x":..,"y":..,"w":..,"h":..}``.
    Returns ``None`` if empty, or clamped ``(x, y, w, h)`` with ``w > 0, h > 0``.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        vals = [raw.get("x"), raw.get("y"), raw.get("w"), raw.get("h")]
    elif isinstance(raw, (list, tuple)):
        vals = list(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        vals = [p.strip() for p in s.split(",")]
    else:
        raise ValueError("rect must be 'x,y,w,h' or a 4-item sequence")
    if len(vals) != 4:
        raise ValueError("rect requires exactly 4 numbers: x,y,w,h")
    try:
        x, y, w, h = (float(v) for v in vals)
    except (TypeError, ValueError) as exc:
        raise ValueError("rect values must be numeric") from exc
    if w <= 0 or h <= 0:
        raise ValueError("rect width and height must be > 0")
    x = max(0.0, min(1.0, x))
    y = max(0.0, min(1.0, y))
    w = max(0.0, min(1.0 - x, w))
    h = max(0.0, min(1.0 - y, h))
    if w <= 0.001 or h <= 0.001:
        raise ValueError("rect area is empty after clamping to 0..1")
    return (x, y, w, h)


def _pick_grid_step(span: float) -> Tuple[float, int]:
    """Choose a clean normalized grid step so ~4-7 labeled lines fit in span."""
    if span >= 0.85:
        return 0.1, 1
    for step in (0.1, 0.05, 0.02, 0.01):
        count = span / step
        if 3.2 <= count <= 8.5:
            return step, (1 if step == 0.1 else 2)
    return 0.05, 2


def _load_grid_font(size: int):
    for path in (
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _draw_badge(draw, x: int, y: int, text: str, font, fg, bg, border, w: int, h: int, pad: int = 3) -> None:
    tb = draw.textbbox((0, 0), text, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    bx = max(1, min(w - tw - pad * 2 - 2, x))
    by = max(1, min(h - th - pad * 2 - 2, y))
    draw.rounded_rectangle(
        [bx, by, bx + tw + pad * 2, by + th + pad * 2],
        radius=3,
        fill=bg,
        outline=border,
        width=1,
    )
    draw.text((bx + pad - tb[0], by + pad - tb[1]), text, fill=fg, font=font)


def _draw_coordinate_grid(
    img,
    norm_rect: Tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    grid_step: float = 0.1,
):
    cx, cy, cw, ch = norm_rect
    is_crop = (cx > 0.001 or cy > 0.001 or cw < 0.999 or ch < 0.999)
    dense_full = (not is_crop and float(grid_step or 0.1) <= 0.05)
    base = img.convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Size labels boldly enough to stay razor-sharp even on compressed 900px JPEGs
    if dense_full:
        font_size = max(12, min(22, int(min(w, h) * 0.025)))
    else:
        font_size = max(14, min(30, int(min(w, h) * 0.036)))
    font = _load_grid_font(font_size)
    line_w = max(2, min(3, int(min(w, h) / 420) + 1))

    major_line = (0, 235, 255, 165)
    mid_line = (0, 210, 235, 110)
    major_shadow = (0, 0, 0, 120)
    center_line = (255, 200, 0, 210)
    tick_line = (255, 255, 255, 140)
    badge_bg = (0, 0, 0, 215)
    badge_fg = (0, 250, 255, 255)
    mid_fg = (175, 245, 255, 245)
    badge_border = (0, 210, 230, 180)
    mid_border = (0, 175, 195, 130)
    center_fg = (255, 225, 65, 255)
    center_border = (255, 195, 0, 210)

    if dense_full:
        step_x, dec_x = 0.05, 2
        step_y, dec_y = 0.05, 2
    else:
        step_x, dec_x = _pick_grid_step(cw)
        step_y, dec_y = _pick_grid_step(ch)

    # Vertical lines labeled with TRUE full-screen normalized X
    k_start = math.floor(cx / step_x) + 1
    k_end = math.ceil((cx + cw) / step_x)
    for k in range(k_start, k_end):
        val = round(k * step_x, 4)
        if val <= cx + 0.0005 or val >= cx + cw - 0.0005:
            continue
        frac = (val - cx) / cw
        px = int(round(frac * w))
        is_center = abs(val - 0.5) < 0.001
        is_major = not dense_full or (k % 2 == 0)
        color = center_line if is_center else (major_line if is_major else mid_line)
        fg = center_fg if is_center else (badge_fg if is_major else mid_fg)
        border = center_border if is_center else (badge_border if is_major else mid_border)
        lw = (line_w + 1) if is_center else (line_w if is_major else 1)
        if is_major or is_center:
            draw.line([(px, 0), (px, h)], fill=major_shadow, width=lw + 2)
        draw.line([(px, 0), (px, h)], fill=color, width=lw)
        label = f"{val:.{dec_x}f}"
        tb = draw.textbbox((0, 0), label, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        top_y = 4 if (not dense_full or is_major) else max(4, h - th - 8)
        _draw_badge(draw, px - tw // 2 - 2, top_y, label, font, fg, badge_bg, border, w, h, pad=2 if dense_full else 3)

    # Horizontal lines labeled with TRUE full-screen normalized Y
    k_start = math.floor(cy / step_y) + 1
    k_end = math.ceil((cy + ch) / step_y)
    for k in range(k_start, k_end):
        val = round(k * step_y, 4)
        if val <= cy + 0.0005 or val >= cy + ch - 0.0005:
            continue
        frac = (val - cy) / ch
        py = int(round(frac * h))
        is_center = abs(val - 0.5) < 0.001
        is_major = not dense_full or (k % 2 == 0)
        color = center_line if is_center else (major_line if is_major else mid_line)
        fg = center_fg if is_center else (badge_fg if is_major else mid_fg)
        border = center_border if is_center else (badge_border if is_major else mid_border)
        lw = (line_w + 1) if is_center else (line_w if is_major else 1)
        if is_major or is_center:
            draw.line([(0, py), (w, py)], fill=major_shadow, width=lw + 2)
        draw.line([(0, py), (w, py)], fill=color, width=lw)
        label = f"{val:.{dec_y}f}"
        tb = draw.textbbox((0, 0), label, font=font)
        th = tb[3] - tb[1]
        _draw_badge(draw, 4, py - th // 2 - 2, label, font, fg, badge_bg, border, w, h, pad=2 if dense_full else 3)

    # Full-screen 0.05 edge ticks for quick half-cell visual interpolation
    if not is_crop and not dense_full:
        tick = max(8, int(min(w, h) * 0.018))
        for i in range(1, 20, 2):
            ratio = i / 20.0
            px = int(round(w * ratio))
            py = int(round(h * ratio))
            draw.line([(px, 0), (px, tick)], fill=tick_line, width=2)
            draw.line([(px, h - tick), (px, h)], fill=tick_line, width=2)
            draw.line([(0, py), (tick, py)], fill=tick_line, width=2)
            draw.line([(w - tick, py), (w, py)], fill=tick_line, width=2)
    elif is_crop:
        tag_font = _load_grid_font(max(12, font_size - 2))
        tag = f"CROP X:{cx:.2f}-{cx+cw:.2f} Y:{cy:.2f}-{cy+ch:.2f}"
        tb = draw.textbbox((0, 0), tag, font=tag_font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        _draw_badge(draw, w - tw - 10, h - th - 10, tag, tag_font, center_fg, badge_bg, center_border, w, h)

    return Image.alpha_composite(base, overlay).convert("RGB")


def process_agent_image(
    data: bytes,
    *,
    max_dim: int = 0,
    crop: Optional[Tuple[float, float, float, float]] = None,
    grid: bool = False,
    grid_step: float = 0.1,
    quality: int = 82,
) -> Tuple[bytes, Tuple[int, int], Tuple[int, int]]:
    """Crop (full-res), resize (max_dim), draw crisp coordinate grid, encode JPEG.

    Returns ``(out_bytes, (out_w, out_h), (orig_w, orig_h))``.
    When ``crop`` is set, grid labels reflect TRUE full-screen normalized coords.
    """
    if not _HAVE_PIL:
        return data, (0, 0), (0, 0)
    try:
        img = Image.open(io.BytesIO(data))
        orig_w, orig_h = img.size
    except (OSError, ValueError, AttributeError, UnidentifiedImageError):
        return data, (0, 0), (0, 0)

    needs_resize = bool(max_dim and max_dim > 0 and max(orig_w, orig_h) > max_dim)
    is_jpeg = len(data) >= 2 and data[:2] == b"\xff\xd8"
    if not crop and not grid and not needs_resize and is_jpeg:
        return data, (orig_w, orig_h), (orig_w, orig_h)

    norm_rect = (0.0, 0.0, 1.0, 1.0)
    if crop is not None:
        cx, cy, cw, ch = crop
        x0 = max(0, min(orig_w - 1, int(round(cx * orig_w))))
        y0 = max(0, min(orig_h - 1, int(round(cy * orig_h))))
        x1 = max(x0 + 1, min(orig_w, int(round((cx + cw) * orig_w))))
        y1 = max(y0 + 1, min(orig_h, int(round((cy + ch) * orig_h))))
        img = img.crop((x0, y0, x1, y1))
        norm_rect = (
            x0 / float(orig_w),
            y0 / float(orig_h),
            (x1 - x0) / float(orig_w),
            (y1 - y0) / float(orig_h),
        )

    cur_w, cur_h = img.size
    if max_dim and max_dim > 0 and max(cur_w, cur_h) > max_dim:
        scale = float(max_dim) / float(max(cur_w, cur_h))
        new_w = max(1, int(round(cur_w * scale)))
        new_h = max(1, int(round(cur_h * scale)))
        img = img.resize((new_w, new_h), _resample_lanczos())

    if grid:
        img = _draw_coordinate_grid(img, norm_rect=norm_rect, grid_step=grid_step)
    elif img.mode != "RGB":
        img = img.convert("RGB")

    q = max(30, min(95, int(quality or 82)))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=q, optimize=True)
    return out.getvalue(), img.size, (orig_w, orig_h)


def image_diff_metrics(
    raw_a: bytes,
    raw_b: bytes,
    *,
    region: Optional[Tuple[float, float, float, float]] = None,
    tap_xy: Optional[Tuple[float, float]] = None,
    threshold: float = 0.6,
    pixel_pct_threshold: float = 1.2,
    local_pct_threshold: float = 3.0,
    pixel_delta_cutoff: int = 18,
) -> Dict[str, Any]:
    """Compute multi-metric RGB frame diff to eliminate false-negative ``changed``.

    Uses a 160x160 RGB comparison canvas:
      - ``diff_score``: mean absolute RGB delta (0..100%)
      - ``changed_pct``: % of pixels whose max RGB channel delta >= ``pixel_delta_cutoff``
      - ``local_changed_pct``: same metric within ±12% around ``tap_xy`` (if supplied)
    Excludes top 5% status bar by default when ``region`` is not provided.
    """
    if raw_a == raw_b:
        return {
            "changed": False,
            "diff_score": 0.0,
            "changed_pct": 0.0,
            "local_changed_pct": 0.0 if tap_xy is not None else None,
        }
    if not _HAVE_PIL:
        return {
            "changed": True,
            "diff_score": 100.0,
            "changed_pct": 100.0,
            "local_changed_pct": 100.0 if tap_xy is not None else None,
        }
    try:
        side = 160
        resample = _resample_lanczos()
        a = Image.open(io.BytesIO(raw_a)).convert("RGB").resize((side, side), resample)
        b = Image.open(io.BytesIO(raw_b)).convert("RGB").resize((side, side), resample)
        diff = ImageChops.difference(a, b)
    except (OSError, ValueError, AttributeError, UnidentifiedImageError):
        return {
            "changed": True,
            "diff_score": 100.0,
            "changed_pct": 100.0,
            "local_changed_pct": 100.0 if tap_xy is not None else None,
        }

    def _stats(crop_box: Tuple[int, int, int, int]) -> Tuple[float, float]:
        sub = diff.crop(crop_box)
        pxs = _flat_pixels(sub)
        n = len(pxs)
        if n == 0:
            return 0.0, 0.0
        sum_rgb = 0
        changed_px = 0
        cutoff = pixel_delta_cutoff
        for r, g, bl in pxs:
            sum_rgb += r + g + bl
            if r >= cutoff or g >= cutoff or bl >= cutoff:
                changed_px += 1
        mean_pct = (sum_rgb / (n * 3.0 * 255.0)) * 100.0
        chg_pct = (changed_px / float(n)) * 100.0
        return mean_pct, chg_pct

    if region is not None:
        rx, ry, rw, rh = region
        x0 = max(0, min(side - 1, int(round(rx * side))))
        y0 = max(0, min(side - 1, int(round(ry * side))))
        x1 = max(x0 + 1, min(side, int(round((rx + rw) * side))))
        y1 = max(y0 + 1, min(side, int(round((ry + rh) * side))))
        box = (x0, y0, x1, y1)
    else:
        # Exclude top 5% status bar (clock/battery/Wi-Fi flicker) by default
        box = (0, int(round(side * 0.05)), side, side)

    diff_score, changed_pct = _stats(box)
    local_changed_pct: Optional[float] = None
    if tap_xy is not None:
        tx, ty = float(tap_xy[0]), float(tap_xy[1])
        pad = 0.12
        lx0 = max(0, min(side - 1, int(round((tx - pad) * side))))
        ly0 = max(0, min(side - 1, int(round((ty - pad) * side))))
        lx1 = max(lx0 + 1, min(side, int(round((tx + pad) * side))))
        ly1 = max(ly0 + 1, min(side, int(round((ty + pad) * side))))
        _, local_changed_pct = _stats((lx0, ly0, lx1, ly1))

    changed = (
        diff_score >= threshold
        or changed_pct >= pixel_pct_threshold
        or (local_changed_pct is not None and local_changed_pct >= local_pct_threshold)
    )
    return {
        "changed": bool(changed),
        "diff_score": round(diff_score, 2),
        "changed_pct": round(changed_pct, 2),
        "local_changed_pct": round(local_changed_pct, 2) if local_changed_pct is not None else None,
    }
