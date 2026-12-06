"""Fast, high-DPI LaTeX math renderer for Tkinter chat bubbles using matplotlib mathtext + Pillow."""
from __future__ import annotations

from collections import OrderedDict
import re
import threading
import tkinter as tk
from typing import Any

from PIL import Image, ImageDraw, ImageTk

_CACHE_LOCK = threading.Lock()
_IMG_CACHE: "OrderedDict[tuple, Image.Image | None]" = OrderedDict()
_MAX_CACHE = 512

_MATHTEXT_READY = False
_MATHTEXT_PARSER: Any = None
_FONT_PROP_CLS: Any = None
_INIT_LOCK = threading.Lock()


def _ensure_mathtext() -> tuple[Any, Any]:
    global _MATHTEXT_READY, _MATHTEXT_PARSER, _FONT_PROP_CLS
    if _MATHTEXT_READY:
        return _MATHTEXT_PARSER, _FONT_PROP_CLS
    with _INIT_LOCK:
        if _MATHTEXT_READY:
            return _MATHTEXT_PARSER, _FONT_PROP_CLS
        try:
            import matplotlib
            matplotlib.rcParams["mathtext.fontset"] = "stix"
            matplotlib.rcParams["mathtext.default"] = "it"
            matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
            matplotlib.rcParams["axes.unicode_minus"] = True
            from matplotlib.font_manager import FontProperties
            from matplotlib.mathtext import MathTextParser

            _MATHTEXT_PARSER = MathTextParser("agg")
            _FONT_PROP_CLS = FontProperties
        except Exception:
            _MATHTEXT_PARSER = None
            _FONT_PROP_CLS = None
        _MATHTEXT_READY = True
        return _MATHTEXT_PARSER, _FONT_PROP_CLS


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = (hex_color or "#14181F").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except Exception:
        return 20, 24, 31


_ENV_RE = re.compile(
    r"^\s*\\begin\{(aligned\*?|align\*?|gather\*?|gathered|equation\*?|split|cases|pmatrix|bmatrix|vmatrix|Bmatrix|Vmatrix|matrix)\}"
    r"(.*?)"
    r"\\end\{\1\}\s*$",
    flags=re.S,
)

_INLINE_ENV_SEARCH_RE = re.compile(
    r"\\begin\{(cases|pmatrix|bmatrix|vmatrix|Bmatrix|Vmatrix|matrix)\}(.*?)\\end\{\1\}",
    flags=re.S,
)

# Common LaTeX macro normalizations for matplotlib mathtext compatibility
_SIMPLE_SUBS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\\displaystyle\b"), ""),
    (re.compile(r"\\textstyle\b"), ""),
    (re.compile(r"\\scriptstyle\b"), ""),
    (re.compile(r"\\limits\b"), ""),
    (re.compile(r"\\nolimits\b"), ""),
    (re.compile(r"\\dfrac\b"), r"\\frac"),
    (re.compile(r"\\tfrac\b"), r"\\frac"),
    (re.compile(r"\\cfrac\b"), r"\\frac"),
    (re.compile(r"\\binom\{([^{}]*)\}\{([^{}]*)\}"), r"\\left(\\frac{\1}{\2}\\right)"),
    (re.compile(r"\\bm\s*\{"), r"\\mathbf{"),
    (re.compile(r"\\boldsymbol\s*\{"), r"\\mathbf{"),
    (re.compile(r"\\textbf\s*\{"), r"\\mathbf{"),
    (re.compile(r"\\textit\s*\{"), r"\\mathit{"),
    (re.compile(r"\\operatorname\*?\s*\{"), r"\\mathrm{"),
    (re.compile(r"\\text\s*\{"), r"\\mathrm{"),
    (re.compile(r"\\mbox\s*\{"), r"\\mathrm{"),
    (re.compile(r"\\implies\b"), r"\\Rightarrow"),
    (re.compile(r"\\iff\b"), r"\\Leftrightarrow"),
    (re.compile(r"\\impliedby\b"), r"\\Leftarrow"),
    (re.compile(r"\\to\b"), r"\\rightarrow"),
    (re.compile(r"\\mapsto\b"), r"\\rightarrow"),
    (re.compile(r"\\land\b"), r"\\wedge"),
    (re.compile(r"\\lor\b"), r"\\vee"),
    (re.compile(r"\\lnot\b"), r"\\neg"),
    (re.compile(r"\\leqslant\b"), r"\\leq"),
    (re.compile(r"\\geqslant\b"), r"\\geq"),
    (re.compile(r"\\le\b"), r"\\leq"),
    (re.compile(r"\\ge\b"), r"\\geq"),
    (re.compile(r"\\ne\b"), r"\\neq"),
    (re.compile(r"\\varnothing\b"), r"\\emptyset"),
    (re.compile(r"\\varepsilon\b"), r"\\epsilon"),
    (re.compile(r"\\varphi\b"), r"\\phi"),
    (re.compile(r"\\vartheta\b"), r"\\theta"),
    (re.compile(r"\\varrho\b"), r"\\rho"),
    (re.compile(r"\\ldots\b"), r"\\cdots"),
    (re.compile(r"\\dots\b"), r"\\cdots"),
    (re.compile(r"\\cdotp\b"), r"\\cdot"),
    (re.compile(r"\\quad\b"), r"\\ \\ "),
    (re.compile(r"\\qquad\b"), r"\\ \\ \\ \\ "),
    (re.compile(r"\\[,;:!]"), r"\\ "),
    (re.compile(r"\\(?:big|Big|bigg|Bigg)[lr]?(?=[\(\)\[\]\|\\\{])"), ""),
    (re.compile(r"\\left\."), ""),
    (re.compile(r"\\right\."), ""),
    (re.compile(r"\\tag\{[^}]*\}"), ""),
    (re.compile(r"\\label\{[^}]*\}"), ""),
    (re.compile(r"\\nonumber\b"), ""),
    (re.compile(r"\\notag\b"), ""),
]

_CJK_RE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")


def _escape_spaces_inside_mathrm(expr: str) -> str:
    """Replace spaces inside \\mathrm{...} with \\  so mathtext preserves word spacing."""
    out: list[str] = []
    i = 0
    n = len(expr)
    token = r"\mathrm{"
    while i < n:
        idx = expr.find(token, i)
        if idx == -1:
            out.append(expr[i:])
            break
        out.append(expr[i:idx + len(token)])
        j = idx + len(token)
        depth = 1
        inner: list[str] = []
        while j < n and depth > 0:
            ch = expr[j]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            inner.append(ch)
            j += 1
        body = "".join(inner).replace(" ", r"\ ")
        out.append(body)
        if j < n and expr[j] == "}":
            out.append("}")
            i = j + 1
        else:
            i = j
    return "".join(out)


def _normalize_single_expr(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith("$") and s.endswith("$") and len(s) >= 2:
        s = s[1:-1].strip()
    elif s.startswith(r"\[") and s.endswith(r"\]") and len(s) >= 4:
        s = s[2:-2].strip()
    elif s.startswith(r"\(") and s.endswith(r"\)") and len(s) >= 4:
        s = s[2:-2].strip()
    for pat, repl in _SIMPLE_SUBS:
        s = pat.sub(repl, s)
    s = _escape_spaces_inside_mathrm(s)
    # Strip leftover alignment & outside environments
    s = re.sub(r"(?<!\\)&", r"\\ ", s)
    return s.strip()


def _render_single_mathtext_rgba(
    expr: str,
    *,
    fontsize: float,
    fg_rgb: tuple[int, int, int],
    dpi: int,
) -> Image.Image | None:
    """Render one normalized math expression to a tightly cropped RGBA PIL image."""
    parser, FontProperties = _ensure_mathtext()
    if parser is None or FontProperties is None:
        return None
    norm = _normalize_single_expr(expr)
    if not norm:
        return None

    # Use 2x supersampling for crisp subpixel anti-aliasing on Windows HiDPI screens
    ss = 2
    render_dpi = max(96, dpi * ss)
    prop = FontProperties(size=fontsize)
    try:
        parsed = parser.parse(f"${norm}$", dpi=render_dpi, prop=prop)
    except Exception:
        # Retry with \left / \right stripped if unbalanced delimiters caused parse failure
        try:
            fallback = norm.replace(r"\left", "").replace(r"\right", "")
            parsed = parser.parse(f"${fallback}$", dpi=render_dpi, prop=prop)
        except Exception:
            return None

    import numpy as np

    ft_img = getattr(parsed, "image", None)
    if ft_img is None:
        ft_img = parsed[0] if isinstance(parsed, tuple) and len(parsed) >= 1 else None
    if ft_img is None:
        return None
    arr = np.asarray(ft_img)  # uint8 alpha mask (H, W)
    if arr.ndim != 2 or arr.size == 0:
        return None
    h, w = arr.shape[:2]
    if h == 0 or w == 0:
        return None

    alpha = Image.fromarray(arr.astype("uint8"), mode="L")
    # Build solid foreground image with exact anti-aliased alpha mask
    rgba = Image.new("RGBA", (w, h), (*fg_rgb, 0))
    solid = Image.new("RGBA", (w, h), (*fg_rgb, 255))
    rgba = Image.composite(solid, rgba, alpha)

    bbox = alpha.getbbox()
    if bbox is not None:
        pad = 2 * ss
        x0 = max(0, bbox[0] - pad)
        y0 = max(0, bbox[1] - pad)
        x1 = min(w, bbox[2] + pad)
        y1 = min(h, bbox[3] + pad)
        rgba = rgba.crop((x0, y0, x1, y1))

    out_w = max(1, round(rgba.width / ss))
    out_h = max(1, round(rgba.height / ss))
    return rgba.resize((out_w, out_h), Image.Resampling.LANCZOS)


def _render_cjk_mixed_line_rgba(
    raw: str,
    *,
    fontsize: float,
    fg_rgb: tuple[int, int, int],
    dpi: int,
) -> Image.Image | None:
    """Render formulas containing CJK text (e.g., \\text{流量}) using custom mathtext rm=Microsoft YaHei."""
    try:
        import matplotlib
        import numpy as np
        from matplotlib.font_manager import FontProperties
        from matplotlib.mathtext import MathTextParser
    except Exception:
        return None

    norm = _normalize_single_expr(raw)
    if not norm:
        return None
    # Wrap bare CJK characters outside \mathrm{...} into \mathrm{...} so rm font renders them cleanly
    def _wrap_bare_cjk(expr: str) -> str:
        # Keep existing \mathrm{...} intact while wrapping standalone CJK runs
        parts = re.split(r"(\\mathrm\{[^{}]*\})", expr)
        out: list[str] = []
        for p in parts:
            if p.startswith(r"\mathrm{"):
                out.append(p)
            else:
                out.append(re.sub(r"([\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+)", r"\\mathrm{\1}", p))
        return "".join(out)

    norm_cjk = _wrap_bare_cjk(norm)
    ss = 2
    render_dpi = max(96, dpi * ss)
    prop = FontProperties(size=fontsize, math_fontfamily="custom")
    try:
        with matplotlib.rc_context({
            "mathtext.fontset": "custom",
            "mathtext.rm": "Microsoft YaHei",
            "mathtext.it": "STIXGeneral:italic",
            "mathtext.bf": "STIXGeneral:bold",
            "mathtext.sf": "Microsoft YaHei",
            "mathtext.default": "it",
        }):
            cjk_parser = MathTextParser("agg")
            parsed = cjk_parser.parse(f"${norm_cjk}$", dpi=render_dpi, prop=prop)
    except Exception:
        return None

    ft_img = getattr(parsed, "image", None)
    if ft_img is None:
        return None
    arr = np.asarray(ft_img)
    if arr.ndim != 2 or arr.size == 0:
        return None
    h, w = arr.shape[:2]
    alpha = Image.fromarray(arr.astype("uint8"), mode="L")
    rgba = Image.new("RGBA", (w, h), (*fg_rgb, 0))
    solid = Image.new("RGBA", (w, h), (*fg_rgb, 255))
    rgba = Image.composite(solid, rgba, alpha)
    bbox = alpha.getbbox()
    if bbox is not None:
        pad = 2 * ss
        rgba = rgba.crop((max(0, bbox[0] - pad), max(0, bbox[1] - pad), min(w, bbox[2] + pad), min(h, bbox[3] + pad)))
    out_w = max(1, round(rgba.width / ss))
    out_h = max(1, round(rgba.height / ss))
    return rgba.resize((out_w, out_h), Image.Resampling.LANCZOS)


def _render_line_auto(
    expr: str,
    *,
    fontsize: float,
    fg_rgb: tuple[int, int, int],
    dpi: int,
) -> Image.Image | None:
    if _CJK_RE.search(expr):
        img = _render_cjk_mixed_line_rgba(expr, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
        if img is not None:
            return img
    return _render_single_mathtext_rgba(expr, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)


def _render_matrix_or_env(
    raw: str,
    *,
    fontsize: float,
    fg_rgb: tuple[int, int, int],
    dpi: int,
) -> Image.Image | None:
    """Handle multi-line aligned/cases/matrix environments by composing per-line/cell mathtext images."""
    s = raw.strip()
    if s.startswith("$$") and s.endswith("$$"):
        s = s[2:-2].strip()
    elif s.startswith(r"\[") and s.endswith(r"\]"):
        s = s[2:-2].strip()

    m = _ENV_RE.match(s)
    if not m:
        # Handle inline/prefixed environments such as `f(x) = \begin{cases}...\end{cases}`
        # or `A = \begin{bmatrix}...\end{bmatrix}, v = ...` by composing segments horizontally!
        em = _INLINE_ENV_SEARCH_RE.search(s)
        if em:
            parts: list[Image.Image] = []
            pos = 0
            for match in _INLINE_ENV_SEARCH_RE.finditer(s):
                before = s[pos:match.start()].strip()
                if before:
                    im_b = _render_line_auto(before, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
                    if im_b is None:
                        return None
                    parts.append(im_b)
                im_env = _render_matrix_or_env(match.group(0), fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
                if im_env is None:
                    return None
                parts.append(im_env)
                pos = match.end()
            after = s[pos:].strip()
            if after:
                # Trim leading comma/punctuation cleanly so mathtext parses `, v = ...` nicely
                im_a = _render_line_auto(after, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
                if im_a is None:
                    return None
                parts.append(im_a)
            if parts:
                gap = max(4, round(dpi * 0.05))
                w = sum(im.width for im in parts) + gap * (len(parts) - 1)
                h = max(im.height for im in parts)
                canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                x = 0
                for im in parts:
                    canvas.alpha_composite(im, (x, (h - im.height) // 2))
                    x += im.width + gap
                return canvas

        # Plain multi-line display formula separated by \\
        if r"\\" in s:
            lines = [ln.strip() for ln in re.split(r"\\\\(?:\[[^\]]*\])?", s) if ln.strip()]
            if len(lines) > 1:
                imgs = [_render_matrix_or_env(ln, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi) for ln in lines]
                imgs = [im for im in imgs if im is not None]
                if not imgs:
                    return None
                gap = max(4, round(dpi * 0.06))
                w = max(im.width for im in imgs)
                h = sum(im.height for im in imgs) + gap * (len(imgs) - 1)
                canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                y = 0
                for im in imgs:
                    canvas.alpha_composite(im, ((w - im.width) // 2, y))
                    y += im.height + gap
                return canvas
        return _render_line_auto(s, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)

    env = m.group(1)
    body = m.group(2).strip()
    row_strs = [r.strip() for r in re.split(r"\\\\(?:\[[^\]]*\])?", body) if r.strip()]
    if not row_strs:
        return None

    # Aligned / gather / equation / split
    if env.startswith(("align", "gather", "equation", "split")):
        imgs: list[Image.Image] = []
        for r in row_strs:
            clean_r = re.sub(r"(?<!\\)&", r"\\ ", r)
            im = _render_line_auto(clean_r, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
            if im is None:
                return None
            imgs.append(im)
        gap = max(5, round(dpi * 0.07))
        w = max(im.width for im in imgs)
        h = sum(im.height for im in imgs) + gap * (len(imgs) - 1)
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        y = 0
        for im in imgs:
            canvas.alpha_composite(im, (0, y))
            y += im.height + gap
        return canvas

    # Cases or Matrix environments: render cell grid
    grid: list[list[Image.Image]] = []
    max_cols = 0
    for r in row_strs:
        cells = [c.strip() for c in re.split(r"(?<!\\)&", r)]
        row_imgs: list[Image.Image] = []
        for c in cells:
            if not c:
                row_imgs.append(Image.new("RGBA", (4, 4), (0, 0, 0, 0)))
            else:
                im = _render_line_auto(c, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
                if im is None:
                    return None
                row_imgs.append(im)
        max_cols = max(max_cols, len(row_imgs))
        grid.append(row_imgs)

    col_w = [0] * max_cols
    row_h = [0] * len(grid)
    for ri, row in enumerate(grid):
        for ci, im in enumerate(row):
            col_w[ci] = max(col_w[ci], im.width)
            row_h[ri] = max(row_h[ri], im.height)

    col_gap = max(10, round(dpi * 0.14))
    row_gap = max(5, round(dpi * 0.07))
    inner_w = sum(col_w) + col_gap * max(0, max_cols - 1)
    inner_h = sum(row_h) + row_gap * max(0, len(grid) - 1)

    brace_w = max(10, round(dpi * 0.13)) if env != "matrix" else 0
    left_pad = brace_w + (4 if brace_w else 0)
    right_pad = (brace_w + 4) if env in ("pmatrix", "bmatrix", "vmatrix", "Bmatrix", "Vmatrix") else 2
    total_w = left_pad + inner_w + right_pad
    total_h = inner_h + 6
    canvas = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    stroke_col = (*fg_rgb, 235)
    lw = max(1, round(dpi / 80))

    y = 3
    for ri, row in enumerate(grid):
        x = left_pad
        for ci, im in enumerate(row):
            cx = x if env == "cases" else x + (col_w[ci] - im.width) // 2
            cy = y + (row_h[ri] - im.height) // 2
            canvas.alpha_composite(im, (cx, cy))
            x += col_w[ci] + col_gap
        y += row_h[ri] + row_gap

    # Draw surrounding delimiters
    top_y, bot_y = 2, total_h - 3
    mid_y = (top_y + bot_y) // 2
    if env == "cases":
        bx = left_pad - 3
        draw.line([(bx, top_y), (bx - 4, top_y + 4), (bx - 4, mid_y - 3), (bx - 8, mid_y)], fill=stroke_col, width=lw)
        draw.line([(bx - 8, mid_y), (bx - 4, mid_y + 3), (bx - 4, bot_y - 4), (bx, bot_y)], fill=stroke_col, width=lw)
    elif env == "bmatrix":
        lx, rx = 3, total_w - 4
        cap = max(4, brace_w // 2)
        draw.line([(lx + cap, top_y), (lx, top_y), (lx, bot_y), (lx + cap, bot_y)], fill=stroke_col, width=lw)
        draw.line([(rx - cap, top_y), (rx, top_y), (rx, bot_y), (rx - cap, bot_y)], fill=stroke_col, width=lw)
    elif env == "pmatrix":
        draw.arc([2, top_y, brace_w + 6, bot_y], start=105, end=255, fill=stroke_col, width=lw)
        draw.arc([total_w - brace_w - 8, top_y, total_w - 2, bot_y], start=285, end=75, fill=stroke_col, width=lw)
    elif env == "vmatrix":
        lx, rx = brace_w // 2 + 2, total_w - brace_w // 2 - 2
        draw.line([(lx, top_y), (lx, bot_y)], fill=stroke_col, width=lw)
        draw.line([(rx, top_y), (rx, bot_y)], fill=stroke_col, width=lw)
    elif env == "Vmatrix":
        lx, rx = 3, total_w - 4
        draw.line([(lx, top_y), (lx, bot_y)], fill=stroke_col, width=lw)
        draw.line([(lx + 3, top_y), (lx + 3, bot_y)], fill=stroke_col, width=lw)
        draw.line([(rx, top_y), (rx, bot_y)], fill=stroke_col, width=lw)
        draw.line([(rx - 3, top_y), (rx - 3, bot_y)], fill=stroke_col, width=lw)
    elif env == "Bmatrix":
        bx, rx = left_pad - 3, total_w - right_pad + 3
        draw.line([(bx, top_y), (bx - 4, top_y + 4), (bx - 4, mid_y - 3), (bx - 7, mid_y), (bx - 4, mid_y + 3), (bx - 4, bot_y - 4), (bx, bot_y)], fill=stroke_col, width=lw)
        draw.line([(rx, top_y), (rx + 4, top_y + 4), (rx + 4, mid_y - 3), (rx + 7, mid_y), (rx + 4, mid_y + 3), (rx + 4, bot_y - 4), (rx, bot_y)], fill=stroke_col, width=lw)

    return canvas


def render_latex_pil(
    expr: str,
    *,
    display: bool = False,
    fontsize: float = 10.5,
    fg_hex: str = "#14181F",
    dpi: int = 96,
    max_width: int = 0,
) -> Image.Image | None:
    """Render LaTeX math into a cached RGBA PIL Image (or None on parse failure)."""
    clean = (expr or "").strip()
    if not clean:
        return None
    key = (clean, bool(display), round(float(fontsize), 1), fg_hex.upper(), int(dpi))
    with _CACHE_LOCK:
        if key in _IMG_CACHE:
            _IMG_CACHE.move_to_end(key)
            base_img = _IMG_CACHE[key]
        else:
            base_img = None
            missed = True
    if "missed" in locals():
        fg_rgb = _hex_to_rgb(fg_hex)
        if display or _ENV_RE.match(clean) or _INLINE_ENV_SEARCH_RE.search(clean) or r"\\" in clean:
            base_img = _render_matrix_or_env(clean, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
        else:
            base_img = _render_line_auto(clean, fontsize=fontsize, fg_rgb=fg_rgb, dpi=dpi)
        with _CACHE_LOCK:
            _IMG_CACHE[key] = base_img
            while len(_IMG_CACHE) > _MAX_CACHE:
                _IMG_CACHE.popitem(last=False)

    if base_img is None:
        return None
    if max_width > 20 and base_img.width > max_width:
        ratio = max_width / float(base_img.width)
        new_h = max(1, round(base_img.height * ratio))
        return base_img.resize((max_width, new_h), Image.Resampling.LANCZOS)
    return base_img


def render_latex_photo(
    master: tk.Misc,
    expr: str,
    *,
    display: bool = False,
    fontsize: float = 10.5,
    fg_hex: str = "#14181F",
    bg_hex: str = "#FFFFFF",
    dpi: int = 96,
    max_width: int = 0,
) -> tuple[tk.PhotoImage, int, int] | None:
    """Composite a rendered LaTeX formula onto `bg_hex` and return `(PhotoImage, w, h)`."""
    rgba = render_latex_pil(
        expr,
        display=display,
        fontsize=fontsize,
        fg_hex=fg_hex,
        dpi=dpi,
        max_width=max_width,
    )
    if rgba is None:
        return None
    bg_rgb = _hex_to_rgb(bg_hex)
    flat = Image.new("RGB", rgba.size, bg_rgb)
    flat.paste(rgba, (0, 0), rgba)
    photo = ImageTk.PhotoImage(flat, master=master)
    return photo, flat.width, flat.height


_FALLBACK_SYMBOLS = {
    r"\alpha": "α", r"\beta": "β", r"\gamma": "γ", r"\delta": "δ", r"\epsilon": "ε",
    r"\varepsilon": "ε", r"\zeta": "ζ", r"\eta": "η", r"\theta": "θ", r"\lambda": "λ",
    r"\mu": "μ", r"\nu": "ν", r"\xi": "ξ", r"\pi": "π", r"\rho": "ρ", r"\sigma": "σ",
    r"\tau": "τ", r"\phi": "φ", r"\varphi": "φ", r"\chi": "χ", r"\psi": "ψ", r"\omega": "ω",
    r"\Gamma": "Γ", r"\Delta": "Δ", r"\Theta": "Θ", r"\Lambda": "Λ", r"\Pi": "Π",
    r"\Sigma": "Σ", r"\Phi": "Φ", r"\Psi": "Ψ", r"\Omega": "Ω",
    r"\times": "×", r"\cdot": "·", r"\pm": "±", r"\mp": "∓", r"\div": "÷",
    r"\leq": "≤", r"\le": "≤", r"\geq": "≥", r"\ge": "≥", r"\neq": "≠", r"\ne": "≠",
    r"\approx": "≈", r"\equiv": "≡", r"\sim": "∼", r"\propto": "∝", r"\infty": "∞",
    r"\partial": "∂", r"\nabla": "∇", r"\sum": "∑", r"\prod": "∏", r"\int": "∫",
    r"\rightarrow": "→", r"\to": "→", r"\leftarrow": "←", r"\Rightarrow": "⇒",
    r"\Leftrightarrow": "⇔", r"\in": "∈", r"\notin": "∉", r"\subset": "⊂",
    r"\forall": "∀", r"\exists": "∃", r"\emptyset": "∅", r"\sqrt": "√",
}


def prettify_latex_fallback(expr: str) -> str:
    """Readable Unicode math string used while streaming or if mathtext fails."""
    s = (expr or "").strip()
    for pat, repl in _FALLBACK_SYMBOLS.items():
        s = re.sub(re.escape(pat) + r"(?![A-Za-z])", repl, s)
    s = re.sub(r"\\(?:mathrm|text|mathbf|mathit|operatorname)\{([^{}]*)\}", r"\1", s)
    return s


def looks_like_inline_math(inner: str) -> bool:
    """Filter out accidental currency pairs like '$100 ... $200' while keeping genuine inline LaTeX."""
    s = (inner or "").strip()
    if not s or len(s) > 240:
        return False
    # Reject prose sentences with Chinese sentence punctuation unless containing explicit LaTeX backslash commands
    if "\\" not in s and any(ch in s for ch in ("。", "！", "？", "；")):
        return False
    # Single variable, Greek, superscript/subscript, operator, or LaTeX command
    if any(ch in s for ch in ("\\", "^", "_", "=", "+", "-", "*", "/", "<", ">", "{", "}", "(", ")", "[", "]", "|")):
        return True
    if len(s) <= 8 and re.match(r"^[A-Za-z0-9.,'\s]+$", s):
        return True
    return False
