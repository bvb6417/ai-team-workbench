"""Antialiased icons, brand image avatars, WeChat group avatars, and inline thumbnails."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
import math
from pathlib import Path
import time
import tkinter as tk

from tkwebui.render import SmoothImage, _png

_MTIME_CACHE: dict[str, tuple[float, int]] = {}


def _cached_mtime(image_path: str) -> int:
    """Return file mtime with a short 3s TTL to avoid repeated NTFS stat() in UI loops."""
    if not image_path:
        return 0
    now = time.monotonic()
    hit = _MTIME_CACHE.get(image_path)
    if hit is not None and (now - hit[0]) < 3.0:
        return hit[1]
    try:
        mt = int(Path(image_path).stat().st_mtime)
    except OSError:
        mt = -1
    if len(_MTIME_CACHE) > 256:
        _MTIME_CACHE.clear()
    _MTIME_CACHE[image_path] = (now, mt)
    return mt

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    _HAS_PIL = True
except Exception:
    _HAS_PIL = False


def _load_pil_font(size: int, bold: bool = True):
    if not _HAS_PIL:
        return None
    candidates = (
        ["msyhbd.ttc", "segoeuib.ttf", "arialbd.ttf", "simhei.ttf"]
        if bold
        else ["msyh.ttc", "segoeui.ttf", "arial.ttf"]
    )
    for name in candidates:
        for base in ("C:/Windows/Fonts", ""):
            path = f"{base}/{name}" if base else name
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _pil_to_photo(root: tk.Misc, img: "Image.Image") -> tk.PhotoImage:
    buf = BytesIO()
    img.save(buf, format="PNG")
    return tk.PhotoImage(master=root._root(), data=buf.getvalue(), format="png")


def _load_square_pil(image_path: str, size: int) -> "Image.Image | None":
    if not _HAS_PIL or not image_path:
        return None
    p = Path(image_path)
    if not p.is_file():
        return None
    try:
        with Image.open(p) as raw:
            im = ImageOps.exif_transpose(raw).convert("RGBA")
        side = min(im.width, im.height)
        left = (im.width - side) // 2
        top = (im.height - side) // 2
        im = im.crop((left, top, left + side, top + side))
        return im.resize((size, size), Image.Resampling.LANCZOS)
    except Exception:
        return None


def _round_clip_pil(im: "Image.Image", radius: int, border_color: str | None = "#D9DEE6") -> "Image.Image":
    """Apply smooth 2x supersampled rounded-corner clipping with optional crisp 1px border."""
    w, h = im.size
    ss = 2
    mask = Image.new("L", (w * ss, h * ss), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), radius=radius * ss, fill=255)
    mask = mask.resize((w, h), Image.Resampling.LANCZOS)

    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.paste(im, (0, 0), mask)
    if border_color:
        bimg = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
        bdraw = ImageDraw.Draw(bimg)
        bdraw.rounded_rectangle((1, 1, w * ss - 2, h * ss - 2), radius=radius * ss, outline=border_color, width=2)
        bimg = bimg.resize((w, h), Image.Resampling.LANCZOS)
        out.alpha_composite(bimg)
    return out


def make_avatar(
    root: tk.Misc,
    initials: str,
    bg_color: str,
    size: int = 40,
    radius: int | None = None,
    fg_color: str = "#FFFFFF",
    image_path: str = "",
) -> tk.PhotoImage:
    """Create a crisp WeChat-style rounded-square avatar (real logo image or fallback initials)."""
    r = root._root()
    cache = getattr(r, "_aichat_avatar_cache", None)
    if cache is None:
        cache = r._aichat_avatar_cache = {}
    rad = radius if radius is not None else max(4, round(size * 0.18))
    label = (initials or "AI")[:2].upper()

    mtime = 0
    if image_path:
        mtime = _cached_mtime(image_path)
        if mtime < 0:
            image_path = ""
            mtime = 0

    key = ("single", label, bg_color, fg_color, size, rad, image_path, mtime)
    if key in cache:
        return cache[key]

    if _HAS_PIL and image_path:
        loaded = _load_square_pil(image_path, size)
        if loaded is not None:
            clipped = _round_clip_pil(loaded, rad, border_color="#D9DEE7")
            photo = _pil_to_photo(r, clipped)
            cache[key] = photo
            return photo

    if _HAS_PIL:
        ss = 2
        w, h = size * ss, size * ss
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=rad * ss, fill=bg_color)
        font_px = max(12, round(w * (0.44 if len(label) == 1 else 0.36)))
        font = _load_pil_font(font_px, bold=True)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        tx = (w - tw) / 2 - bbox[0]
        ty = (h - th) / 2 - bbox[1]
        draw.text((tx, ty), label, fill=fg_color, font=font)
        img = img.resize((size, size), Image.Resampling.LANCZOS)
        photo = _pil_to_photo(r, img)
    else:
        with SmoothImage(r, size, size) as surf:
            surf.ellipse((1, 1, size - 2, size - 2), fill=bg_color)
            photo = surf.photo()

    cache[key] = photo
    return photo


def make_group_avatar(
    root: tk.Misc,
    tiles: list[tuple[str, str, str] | tuple[str, str]],
    size: int = 42,
    tile_bg: str = "#E2E5E9",
) -> tk.PhotoImage:
    """Create an authentic WeChat-style tiled group avatar supporting real brand logos."""
    r = root._root()
    cache = getattr(r, "_aichat_avatar_cache", None)
    if cache is None:
        cache = r._aichat_avatar_cache = {}

    norm_list: list[tuple[str, str, str, int]] = []
    for item in tiles[:4]:
        lbl = item[0][:2].upper()
        col = item[1]
        img_p = item[2] if len(item) >= 3 else ""
        mt = 0
        if img_p:
            try:
                mt = int(Path(img_p).stat().st_mtime)
            except OSError:
                img_p = ""
        norm_list.append((lbl, col, img_p, mt))

    norm = tuple(norm_list)
    key = ("group", norm, size, tile_bg)
    if key in cache:
        return cache[key]

    if not norm:
        return make_avatar(r, "群", "#07C160", size=size)

    if _HAS_PIL:
        ss = 2
        w = size * ss
        rad = max(5, round(w * 0.16))
        img = Image.new("RGBA", (w, w), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((0, 0, w - 1, w - 1), radius=rad, fill=tile_bg)

        pad = max(3, round(w * 0.08))
        gap = max(2, round(w * 0.055))
        count = len(norm)

        if count == 1:
            rects = [(pad, pad, w - pad, w - pad)]
        elif count == 2:
            cell = (w - 2 * pad - gap) // 2
            top = (w - cell) // 2
            rects = [
                (pad, top, pad + cell, top + cell),
                (pad + cell + gap, top, pad + 2 * cell + gap, top + cell),
            ]
        elif count == 3:
            cell = (w - 2 * pad - gap) // 2
            top_x = (w - cell) // 2
            rects = [
                (top_x, pad, top_x + cell, pad + cell),
                (pad, pad + cell + gap, pad + cell, pad + 2 * cell + gap),
                (pad + cell + gap, pad + cell + gap, pad + 2 * cell + gap, pad + 2 * cell + gap),
            ]
        else:
            cell = (w - 2 * pad - gap) // 2
            rects = [
                (pad, pad, pad + cell, pad + cell),
                (pad + cell + gap, pad, pad + 2 * cell + gap, pad + cell),
                (pad, pad + cell + gap, pad + cell, pad + 2 * cell + gap),
                (pad + cell + gap, pad + cell + gap, pad + 2 * cell + gap, pad + 2 * cell + gap),
            ]

        mini_rad = max(3, round((rects[0][2] - rects[0][0]) * 0.18))
        for (lbl, col, img_p, _mt), rect in zip(norm, rects):
            cw = rect[2] - rect[0]
            ch = rect[3] - rect[1]
            sub_im = _load_square_pil(img_p, cw) if img_p else None
            if sub_im is not None:
                clipped = _round_clip_pil(sub_im, mini_rad, border_color=None)
                img.alpha_composite(clipped, (rect[0], rect[1]))
            else:
                draw.rounded_rectangle(rect, radius=mini_rad, fill=col)
                ch_txt = lbl[:1]
                font = _load_pil_font(max(10, round(cw * 0.56)), bold=True)
                bbox = draw.textbbox((0, 0), ch_txt, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                tx = rect[0] + (cw - tw) / 2 - bbox[0]
                ty = rect[1] + (ch - th) / 2 - bbox[1]
                draw.text((tx, ty), ch_txt, fill="#FFFFFF", font=font)

        img = img.resize((size, size), Image.Resampling.LANCZOS)
        photo = _pil_to_photo(r, img)
    else:
        photo = make_avatar(r, norm[0][0], norm[0][1], size=size)

    cache[key] = photo
    return photo


_preview_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="read-preview")


@lru_cache(maxsize=96)
def request_read_preview(path: str, mtime_ns: int, width: int, height: int, radius: int) -> Future:
    """Share pending work across streaming redraws. Only the main thread touches Tk."""
    return _preview_pool.submit(_read_preview_png, path, width, height, radius)


def _read_preview_png(path: str, width: int, height: int, radius: int) -> bytes | None:
    if not _HAS_PIL:
        return None
    try:
        with Image.open(path) as source:
            source.draft("RGB", (width, height))
            image = ImageOps.exif_transpose(source)
            image.thumbnail((width, height), Image.Resampling.LANCZOS)
            flat = Image.new("RGBA", image.size, "#FFFFFF")
            flat.alpha_composite(image.convert("RGBA"))
        thumb = _round_clip_pil(flat, min(radius, min(flat.size) // 2)) if min(flat.size) > 2 else flat
        out = BytesIO()
        thumb.save(out, format="PNG")
        return out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
        return None


def make_inline_thumbnail(
    root: tk.Misc,
    image_path: str,
    max_w: int,
    max_h: int,
    radius: int = 7,
) -> tuple[tk.PhotoImage, int, int] | None:
    """Create a cached rounded-corner thumbnail for inline chat image preview."""
    if not _HAS_PIL or not image_path:
        return None
    p = Path(image_path)
    if not p.is_file():
        return None
    try:
        mtime = int(p.stat().st_mtime)
    except OSError:
        return None

    r = root._root()
    cache = getattr(r, "_aichat_thumb_cache", None)
    if cache is None:
        cache = r._aichat_thumb_cache = {}
    key = (str(p.resolve()), mtime, max_w, max_h, radius)
    if key in cache:
        return cache[key]

    try:
        with Image.open(p) as raw:
            im = ImageOps.exif_transpose(raw).convert("RGBA")
        orig_w, orig_h = im.size
        ratio = min(max_w / max(1, orig_w), max_h / max(1, orig_h), 1.0)
        tw = max(48, round(orig_w * ratio))
        th = max(36, round(orig_h * ratio))
        scaled = im.resize((tw, th), Image.Resampling.LANCZOS)
        # Flatten alpha onto clean white card background before rounded clipping
        flat = Image.new("RGBA", (tw, th), "#FFFFFF")
        flat.alpha_composite(scaled)
        clipped = _round_clip_pil(flat, radius, border_color="#D7DCE5")
        photo = _pil_to_photo(r, clipped)
        res = (photo, orig_w, orig_h)
        if len(cache) > 80:
            cache.clear()
        cache[key] = res
        return res
    except Exception:
        return None


def make_file_badge_icon(root: tk.Misc, kind: str, size: int = 15) -> tk.PhotoImage:
    """Render a crisp tiny inline icon for file/image/folder/web links inside chat bubbles."""
    r = root._root()
    cache = getattr(r, "_aichat_filebadge_cache", None)
    if cache is None:
        cache = r._aichat_filebadge_cache = {}
    key = (kind, size)
    if key in cache:
        return cache[key]

    styles = {
        "py": ("#2B7A9E", "PY"),
        "md": ("#4F46E5", "M↓"),
        "img": ("#059669", "图"),
        "json": ("#D97706", "{}"),
        "dir": ("#C27803", "夹"),
        "url": ("#087DFF", "↗"),
        "code": ("#475569", "</>"),
        "file": ("#64748B", "文"),
    }
    color, glyph = styles.get(kind, styles["file"])

    if _HAS_PIL:
        ss = 2
        w, h = size * ss, size * ss
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=max(4, round(w * 0.24)), fill=color)
        fsize = max(10, round(w * (0.46 if len(glyph) > 1 else 0.58)))
        font = _load_pil_font(fsize, bold=True)
        bbox = draw.textbbox((0, 0), glyph, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(((w - tw) / 2 - bbox[0], (h - th) / 2 - bbox[1]), glyph, fill="#FFFFFF", font=font)
        img = img.resize((size, size), Image.Resampling.LANCZOS)
        photo = _pil_to_photo(r, img)
    else:
        with SmoothImage(r, size, size) as surf:
            surf.ellipse((1, 1, size - 2, size - 2), fill=color)
            photo = surf.photo()

    cache[key] = photo
    return photo


def vector_icon(
    root: tk.Misc,
    name: str,
    size: int = 20,
    color: str = "#697180",
    filled: bool = False,
) -> tk.PhotoImage:
    """Render antialiased transparent vector icons using SmoothImage (GDI+ on Windows)."""
    r = root._root()
    cache = getattr(r, "_aichat_icon_cache", None)
    if cache is None:
        cache = r._aichat_icon_cache = {}
    key = (name, size, color, filled)
    if key in cache:
        return cache[key]

    s = size / 24.0
    lw = max(1.3, 1.85 * s)
    with SmoothImage(r, size, size) as img:
        def pts(coords: list[float]) -> list[float]:
            return [v * s for v in coords]

        if name == "chat":
            if filled:
                img.ellipse((3 * s, 4 * s, 21 * s, 18.5 * s), fill=color)
                img.pie((4 * s, 14 * s, 12 * s, 21 * s), 70, 80, color)
                for cx in (8.5, 12.0, 15.5):
                    img.ellipse(((cx - 1.1) * s, 10.2 * s, (cx + 1.1) * s, 12.4 * s), fill="#FFFFFF")
            else:
                img.ellipse((3 * s, 4 * s, 21 * s, 18 * s), outline=color, width=lw)
                img.line(pts([7.5, 17.2, 5.2, 20.6, 10.5, 17.8]), color, lw)
                for cx in (8.8, 12.0, 15.2):
                    img.ellipse(((cx - 0.9) * s, 10.2 * s, (cx + 0.9) * s, 12.0 * s), fill=color)
        elif name == "contacts":
            if filled:
                img.ellipse((6.2 * s, 4.2 * s, 13.8 * s, 11.8 * s), fill=color)
                img.pie((3 * s, 13 * s, 17 * s, 25 * s), 195, 150, color)
                img.ellipse((14.2 * s, 6.2 * s, 19.6 * s, 11.6 * s), fill=color)
                img.pie((12.5 * s, 13.5 * s, 22.5 * s, 23.5 * s), 210, 120, color)
            else:
                img.ellipse((6.2 * s, 4.5 * s, 13.4 * s, 11.7 * s), outline=color, width=lw)
                img.arc((3.2 * s, 13.2 * s, 16.4 * s, 24.4 * s), 200, 140, color, lw)
                img.ellipse((14.5 * s, 6.5 * s, 19.5 * s, 11.5 * s), outline=color, width=lw * 0.9)
                img.arc((13.0 * s, 13.8 * s, 22.0 * s, 23.0 * s), 235, 95, color, lw * 0.9)
        elif name == "settings":
            img.ellipse((8.2 * s, 8.2 * s, 15.8 * s, 15.8 * s), outline=color, width=lw)
            for k in range(8):
                ang = math.radians(k * 45)
                x1, y1 = 12 + 5.8 * math.cos(ang), 12 + 5.8 * math.sin(ang)
                x2, y2 = 12 + 8.6 * math.cos(ang), 12 + 8.6 * math.sin(ang)
                img.line(pts([x1, y1, x2, y2]), color, lw * 1.15)
        elif name == "at":
            img.ellipse((8.5 * s, 8.5 * s, 15.5 * s, 15.5 * s), outline=color, width=lw)
            img.arc((3.5 * s, 3.5 * s, 20.5 * s, 20.5 * s), 35, 295, color, lw)
            img.line(pts([15.5, 9.0, 15.5, 14.8, 17.6, 15.6, 19.8, 13.4]), color, lw)
        elif name == "attach":
            img.line(pts([8.5, 13.5, 15.0, 7.0]), color, lw)
            img.arc((12.5 * s, 4.5 * s, 19.5 * s, 11.5 * s), 225, 180, color, lw)
            img.line(pts([17.5, 9.5, 10.0, 17.0]), color, lw)
            img.arc((4.8 * s, 11.5 * s, 13.2 * s, 19.9 * s), 45, 180, color, lw)
            img.line(pts([6.6, 13.6, 13.2, 7.0]), color, lw)
        elif name == "folder":
            img.line(pts([3, 6, 9.5, 6, 11.5, 8.5, 21, 8.5, 21, 18.5, 3, 18.5, 3, 6]), color, lw)
        elif name == "refresh":
            img.arc((4.5 * s, 4.5 * s, 19.5 * s, 19.5 * s), 35, 285, color, lw)
            img.line(pts([16.5, 5.2, 19.5, 7.5, 16.0, 9.5]), color, lw)
        elif name == "drawer":
            img.line(pts([4, 5, 20, 5, 20, 19, 4, 19, 4, 5]), color, lw)
            img.line(pts([14.5, 5, 14.5, 19]), color, lw)
        elif name == "clear":
            img.line(pts([5, 7, 19, 7]), color, lw)
            img.line(pts([9, 4.5, 15, 4.5]), color, lw)
            img.line(pts([7, 7, 8, 19.5, 16, 19.5, 17, 7]), color, lw)
            img.line(pts([10.5, 10.5, 10.5, 16.2]), color, lw * 0.9)
            img.line(pts([13.5, 10.5, 13.5, 16.2]), color, lw * 0.9)
        elif name == "stop":
            img.rectangle((6.5 * s, 6.5 * s, 17.5 * s, 17.5 * s), color)
        elif name == "bolt":
            img.line(pts([13.5, 3.5, 6.5, 13.0, 12.2, 13.0, 10.5, 20.5, 17.5, 11.0, 11.8, 11.0, 13.5, 3.5]), color, lw)
        elif name == "relay":
            img.arc((4.5 * s, 5.5 * s, 19.5 * s, 18.5 * s), 195, 150, color, lw)
            img.line(pts([16.5, 6.2, 19.2, 8.6, 15.8, 9.8]), color, lw)
            img.arc((4.5 * s, 5.5 * s, 19.5 * s, 18.5 * s), 15, 150, color, lw)
            img.line(pts([7.5, 17.8, 4.8, 15.4, 8.2, 14.2]), color, lw)
        elif name == "copy":
            img.line(pts([9, 8.5, 18.5, 8.5, 18.5, 19.5, 9, 19.5, 9, 8.5]), color, lw)
            img.line(pts([6, 15.5, 6, 5.5, 15.5, 5.5]), color, lw)
        elif name == "plus":
            img.line(pts([12, 5, 12, 19]), color, lw)
            img.line(pts([5, 12, 19, 12]), color, lw)
        elif name == "search":
            img.ellipse((4.5 * s, 4.5 * s, 15.5 * s, 15.5 * s), outline=color, width=lw)
            img.line(pts([14.2, 14.2, 19.5, 19.5]), color, lw)
        elif name == "phone":
            if filled:
                img.rectangle((6.2 * s, 3.0 * s, 17.8 * s, 21.0 * s), color)
                img.rectangle((7.8 * s, 5.4 * s, 16.2 * s, 16.6 * s), "#FFFFFF")
                img.ellipse((10.9 * s, 17.8 * s, 13.1 * s, 20.0 * s), fill="#FFFFFF")
            else:
                img.line(pts([6.5, 3.4, 17.5, 3.4, 17.5, 20.6, 6.5, 20.6, 6.5, 3.4]), color, lw)
                img.line(pts([9.8, 18.0, 14.2, 18.0]), color, lw)
        elif name == "history":
            img.ellipse((4.5 * s, 4.5 * s, 19.5 * s, 19.5 * s), outline=color, width=lw)
            img.line(pts([12.0, 8.0, 12.0, 12.2, 15.2, 14.2]), color, lw)
        elif name == "pin":
            img.line(pts([9.0, 5.5, 15.0, 5.5]), color, lw)
            img.line(pts([10.2, 5.5, 9.2, 12.5, 14.8, 12.5, 13.8, 5.5]), color, lw)
            img.line(pts([7.5, 12.5, 16.5, 12.5]), color, lw)
            img.line(pts([12.0, 12.5, 12.0, 19.5]), color, lw)
        else:
            img.ellipse((5 * s, 5 * s, 19 * s, 19 * s), outline=color, width=lw)
        photo = img.photo()

    cache[key] = photo
    return photo


def make_bubble_corners(root: tk.Misc, fill: str, border: str, surrounding: str, radius: int) -> list[tk.PhotoImage]:
    """Generate 4 antialiased rounded corner patches for chat bubbles."""
    r = root._root()
    cache = getattr(r, "_aichat_bubble_corners", None)
    if cache is None:
        cache = r._aichat_bubble_corners = {}
    key = (fill, border, surrounding, radius)
    if key in cache:
        return cache[key]

    from tkwebui.core import _patch

    src = _patch(r, fill, border, surrounding, radius)
    w, h = src.width(), src.height()
    sz = radius + 1
    corners = []
    for x, y in ((0, 0), (w - sz, 0), (0, h - sz), (w - sz, h - sz)):
        im = tk.PhotoImage(master=r, width=sz, height=sz)
        r.tk.call(im, "copy", src, "-from", x, y, x + sz, y + sz, "-to", 0, 0)
        corners.append(im)
    cache[key] = corners
    return corners


def make_pill_bg(root: tk.Misc, width: int, height: int, fill: str) -> tk.PhotoImage:
    """Create a tiny antialiased rounded pill image."""
    r = root._root()
    cache = getattr(r, "_aichat_pill_cache", None)
    if cache is None:
        cache = r._aichat_pill_cache = {}
    key = (width, height, fill)
    if key in cache:
        return cache[key]
    rgba = bytearray()
    rad = height / 2.0
    rgb = tuple(int(fill[i:i + 2], 16) for i in (1, 3, 5))
    for y in range(height):
        for x in range(width):
            cx = min(max(x + 0.5, rad), width - rad)
            d = math.hypot(x + 0.5 - cx, y + 0.5 - rad)
            cov = max(0.0, min(1.0, rad + 0.5 - d))
            rgba.extend((*rgb, round(cov * 255)))
    photo = tk.PhotoImage(master=r, data=_png(width, height, bytes(rgba)), format="png")
    cache[key] = photo
    return photo


def make_emoji_photo(root: tk.Misc, glyph: str, size: int = 18) -> tk.PhotoImage | None:
    """Render a cached full-color emoji PhotoImage via Windows Segoe UI Emoji (avoids 500ms Tk 8.6 SMP font scan)."""
    if not _HAS_PIL or not glyph:
        return None
    r = root._root()
    cache = getattr(r, "_aichat_emoji_cache", None)
    if cache is None:
        cache = r._aichat_emoji_cache = {}
    sz = max(12, min(40, int(size)))
    key = (glyph, sz)
    if key in cache:
        return cache[key]

    font_cache = getattr(r, "_aichat_emoji_font_cache", None)
    if font_cache is None:
        font_cache = r._aichat_emoji_font_cache = {}
    render_pt = 32
    fnt = font_cache.get(render_pt)
    if fnt is None:
        for path in ("C:/Windows/Fonts/seguiemj.ttf", "seguiemj.ttf"):
            try:
                fnt = ImageFont.truetype(path, render_pt)
                break
            except Exception:
                continue
        if fnt is None:
            font_cache[render_pt] = False
            return None
        font_cache[render_pt] = fnt
    elif fnt is False:
        return None

    try:
        canvas_sz = 48
        im = Image.new("RGBA", (canvas_sz, canvas_sz), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        try:
            draw.text((canvas_sz // 2, canvas_sz // 2), glyph, font=fnt, anchor="mm", embedded_color=True)
        except TypeError:
            draw.text((6, 6), glyph, font=fnt, embedded_color=True)
        bbox = im.getbbox()
        if bbox is None:
            cache[key] = None
            return None
        cropped = im.crop(bbox)
        cw, ch = cropped.size
        side = max(cw, ch)
        sq = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        sq.paste(cropped, ((side - cw) // 2, (side - ch) // 2))
        final = sq.resize((sz, sz), Image.Resampling.LANCZOS)
        photo = _pil_to_photo(r, final)
        if len(cache) > 256:
            cache.clear()
        cache[key] = photo
        return photo
    except Exception:
        cache[key] = None
        return None


def make_qr_photo(root: tk.Misc, payload: str, size: int = 200) -> tk.PhotoImage | None:
    """Render a crisp QR code PhotoImage for mobile pairing."""
    if not _HAS_PIL:
        return None
    try:
        import qrcode
    except Exception:
        return None
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#111827", back_color="#FFFFFF").convert("RGBA")
    img = img.resize((size, size), Image.Resampling.NEAREST)
    return _pil_to_photo(root._root(), img)
