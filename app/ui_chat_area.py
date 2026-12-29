"""Authentic WeChat-style scrollable chat area with clickable file links, context menu, and inline images."""
from __future__ import annotations

from bisect import bisect_right
import ctypes
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont, ttk
from typing import Callable
from urllib.parse import unquote
import webbrowser

_REDRAW_LOCK_DEPTH: dict[int, int] = {}
_WIN_USER32 = None
if sys.platform == "win32":
    try:
        from ctypes import wintypes as _wintypes
        _WIN_USER32 = ctypes.windll.user32
        _WIN_USER32.SendMessageW.argtypes = [_wintypes.HWND, _wintypes.UINT, _wintypes.WPARAM, _wintypes.LPARAM]
        _WIN_USER32.SendMessageW.restype = ctypes.c_ssize_t
        _WIN_USER32.RedrawWindow.argtypes = [_wintypes.HWND, ctypes.c_void_p, _wintypes.HRGN, _wintypes.UINT]
        _WIN_USER32.RedrawWindow.restype = _wintypes.BOOL
    except Exception:
        _WIN_USER32 = None


def lock_child_redraw(widget: tk.Misc, lock: bool) -> None:
    """Suppress/flush Win32 painting on a child HWND (never call on a top-level DWM frame)."""
    if _WIN_USER32 is None:
        return
    try:
        if not widget.winfo_exists():
            return
        hwnd = int(widget.winfo_id())
        if not hwnd:
            return
        if lock:
            depth = _REDRAW_LOCK_DEPTH.get(hwnd, 0) + 1
            _REDRAW_LOCK_DEPTH[hwnd] = depth
            if depth == 1:
                _WIN_USER32.SendMessageW(hwnd, 0x000B, 0, 0)  # WM_SETREDRAW = 0
        else:
            depth = _REDRAW_LOCK_DEPTH.get(hwnd, 0) - 1
            if depth <= 0:
                _REDRAW_LOCK_DEPTH.pop(hwnd, None)
                _WIN_USER32.SendMessageW(hwnd, 0x000B, 1, 0)  # WM_SETREDRAW = 1
                # RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW
                _WIN_USER32.RedrawWindow(hwnd, None, None, 0x0185)
            else:
                _REDRAW_LOCK_DEPTH[hwnd] = depth
    except Exception:
        pass

from tkwebui import PALETTE, ThemedMenu, Tooltip
from tkwebui.core import _cached_patch as _tkwebui_cached_patch
from tkwebui.tcl_bridge import additive_styles as _tkwebui_additive_styles

from .latex_render import looks_like_inline_math, prettify_latex_fallback, render_latex_photo
from .markdown_render import MdBlock, parse_markdown_blocks
from .models import ENGINE_META, IMAGE_EXTS, ChatMessage, Employee, read_image_path
from .paths import get_app_dir, resolve_engine_avatar, resolve_user_avatar
from .ui_icons import (
    make_avatar,
    make_bubble_corners,
    make_emoji_photo,
    make_file_badge_icon,
    make_inline_thumbnail,
    request_read_preview,
    vector_icon,
)


CHAT_BG = "#F5F5F5"
USER_BUBBLE = "#95EC69"
USER_BORDER = "#83D958"
AGENT_BUBBLE = "#FFFFFF"
AGENT_BORDER = "#E5E7EB"
ERROR_BUBBLE = "#FFF5F5"
ERROR_BORDER = "#F3B6B6"
CODE_BG = "#F2F4F8"
USER_CODE_BG = "#84DF58"

CODE_EXTS = {
    ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".cpp", ".c", ".h", ".rs", ".go",
    ".java", ".sh", ".ps1", ".bat", ".yaml", ".yml", ".toml", ".sql", ".xml", ".ini",
}


@dataclass
class LinkTarget:
    kind: str  # "image" | "file" | "dir" | "url"
    label: str
    target: str  # resolved local path or URL
    badge_kind: str  # py | md | img | json | dir | url | code | file
    exists: bool = True


def open_path_default(path: str) -> bool:
    p = Path(path)
    if not p.exists():
        return False
    try:
        if sys.platform == "win32":
            os.startfile(str(p))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
        return True
    except Exception:
        return False


def _win_reveal_via_shell(norm_path: str) -> bool:
    """Use Win32 SHOpenFolderAndSelectItems (immune to spaces, commas, quotes, and explorer /select parsing bugs)."""
    from ctypes import wintypes

    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.SHOpenFolderAndSelectItems.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    shell32.ILFree.argtypes = [ctypes.c_void_p]
    shell32.ILFree.restype = None

    co_hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    need_uninit = co_hr in (0, 1)  # S_OK or S_FALSE
    pidl = None
    try:
        pidl = shell32.ILCreateFromPathW(norm_path)
        if not pidl:
            return False
        hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        return hr >= 0
    finally:
        if pidl:
            shell32.ILFree(pidl)
        if need_uninit:
            ole32.CoUninitialize()


def reveal_in_explorer(path: str) -> bool:
    p = Path(path)
    existed = p.exists()
    target = p if existed else p.parent
    if not target.exists():
        return False
    try:
        if sys.platform == "win32":
            norm = os.path.normpath(os.path.abspath(str(target)))
            is_drive_root = (len(norm) <= 3 and norm.endswith(":\\"))
            if is_drive_root or (not existed and target.is_dir()):
                os.startfile(norm)
                return True

            # Run Win32 Shell COM call on an STA worker thread so Tk's main loop never blocks or clashes on COM apartment
            def _worker() -> None:
                ok = False
                try:
                    ok = _win_reveal_via_shell(norm)
                except Exception:
                    ok = False
                if not ok:
                    try:
                        # Raw command string puts quotes strictly AFTER `/select,` (never `"/select,..."`!)
                        subprocess.Popen(f'explorer.exe /select,"{norm}"')
                    except Exception:
                        try:
                            os.startfile(str(target.parent if target.is_file() else target))
                        except Exception:
                            pass

            threading.Thread(target=_worker, name="WinRevealExplorer", daemon=True).start()
            return True
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)] if p.is_file() else ["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(p.parent if p.is_file() else target)])
        return True
    except Exception:
        return False


def copy_file_to_clipboard(path: str) -> bool:
    """Copy a local file or folder into the OS clipboard as a real file object (CF_HDROP on Windows)."""
    p = Path(path)
    if not p.exists():
        return False
    norm = os.path.normpath(os.path.abspath(str(p)))
    if sys.platform != "win32":
        return False
    try:
        from ctypes import wintypes

        CF_HDROP = 15
        GMEM_MOVEABLE = 0x0002
        GMEM_ZEROINIT = 0x0040
        DROPEFFECT_COPY = 1

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterClipboardFormatW.restype = wintypes.UINT

        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalFree.restype = wintypes.HGLOBAL

        # DROPFILES header (20 bytes: pFiles=20, pt=(0,0), fNC=0, fWide=1) + UTF-16LE path + double NUL
        drop_payload = struct.pack("<IIIII", 20, 0, 0, 0, 1) + norm.encode("utf-16-le") + b"\x00\x00\x00\x00"
        effect_payload = struct.pack("<I", DROPEFFECT_COPY)

        def _alloc_global(data: bytes) -> int:
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(data))
            if not hmem:
                return 0
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return 0
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hmem)
            return int(hmem)

        h_drop = _alloc_global(drop_payload)
        if not h_drop:
            return False
        h_eff = _alloc_global(effect_payload)

        opened = False
        for _ in range(10):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.015)
        if not opened:
            kernel32.GlobalFree(h_drop)
            if h_eff:
                kernel32.GlobalFree(h_eff)
            return False

        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(CF_HDROP, h_drop):
                kernel32.GlobalFree(h_drop)
                if h_eff:
                    kernel32.GlobalFree(h_eff)
                return False
            # Clipboard now owns h_drop
            if h_eff:
                cf_eff = user32.RegisterClipboardFormatW("Preferred DropEffect")
                if not cf_eff or not user32.SetClipboardData(cf_eff, h_eff):
                    kernel32.GlobalFree(h_eff)
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


def _badge_kind_for(path: Path, is_dir: bool) -> str:
    if is_dir:
        return "dir"
    ext = path.suffix.lower()
    if ext == ".py":
        return "py"
    if ext in (".md", ".markdown"):
        return "md"
    if ext in IMAGE_EXTS:
        return "img"
    if ext == ".json":
        return "json"
    if ext in CODE_EXTS:
        return "code"
    return "file"


_PATH_STAT_CACHE: dict[str, tuple[float, bool, bool]] = {}


def _cached_exists_isdir(p: Path) -> tuple[bool, bool]:
    key = str(p)
    now = time.monotonic()
    hit = _PATH_STAT_CACHE.get(key)
    if hit is not None and (now - hit[0]) < 5.0:
        return hit[1], hit[2]
    try:
        ex = p.exists()
        isd = p.is_dir() if ex else False
    except OSError:
        ex, isd = False, False
    if len(_PATH_STAT_CACHE) > 512:
        _PATH_STAT_CACHE.clear()
    _PATH_STAT_CACHE[key] = (now, ex, isd)
    return ex, isd


def _resolve_target(
    raw_target: str,
    label: str,
    workdir: str,
    extra_workdirs: list[str] | None = None,
) -> LinkTarget | None:
    tgt = (raw_target or "").strip().strip("<>\"'")
    if not tgt:
        return None
    if re.match(r"^https?://", tgt, flags=re.IGNORECASE):
        return LinkTarget(kind="url", label=label or tgt, target=tgt, badge_kind="url", exists=True)

    path_str = tgt
    if path_str.lower().startswith("file://"):
        path_str = unquote(path_str[7:])
        if path_str.startswith("/") and len(path_str) >= 3 and path_str[2] == ":":
            path_str = path_str[1:]
    else:
        path_str = unquote(path_str)

    # Strip trailing #L12-L34 or :12:5 line anchors
    path_str = re.sub(r"#L\d+(?:-L?\d+)?$", "", path_str)
    path_str = re.sub(r"(?<=[^\\/:]):\d+(?::\d+)?$", "", path_str)

    cand = Path(path_str)
    resolved: Path | None = None
    exists = False
    is_dir = False
    if cand.is_absolute():
        resolved = cand
        exists, is_dir = _cached_exists_isdir(resolved)
    else:
        bases = [workdir, *(extra_workdirs or []), str(get_app_dir())]
        for base in bases:
            if base:
                attempt = Path(base) / cand
                ex, isd = _cached_exists_isdir(attempt)
                if ex:
                    resolved, exists, is_dir = attempt, True, isd
                    break
        if resolved is None and workdir:
            resolved = Path(workdir) / cand
        elif resolved is None:
            resolved = cand
            exists, is_dir = _cached_exists_isdir(resolved)
    ext = resolved.suffix.lower()
    if ext in IMAGE_EXTS:
        kind = "image"
    elif is_dir:
        kind = "dir"
    else:
        kind = "file"

    display = (label or "").strip() or resolved.name or str(resolved)
    return LinkTarget(
        kind=kind,
        label=display,
        target=str(resolved),
        badge_kind=_badge_kind_for(resolved, is_dir),
        exists=exists,
    )


# Strip zero-width emoji variation selectors (U+FE0E/U+FE0F) that trigger 140ms+ Win32 Tk font-fallback scans
_VS_STRIP_RE = re.compile(r"[\uFE0E\uFE0F]")
# Match supplementary-plane emoji & common color-emoji BMP symbols so they render as cached PIL color PhotoImages
# instead of triggering 370-535ms Tcl/Tk 8.6 Win32 GDI font enumeration stalls on Windows!
_SMP_EMOJI_RE = re.compile(r"([\U00010000-\U0010FFFF]|[\u2600-\u26FF\u2700-\u27BF])")

# Match Markdown images, links, inline code, inline LaTeX math, bold, strike, italic, URLs, Windows paths, and @mentions
_INLINE_RE = re.compile(
    r"(!\[[^\]]*\]\([^)\n]+\))"
    r"|(\[[^\]]+\]\([^)\n]+\))"
    r"|(`[^`\n]+`)"
    r"|(\\\([^\n]+?\\\))"
    r"|(\$\$[^$\n]+?\$\$)"
    r"|((?<!\\)(?<![A-Za-z0-9$])\$(?!\s)(?:[^$\n\\]|\\.)+?(?<!\s)\$(?![0-9A-Za-z]))"
    r"|(\*\*(?=\S)(?:[^*\n]|(?<!\*)\*(?!\*))+?(?<=\S)\*\*)"
    r"|(~~(?=\S)[^~\n]+?(?<=\S)~~)"
    r"|((?<![A-Za-z0-9_*])\*(?=\S)[^*\n]+?(?<=\S)\*(?![A-Za-z0-9_*]))"
    r"|(https?://[^\s<>\)\]\u4e00-\u9fff]+)"
    r"|([A-Za-z]:[\\/][^\s<>\"'|?*\]\)\u3000-\u303f\uff00-\uffef]+)"
    r"|(@[\w\u4e00-\u9fff\-]+)"
)


def _strip_md_syntax_for_measure(text: str) -> str:
    """Approximate visible plain text length of Markdown for column width estimation."""
    s = re.sub(r"!?\[([^\]]+)\]\([^)]+\)", r"\1", text)
    s = re.sub(r"[`*~]", "", s)
    return s


_VOICE_HDR_RE = re.compile(r"(?m)^\s*(?:\*\*)?[\[【]\s*语音播报\s*[\]】](?:\*\*)?\s*[:：]?\s*")
_FULL_HDR_RE = re.compile(r"(?m)^\s*(?:\*\*)?[\[【]\s*完整回复\s*[\]】](?:\*\*)?\s*[:：]?\s*")


_WORK_SEC_RE = re.compile(r"(?:^|[\s·])(\d+(?:\.\d+)?)s(?=$|[\s·])")


def _parse_work_seconds(meta: str, timestamp: str, is_streaming: bool) -> float | None:
    if meta:
        m = _WORK_SEC_RE.search(meta)
        if m:
            try:
                return max(0.0, float(m.group(1)))
            except ValueError:
                pass
    if is_streaming and timestamp:
        try:
            dt = datetime.fromisoformat(timestamp.strip().replace(" ", "T"))
            return max(0.0, (datetime.now() - dt).total_seconds())
        except Exception:
            pass
    return None


def _format_work_duration(sec: float | None) -> str:
    if sec is None:
        return ""
    if sec < 1.0:
        return f"{sec:.1f}s" if sec >= 0.1 else "<1s"
    total_s = int(round(sec))
    if total_s < 60:
        return f"{total_s}s"
    m, rem_s = divmod(total_s, 60)
    if m < 60:
        return f"{m}m {rem_s}s" if rem_s else f"{m}m"
    h, rem_m = divmod(m, 60)
    return f"{h}h {rem_m}m" if rem_m else f"{h}h"


def _classify_tool_category(title: str, name: str = "") -> str:
    verb = title.split("  ", 1)[0].strip() if "  " in title else ""
    low_n = (name or "").strip().lower()
    if verb in ("读取", "浏览", "查找", "检索") or low_n in (
        "read", "read_file", "view_file", "view_file_outline", "view_code_item",
        "grep", "grep_search", "glob", "list_dir", "find_by_name",
    ):
        return "查阅文件"
    if verb == "命令" or low_n in ("bash", "run_command", "shell", "powershell", "pwsh", "commandexecution", "command_execution"):
        return "运行命令"
    if verb in ("编辑", "写入") or low_n in (
        "edit", "edit_file", "write", "write_file", "filechange", "file_change",
        "apply_patch", "replace_file_content", "multi_replace_file_content",
    ):
        return "编辑文件"
    if verb in ("搜索", "抓取") or low_n in ("websearch", "web_search", "search_web", "webfetch", "read_url_content"):
        return "联网搜索"
    if verb == "询问用户" or low_n in ("askuserquestion", "ask_question", "ask_user_question", "request_user_input"):
        return "询问确认"
    if verb == "生图" or "image" in low_n:
        return "生成图片"
    if verb == "子代理" or low_n in ("agent", "task", "invoke_subagent"):
        return "子代理协作"
    if low_n in ("update_steps", "todowrite", "task_boundary"):
        return "更新进度"
    return "调用工具"


def _split_timeline_process(eff_segs: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split timeline into `(process_segs, final_segs)` around the last thinking/tool segment."""
    last_proc = -1
    for i, s in enumerate(eff_segs):
        if s.get("kind") in ("thinking", "tool"):
            last_proc = i
    if last_proc < 0:
        return [], list(eff_segs)
    return list(eff_segs[: last_proc + 1]), list(eff_segs[last_proc + 1 :])


def _summarize_process_header(
    process_segs: list[dict],
    *,
    is_streaming: bool,
    has_final_output: bool,
    work_sec: float | None,
) -> tuple[str, bool]:
    """Build compact Codex/AGY-style collapsible summary header and live-state flag."""
    think_segs = [s for s in process_segs if s.get("kind") == "thinking"]
    tool_segs = [s for s in process_segs if s.get("kind") == "tool"]
    n_tools = len(tool_segs)
    n_done = sum(1 for s in tool_segs if str(s.get("status") or "done") != "running")
    n_err = sum(1 for s in tool_segs if str(s.get("status") or "") == "error")
    think_chars = sum(len(str(s.get("text") or "").strip()) for s in think_segs)
    has_live_think = any(not bool(s.get("done", False)) for s in think_segs)
    has_running_tool = any(str(s.get("status") or "") == "running" for s in tool_segs)

    cats: list[str] = []
    for s in tool_segs:
        cat = _classify_tool_category(str(s.get("title") or ""), str(s.get("name") or ""))
        if cat not in cats:
            cats.append(cat)

    dur_txt = _format_work_duration(work_sec)
    is_live_phase = is_streaming and not has_final_output

    if is_live_phase:
        parts: list[str] = []
        if has_running_tool:
            parts.append(f"正在执行（{n_done}/{n_tools} 步）" if n_tools > 1 else "正在执行…")
        elif has_live_think:
            parts.append("思考中…")
            if n_tools:
                parts.append(f"已完成 {n_tools} 步")
            elif think_chars:
                parts.append(f"{think_chars} 字")
        else:
            parts.append(f"处理中 · {n_tools} 步" if n_tools else "思考中…")
        if dur_txt:
            parts.append(f"已进行 {dur_txt}")
        if cats:
            parts.append("、".join(cats[:3]))
        return " · ".join(parts), True

    parts = []
    if n_tools > 0:
        if dur_txt:
            parts.append(f"已工作 {dur_txt}")
        step_lbl = f"{n_tools} 步" + (f"（{n_err} 项异常）" if n_err else "")
        parts.append(step_lbl)
        if cats:
            parts.append("、".join(cats[:3]))
    else:
        if dur_txt:
            parts.append(f"已思考 {dur_txt}")
        else:
            parts.append("思考过程")
        if think_chars:
            parts.append(f"{think_chars} 字")
    return " · ".join(parts), False


def _split_voice_sections(content: str) -> tuple[str, str, bool]:
    """Return `(voice_part, full_part, is_voice_reply)` for dual-track voice replies."""
    if not content:
        return "", "", False
    m_voice = _VOICE_HDR_RE.search(content)
    if not m_voice:
        return "", "", False
    m_full = _FULL_HDR_RE.search(content, m_voice.end())
    if m_full:
        return content[m_voice.end():m_full.start()].strip(), content[m_full.end():].strip(), True
    return content[m_voice.end():].strip(), "", True


@lru_cache(maxsize=256)
def _parse_markdown_cached(raw: str) -> tuple[MdBlock, ...]:
    """Cache parsed Markdown block ASTs to skip regex parsing on switch/reflow."""
    return tuple(parse_markdown_blocks(raw))


def _bubble_style(root: tk.Misc, fill: str, border: str, surround: str, radius: int) -> str:
    """Create or reuse a native 9-slice ttk.Frame style for rounded chat bubbles (zero child Canvas HWND)."""
    r = root._root()
    styles = getattr(r, "_aichat_bubble_styles", None)
    if styles is None:
        styles = r._aichat_bubble_styles = {}
    key = (fill, border, surround, int(radius))
    existing = styles.get(key)
    if existing is not None:
        return existing
    rad = max(2, int(radius))
    name = f"AiChatBubble{len(styles)}.TFrame"
    elem = f"{name}.surface"
    style = ttk.Style(r)
    image = _tkwebui_cached_patch(r, fill, border, surround, rad, 128, 192)
    with _tkwebui_additive_styles(r):
        style.element_create(
            elem,
            "image",
            image,
            border=rad + 1,
            width=rad * 2 + 2,
            height=rad * 2 + 2,
            sticky="nsew",
            padding=0,
        )
        style.layout(name, [(elem, {"sticky": "nsew"})])
        style.configure(name, background=fill, padding=0)
    styles[key] = name
    return name


class SpeechBubble(ttk.Frame):
    """Native 9-slice rounded WeChat speech bubble (single ttk.Frame, zero extra Canvas HWND)."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        side: str,  # "left" | "right"
        fill: str,
        border: str,
        surround: str = CHAT_BG,
        body_font: tkfont.Font,
        code_font: tkfont.Font,
        bold_font: tkfont.Font,
        fonts: dict[str, tkfont.Font] | None = None,
        scale: float,
        on_open_image: Callable[[str], None],
        on_copy_text: Callable[[str], None],
        on_notify: Callable[[str, str], None],
        on_attach_wheel: Callable[[tk.Misc], None] | None = None,
        voice_expanded: bool = False,
        on_toggle_voice_expand: Callable[[bool], None] | None = None,
        tool_expanded: bool = False,
        on_toggle_tool_expand: Callable[[bool], None] | None = None,
        timeline_expand_state: dict[str, bool] | None = None,
        on_timeline_layout_changed: Callable[[], None] | None = None,
        on_atomic_update: Callable[[Callable[[], None]], None] | None = None,
        body_linespace: int | None = None,
        code_linespace: int | None = None,
        em_px: float | None = None,
    ) -> None:
        self.side = side
        self.fill = fill
        self.border = border
        self.surround = surround
        self.scale = scale
        self.px = lambda n: max(1, round(n * self.scale))
        self.radius = self.px(6)
        self.pad_x = self.px(13)
        self.pad_y = self.px(10)
        style_name = _bubble_style(master, fill, border, surround, self.radius)
        super().__init__(master, style=style_name, padding=(self.pad_x, self.pad_y))
        self.inner = self
        self._body_font = body_font
        self._code_font = code_font
        self._bold_font = bold_font
        self._body_linespace = body_linespace if body_linespace is not None else body_font.metrics("linespace")
        self._code_linespace = code_linespace if code_linespace is not None else code_font.metrics("linespace")
        self._em_px = em_px if em_px is not None else max(8.0, float(body_font.measure("汉")))
        self._fonts = fonts or {}
        self._italic_font = self._fonts.get("italic", body_font)
        self._bold_italic_font = self._fonts.get("bold_italic", bold_font)
        self._code_bold_font = self._fonts.get("code_bold", code_font)
        self._h1_font = self._fonts.get("h1", bold_font)
        self._h2_font = self._fonts.get("h2", bold_font)
        self._h3_font = self._fonts.get("h3", bold_font)
        self._h4_font = self._fonts.get("h4", bold_font)
        self._table_font = self._fonts.get("table", body_font)
        self._table_bold_font = self._fonts.get("table_bold", bold_font)
        self._table_code_font = self._fonts.get("table_code", code_font)
        self._tl_hdr_font = self._fonts.get("tl_hdr", self._table_font)
        self._tl_hdr_bold_font = self._fonts.get("tl_hdr_bold", self._table_bold_font)
        self._tl_think_body_font = self._fonts.get("tl_think_body", self._table_font)
        self._tl_code_font = self._fonts.get("tl_code", self._table_code_font)
        self._emoji_font = self._fonts.get("emoji")
        self._max_text_w = self.px(560)
        self._current_target_w = self.px(120)
        self._last_blocks: tuple[MdBlock, ...] = ()
        self._last_display_txt = ""
        self._last_is_voice_full = False
        self._on_open_image = on_open_image
        self._on_copy_text = on_copy_text
        self._on_notify = on_notify
        self._on_attach_wheel = on_attach_wheel
        self._voice_expanded = bool(voice_expanded)
        self._on_toggle_voice_expand = on_toggle_voice_expand
        self._tool_expanded = bool(tool_expanded)
        self._on_toggle_tool_expand = on_toggle_tool_expand
        self._tl_expand_state: dict[str, bool] = timeline_expand_state if timeline_expand_state is not None else {}
        self._on_timeline_layout_changed = on_timeline_layout_changed
        self._on_atomic_update = on_atomic_update
        self._tool_events: list[str] = []
        self._tool_detail_sig: tuple | None = None
        self._last_render_args: tuple | None = None
        self._raw_content = ""
        self._render_sig: tuple | None = None
        self._link_targets: dict[str, LinkTarget] = {}
        self._link_press_info: tuple[int, int, str, tk.Text] | None = None
        self._inline_photos: list[tk.PhotoImage] = []
        self._preview_jobs: list[tuple] = []
        self._preview_cache: dict = {}
        self._preview_poll: str | None = None
        self._media_photos: list[tk.PhotoImage] = []
        self._embedded_widgets: list[tk.Misc] = []
        self._embedded_syncs: list[Callable[[], bool]] = []
        self._rendered_images: list[str] = []
        self._tool_tip_text = ""

        # Chronological inline timeline state (rendered in single self.text — zero nested HWNDs!)
        self._tl_active = False
        self._tl_last_args: tuple | None = None
        self._tl_sig: tuple | None = None
        self._tl_tog_tags: dict[str, tuple[str, bool]] = {}
        self._tl_seg_tags: dict[str, dict] = {}
        self._tl_hover_tag: str | None = None
        self._tl_press_info: tuple[int, int, str, tk.Text] | None = None

        # Optional tool activity strip & expandable detail list (legacy messages without timeline)
        self.tool_var: tk.StringVar | None = None
        self.tool_label: tk.Label | None = None
        self.tool_detail_wrap: tk.Frame | None = None
        self.tool_detail_text: tk.Text | None = None
        self.tool_detail_bar: ttk.Scrollbar | None = None

        # Optional voice broadcast badge & collapsible full-reply toggle (created lazily)
        self._voice_badge: tk.Label | None = None
        self._voice_toggle_btn: tk.Label | None = None

        self.text_host = tk.Frame(self, bg=fill, width=self.px(120), height=self.px(22))
        self.text_host.pack_propagate(False)
        self.text_host.pack(fill="x", expand=True)

        sel_bg = "#78D64B" if side == "right" else "#CCE4FF"
        link_fg = "#087DFF" if side == "left" else "#095496"
        code_bg = USER_CODE_BG if side == "right" else "#EFF2F6"
        code_fg = "#124116" if side == "right" else "#1E293B"
        quote_bg = "#8AE35E" if side == "right" else "#F6F8FB"
        quote_fg = "#1B4318" if side == "right" else "#475569"
        quote_bar = "#1C7430" if side == "right" else "#07C160"
        self._sel_bg = sel_bg
        self._link_fg = link_fg
        self._code_bg = code_bg
        self._code_fg = code_fg
        self._quote_bg = quote_bg
        self._quote_fg = quote_fg
        self._quote_bar = quote_bar

        self.text = tk.Text(
            self.text_host,
            bg=fill,
            fg="#14181F",
            font=body_font,
            wrap="char",
            borderwidth=0,
            highlightthickness=0,
            relief="flat",
            padx=0,
            pady=0,
            spacing1=self.px(1),
            spacing2=self.px(2),
            spacing3=self.px(2),
            selectbackground=sel_bg,
            selectforeground="#14181F",
            inactiveselectbackground=sel_bg,
            cursor="xterm",
            takefocus=False,
        )
        self.text.pack(fill="both", expand=True)
        self._configure_rich_tags(
            self.text,
            link_fg=link_fg,
            code_bg=code_bg,
            code_fg=code_fg,
            quote_bg=quote_bg,
            quote_fg=quote_fg,
            quote_bar=quote_bar,
            is_table_cell=False,
        )
        self._bind_selectable_text(self.text, on_rclick=lambda e, w=self.text: self._on_text_right_click(e, w))
        self.text.configure(state="disabled")

        # Container for inline image thumbnails below the text (created lazily only when images exist)
        self.media_box: tk.Frame | None = None

    def _bind_selectable_text(
        self,
        w: tk.Text,
        *,
        on_rclick: Callable | None = None,
    ) -> None:
        """Make a read-only tk.Text reliably selectable with visible highlight & working Ctrl+C on Windows."""
        w.bind("<ButtonPress-1>", lambda _e, tw=w: tw.focus_set(), add="+")
        w.bind("<Control-c>", lambda _e, tw=w: self._copy_widget_selection(tw))
        w.bind("<Control-C>", lambda _e, tw=w: self._copy_widget_selection(tw))
        if on_rclick is not None:
            w.bind("<Button-3>", on_rclick)

    def _copy_widget_selection(self, w: tk.Text) -> str | None:
        try:
            selected = w.get("sel.first", "sel.last")
        except tk.TclError:
            selected = ""
        if selected:
            self._on_copy_text(selected)
            return "break"
        return None

    def _configure_rich_tags(
        self,
        t: tk.Text,
        *,
        link_fg: str,
        code_bg: str,
        code_fg: str,
        quote_bg: str,
        quote_fg: str,
        quote_bar: str,
        is_table_cell: bool,
    ) -> None:
        bf = self._table_bold_font if is_table_cell else self._bold_font
        cf = self._table_code_font if is_table_cell else self._code_font
        t.tag_configure("bold", font=bf)
        t.tag_configure("italic", font=self._italic_font)
        t.tag_configure("bold_italic", font=self._bold_italic_font)
        t.tag_configure("strike", overstrike=True, foreground="#6B7280")
        t.tag_configure("code", font=cf, background=code_bg, foreground=code_fg)
        t.tag_configure("code_bold", font=self._code_bold_font if not is_table_cell else cf, background=code_bg, foreground=code_fg)
        t.tag_configure("mention", foreground="#0A66C2" if self.side == "left" else "#0B532B", font=bf)
        t.tag_configure("link_base", foreground=link_fg, font=bf)
        t.tag_bind("link_base", "<Enter>", lambda _e, w=t: w.configure(cursor="hand2"))
        t.tag_bind("link_base", "<Leave>", lambda _e, w=t: w.configure(cursor="xterm"))
        t.tag_bind("link_base", "<Button-3>", lambda e, w=t: self._on_link_base_rclick(e, w))
        t.bind("<ButtonPress-1>", lambda e, w=t: self._on_rich_text_press(e, w), add="+")
        t.bind("<ButtonRelease-1>", lambda e, w=t: self._on_rich_text_release(e, w), add="+")
        t.bind("<Double-Button-1>", lambda e, w=t: self._on_rich_text_multi_click(e, w))
        t.bind("<Triple-Button-1>", lambda e, w=t: self._on_rich_text_multi_click(e, w))
        t.tag_configure("muted", foreground="#6B7280")
        t.tag_configure("err", foreground="#C62828")
        if self._emoji_font is not None:
            t.tag_configure("emoji", font=self._emoji_font)

        if is_table_cell:
            if self._emoji_font is not None:
                t.tag_raise("emoji")
            t.tag_configure("sel", background=self._sel_bg, foreground="#14181F")
            t.tag_raise("sel")
            return

        t.tag_configure(
            "codeblock",
            font=self._code_font,
            background=code_bg,
            foreground=code_fg,
            lmargin1=self.px(8),
            lmargin2=self.px(8),
            rmargin=self.px(8),
            spacing1=self.px(3),
            spacing3=self.px(3),
        )
        t.tag_configure("h1", font=self._h1_font, foreground="#0F172A", spacing1=self.px(8), spacing3=self.px(4))
        t.tag_configure("h2", font=self._h2_font, foreground="#111827", spacing1=self.px(9), spacing3=self.px(4))
        t.tag_configure("h3", font=self._h3_font, foreground="#1F2937", spacing1=self.px(7), spacing3=self.px(3))
        t.tag_configure("h4", font=self._h4_font, foreground="#334155", spacing1=self.px(5), spacing3=self.px(2))
        t.tag_configure("para", spacing1=self.px(2), spacing3=self.px(4))
        t.tag_configure("quote_bar", foreground=quote_bar, background=quote_bg, font=self._bold_font)
        t.tag_configure(
            "quote",
            foreground=quote_fg,
            background=quote_bg,
            lmargin1=self.px(6),
            lmargin2=self.px(18),
            rmargin=self.px(8),
            spacing1=self.px(4),
            spacing3=self.px(4),
        )
        t.tag_configure("list_marker", foreground="#07C160" if self.side == "left" else "#0B532B", font=self._bold_font)
        for lv in range(4):
            lm1 = self.px(6 + lv * 16)
            lm2 = self.px(22 + lv * 16)
            try:
                t.tag_configure(
                    f"li_{lv}",
                    lmargin1=lm1,
                    lmargin2=lm2,
                    lmargincolor=self.fill,
                    spacing1=self.px(2),
                    spacing3=self.px(2),
                )
            except tk.TclError:
                t.tag_configure(f"li_{lv}", lmargin1=lm1, lmargin2=lm2, spacing1=self.px(2), spacing3=self.px(2))
        t.tag_configure("block_embed", spacing1=self.px(4), spacing3=self.px(5))
        t.tag_configure("hr_line", spacing1=self.px(3), spacing3=self.px(3))

        # Chronological inline timeline tags (unified collapsible process block + thinking/tool sub-rows)
        t.tag_configure(
            "tl_proc_hdr",
            font=self._tl_hdr_bold_font,
            foreground="#64748B",
            lmargin1=self.px(2),
            lmargin2=self.px(16),
            spacing1=self.px(2),
            spacing3=self.px(4),
        )
        t.tag_configure(
            "tl_proc_hdr_live",
            font=self._tl_hdr_bold_font,
            foreground="#0F766E",
            lmargin1=self.px(2),
            lmargin2=self.px(16),
            spacing1=self.px(2),
            spacing3=self.px(4),
        )
        t.tag_configure(
            "tl_proc_rail",
            foreground="#CBD5E1",
            font=self._tl_hdr_bold_font,
        )
        t.tag_configure(
            "tl_proc_note",
            font=self._tl_think_body_font,
            foreground="#526071",
            lmargin1=self.px(8),
            lmargin2=self.px(20),
            spacing1=self.px(2),
            spacing2=self.px(2),
            spacing3=self.px(2),
        )
        t.tag_configure(
            "tl_proc_clip",
            font=self._tl_hdr_font,
            foreground="#94A3B8",
            lmargin1=self.px(8),
            lmargin2=self.px(20),
            spacing1=self.px(2),
            spacing3=self.px(2),
        )
        t.tag_configure(
            "tl_think_hdr",
            font=self._tl_hdr_font,
            foreground="#64748B",
            lmargin1=self.px(8),
            lmargin2=self.px(22),
            spacing1=self.px(2),
            spacing3=self.px(2),
        )
        t.tag_configure(
            "tl_think_hdr_live",
            font=self._tl_hdr_bold_font,
            foreground="#0F766E",
            lmargin1=self.px(8),
            lmargin2=self.px(22),
            spacing1=self.px(2),
            spacing3=self.px(2),
        )
        t.tag_configure(
            "tl_think_body",
            font=self._tl_think_body_font,
            foreground="#526071",
            background="#F8FAFC",
            lmargin1=self.px(16),
            lmargin2=self.px(28),
            rmargin=self.px(6),
            spacing1=self.px(2),
            spacing2=self.px(2),
            spacing3=self.px(2),
        )
        t.tag_configure("tl_think_bar", foreground="#CBD5E1", background="#F8FAFC", font=self._tl_hdr_bold_font)
        t.tag_configure(
            "tl_tool_row",
            lmargin1=self.px(8),
            lmargin2=self.px(26),
            spacing1=self.px(2),
            spacing3=self.px(2),
        )
        t.tag_configure("tl_glyph_running", foreground="#0EA5E9", font=self._tl_hdr_bold_font)
        t.tag_configure("tl_glyph_done", foreground="#10B981", font=self._tl_hdr_bold_font)
        t.tag_configure("tl_glyph_error", foreground="#DC2626", font=self._tl_hdr_bold_font)
        t.tag_configure("tl_glyph_denied", foreground="#D97706", font=self._tl_hdr_bold_font)
        t.tag_configure("tl_tool_verb", foreground="#64748B", font=self._tl_hdr_bold_font)
        t.tag_configure("tl_tool_target", foreground="#334155", font=self._tl_code_font)
        t.tag_configure("tl_tool_chev", foreground="#94A3B8", font=self._tl_hdr_font)
        t.tag_configure(
            "tl_tool_detail",
            font=self._tl_code_font,
            foreground="#334155",
            background="#F8FAFC",
            lmargin1=self.px(18),
            lmargin2=self.px(30),
            rmargin=self.px(6),
            spacing1=self.px(1),
            spacing2=self.px(2),
            spacing3=self.px(2),
        )
        t.tag_configure("tl_tool_bar", foreground="#CBD5E1", background="#F8FAFC", font=self._tl_hdr_bold_font)
        t.tag_configure("tl_tool_out_lbl", foreground="#64748B", background="#F8FAFC", font=self._tl_hdr_bold_font)
        t.tag_configure("tl_more_hint", foreground="#94A3B8", background="#F8FAFC", font=self._tl_hdr_font)
        t.tag_configure("tl_seg_gap", font=("Microsoft YaHei UI", 3), spacing1=self.px(2), spacing3=self.px(2))

        t.tag_bind("tl_toggle_base", "<Motion>", lambda e, w=t: self._on_tl_toggle_motion(e, w))
        t.tag_bind("tl_toggle_base", "<Leave>", lambda _e, w=t: self._on_tl_toggle_leave(w))

        if self._emoji_font is not None:
            t.tag_raise("emoji")
        # Critical: raise `sel` above all background-colored tags (`code`, `quote`, `codeblock`, `tl_*`, `link_*`)
        # so dragging across Markdown and inline timelines always shows a unified, crisp selection highlight!
        t.tag_configure("sel", background=self._sel_bg, foreground="#14181F")
        t.tag_raise("sel")

    def recolor(self, fill: str, border: str) -> None:
        if fill == self.fill and border == self.border:
            return
        self.fill = fill
        self.border = border
        self.configure(style=_bubble_style(self, fill, border, self.surround, self.radius))
        self.text_host.configure(bg=fill)
        self.text.configure(bg=fill)
        for tag in ("li_0", "li_1", "li_2", "li_3"):
            try:
                self.text.tag_configure(tag, lmargincolor=fill)
            except tk.TclError:
                pass
        if self.media_box is not None:
            self.media_box.configure(bg=fill)

    def set_tool_events(self, tools: list[str]) -> None:
        self._tool_events = list(tools or [])
        if not self._tool_events:
            self._tool_tip_text = ""
            self._tool_detail_sig = None
            if self.tool_detail_wrap is not None and self.tool_detail_wrap.winfo_manager():
                self.tool_detail_wrap.pack_forget()
            if self.tool_label is not None and self.tool_label.winfo_manager():
                self.tool_label.pack_forget()
            return
        pill_bg = "#F3F5F9" if self.side == "left" else USER_CODE_BG
        pill_hover = "#EAEFF6" if self.side == "left" else "#78D64B"
        if self.tool_label is None:
            self.tool_var = tk.StringVar(value="")
            self.tool_label = tk.Label(
                self.inner,
                textvariable=self.tool_var,
                bg=pill_bg,
                fg="#4B5563",
                font=("Microsoft YaHei UI", 8),
                anchor="w",
                padx=self.px(7),
                pady=self.px(3),
                justify="left",
                cursor="hand2",
            )
            self.tool_label.bind("<Button-1>", self._toggle_tool_expand)
            self.tool_label.bind("<Button-3>", self._on_tool_right_click)
            self.tool_label.bind(
                "<Enter>",
                lambda _e, hb=pill_hover: self.tool_label.configure(bg=hb) if self.tool_label else None,
            )
            self.tool_label.bind(
                "<Leave>",
                lambda _e, nb=pill_bg: self.tool_label.configure(bg=nb) if self.tool_label else None,
            )
            Tooltip(self.tool_label, lambda: self._tool_tip_text or (self.tool_var.get() if self.tool_var else ""))
            if self._on_attach_wheel is not None:
                self._on_attach_wheel(self.tool_label)
        self._update_tool_header()
        pad_bot = self.px(3) if self._tool_expanded else self.px(6)
        if not self.tool_label.winfo_manager():
            self.tool_label.pack(before=self.text_host, fill="x", pady=(0, pad_bot))
        else:
            self.tool_label.pack_configure(pady=(0, pad_bot))
        self._sync_tool_detail()

    def _update_tool_header(self) -> None:
        if not self._tool_events or self.tool_var is None:
            return
        n = len(self._tool_events)
        if self._tool_expanded:
            self._tool_tip_text = f"点击收起执行步骤（共 {n} 步）"
        else:
            preview = "\n".join(f"• {t}" for t in self._tool_events[-8:])
            self._tool_tip_text = f"{preview}\n（点击展开全部 {n} 步）"
        latest = self._tool_events[-1]
        if len(latest) > 46:
            latest = latest[:45] + "…"
        arrow = "▾" if self._tool_expanded else "▸"
        summary = f"{arrow} ⚙ {latest}" if n == 1 else f"{arrow} ⚙ {latest}（共 {n} 步）"
        self.tool_var.set(summary)

    def _sync_tool_detail(self) -> None:
        if not self._tool_expanded or not self._tool_events or self.tool_label is None:
            if self.tool_detail_wrap is not None and self.tool_detail_wrap.winfo_manager():
                self.tool_detail_wrap.pack_forget()
            return

        if self.tool_detail_wrap is None:
            detail_bg = "#F8FAFC" if self.side == "left" else "#88E25C"
            detail_bd = "#E5E9F0" if self.side == "left" else "#76CE4C"
            self.tool_detail_wrap = tk.Frame(
                self.inner,
                bg=detail_bg,
                highlightthickness=1,
                highlightbackground=detail_bd,
                bd=0,
            )
            self.tool_detail_text = tk.Text(
                self.tool_detail_wrap,
                bg=detail_bg,
                fg="#475569" if self.side == "left" else "#1B4318",
                font=("Microsoft YaHei UI", 8),
                wrap="word",
                width=1,
                height=1,
                borderwidth=0,
                highlightthickness=0,
                relief="flat",
                padx=self.px(8),
                pady=self.px(5),
                spacing1=self.px(1),
                spacing3=self.px(2),
                selectbackground="#CCE4FF" if self.side == "left" else "#78D64B",
                selectforeground="#14181F",
                inactiveselectbackground="#CCE4FF" if self.side == "left" else "#78D64B",
                cursor="xterm",
                takefocus=False,
            )
            self.tool_detail_text.tag_configure("step_row", lmargin1=0, lmargin2=self.px(18))
            self.tool_detail_text.tag_configure("step_idx", foreground="#94A3B8" if self.side == "left" else "#23571A")
            self.tool_detail_text.tag_configure("step_text", foreground="#475569" if self.side == "left" else "#1B4318")
            self.tool_detail_text.tag_configure("step_steer", foreground="#0A66C2" if self.side == "left" else "#095496")
            self.tool_detail_text.tag_raise("sel")
            self._bind_selectable_text(self.tool_detail_text, on_rclick=self._on_tool_right_click)
            self.tool_detail_bar = ttk.Scrollbar(
                self.tool_detail_wrap,
                orient="vertical",
                command=self.tool_detail_text.yview,
                style="ChatCanvas.Vertical.TScrollbar",
            )
            self.tool_detail_bar._tkwebui_auto_hide = False
            self.tool_detail_text.configure(yscrollcommand=self._on_tool_detail_yscroll)
            self.tool_detail_text.pack(side="left", fill="both", expand=True)
            self.tool_detail_text.bind("<MouseWheel>", self._on_tool_detail_wheel)
            self.tool_detail_text.bind("<Button-3>", self._on_tool_right_click)
            self.tool_detail_text.configure(state="disabled")
            if self._on_attach_wheel is not None:
                self._on_attach_wheel(self.tool_detail_wrap)

        assert self.tool_detail_text is not None
        sig = tuple(self._tool_events)
        if sig != self._tool_detail_sig:
            prev_len = len(self._tool_detail_sig) if self._tool_detail_sig else 0
            try:
                was_at_bottom = self.tool_detail_text.yview()[1] >= 0.96
            except Exception:
                was_at_bottom = True
            self._tool_detail_sig = sig
            t = self.tool_detail_text
            t.configure(state="normal")
            t.delete("1.0", "end")
            total = len(self._tool_events)
            for idx, ev in enumerate(self._tool_events, 1):
                t.insert("end", f"{idx}. ", ("step_row", "step_idx"))
                tag = "step_steer" if ev.startswith("⚡") else "step_text"
                suffix = "\n" if idx < total else ""
                t.insert("end", ev + suffix, ("step_row", tag))
            t.configure(state="disabled")
            self._fit_tool_detail_height()
            if prev_len > 0 and total > prev_len and was_at_bottom:
                t.see("end")
        else:
            self._fit_tool_detail_height()

        if not self.tool_detail_wrap.winfo_manager():
            self.tool_detail_wrap.pack(after=self.tool_label, fill="x", pady=(0, self.px(6)))

    def _fit_tool_detail_height(self) -> bool:
        if not self._tool_expanded or self.tool_detail_text is None or not self._tool_events:
            return False
        t = self.tool_detail_text
        max_lines = 9
        est_lines = 0
        if t.winfo_ismapped() and t.winfo_width() > self.px(40):
            try:
                est_lines = int(t.tk.call(t._w, "count", "-update", "-displaylines", "1.0", "end"))
            except Exception:
                est_lines = 0
        if est_lines <= 0:
            avail_w = max(float(self.px(240)), float(max(self._current_target_w, self.px(320)) - self.px(24)))
            em = max(7.0, self._em_px * 0.82)
            ascii_w = em * 0.56
            for idx, ev in enumerate(self._tool_events, 1):
                line = f"{idx}. {ev}"
                w_px = sum(em if ord(ch) > 127 else ascii_w for ch in line)
                est_lines += max(1, int((w_px + avail_w - 1.0) // avail_w))
        vis = max(1, min(max_lines, est_lines))
        changed = False
        try:
            cur_h = int(t.cget("height"))
        except Exception:
            cur_h = 0
        if cur_h != vis:
            t.configure(height=vis)
            changed = True
        need_bar = est_lines > max_lines
        if self.tool_detail_bar is not None:
            if need_bar and not self.tool_detail_bar.winfo_manager():
                self.tool_detail_bar.pack(side="right", fill="y")
            elif not need_bar and self.tool_detail_bar.winfo_manager():
                self.tool_detail_bar.pack_forget()
        return changed

    def _on_tool_detail_yscroll(self, first: str, last: str) -> None:
        if self.tool_detail_bar is None:
            return
        self.tool_detail_bar.set(first, last)
        try:
            overflow = (float(last) - float(first)) < 0.995
        except ValueError:
            overflow = False
        if overflow and not self.tool_detail_bar.winfo_manager():
            self.tool_detail_bar.pack(side="right", fill="y")
        elif not overflow and self.tool_detail_bar.winfo_manager():
            self.tool_detail_bar.pack_forget()

    def _on_tool_detail_wheel(self, event) -> str | None:
        if self.tool_detail_text is None:
            return None
        try:
            first, last = self.tool_detail_text.yview()
        except Exception:
            return None
        if (last - first) >= 0.995:
            return None
        if event.delta > 0 and first <= 0.001:
            return None
        if event.delta < 0 and last >= 0.999:
            return None
        step = -int(event.delta / 120)
        if step == 0:
            step = -1 if event.delta > 0 else 1
        self.tool_detail_text.yview_scroll(step, "units")
        return "break"

    def _on_tool_right_click(self, event) -> str:
        menu = ThemedMenu(self, tearoff=False)
        selected = ""
        if self.tool_detail_text is not None:
            try:
                selected = self.tool_detail_text.get("sel.first", "sel.last")
            except tk.TclError:
                selected = ""
        if selected:
            menu.add_command(label="复制选中内容", command=lambda s=selected: self._on_copy_text(s))
        if self._tool_events:
            all_steps = "\n".join(f"{i}. {ev}" for i, ev in enumerate(self._tool_events, 1))
            menu.add_command(label="复制全部执行步骤", command=lambda s=all_steps: self._on_copy_text(s))
            menu.add_separator()
            menu.add_command(
                label="收起执行步骤" if self._tool_expanded else "展开全部执行步骤",
                command=self._toggle_tool_expand,
            )
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _toggle_tool_expand(self, _event=None) -> str:
        if not self._tool_events:
            return "break"

        def _do() -> None:
            self._tool_expanded = not self._tool_expanded
            self._update_tool_header()
            if self.tool_label is not None and self.tool_label.winfo_manager():
                self.tool_label.pack_configure(pady=(0, self.px(3) if self._tool_expanded else self.px(6)))
            if self._last_render_args is not None:
                is_streaming = bool(self._last_render_args[3])
                target_w = self._estimate_target_width(self._last_display_txt, self._last_blocks, is_streaming=is_streaming)
                if self._last_is_voice_full:
                    target_w = max(target_w, min(self._max_text_w, self.px(290)))
                if abs(target_w - self._current_target_w) >= 2:
                    self._current_target_w = target_w
                    self._fit_size(target_w)
            self._sync_tool_detail()
            if self._on_toggle_tool_expand is not None:
                self._on_toggle_tool_expand(self._tool_expanded)

        if self._on_atomic_update is not None:
            self._on_atomic_update(_do)
        else:
            _do()
        return "break"

    def _ensure_voice_controls(self, has_voice: bool, has_full: bool) -> None:
        if has_voice:
            if self._voice_badge is None:
                self._voice_badge = tk.Label(
                    self.inner,
                    text="♪ 语音播报",
                    bg="#EAF7EF" if self.side == "left" else "#83DE58",
                    fg="#067A3E" if self.side == "left" else "#124116",
                    font=("Microsoft YaHei UI", 8, "bold"),
                    anchor="w",
                    padx=self.px(7),
                    pady=self.px(2),
                )
                if self._on_attach_wheel is not None:
                    self._on_attach_wheel(self._voice_badge)
            if not self._voice_badge.winfo_manager():
                self._voice_badge.pack(before=self.text_host, anchor="w", pady=(0, self.px(5)))
        elif self._voice_badge is not None and self._voice_badge.winfo_manager():
            self._voice_badge.pack_forget()

        if has_voice and has_full:
            lbl_text = "▾ 收起完整回复" if self._voice_expanded else "▸ 展开完整回复（详细 / 代码 / 表格）"
            if self._voice_toggle_btn is None:
                self._voice_toggle_btn = tk.Label(
                    self.inner,
                    text=lbl_text,
                    bg="#F1F5F9" if self.side == "left" else "#86E15A",
                    fg="#087DFF" if self.side == "left" else "#095496",
                    font=("Microsoft YaHei UI", 8, "bold"),
                    anchor="w",
                    padx=self.px(8),
                    pady=self.px(4),
                    cursor="hand2",
                )
                self._voice_toggle_btn.bind("<Button-1>", self._toggle_voice_expand)
                self._voice_toggle_btn.bind(
                    "<Enter>",
                    lambda _e: self._voice_toggle_btn.configure(bg="#E6EFFA") if self._voice_toggle_btn else None,
                )
                self._voice_toggle_btn.bind(
                    "<Leave>",
                    lambda _e: self._voice_toggle_btn.configure(
                        bg="#F1F5F9" if self.side == "left" else "#86E15A"
                    ) if self._voice_toggle_btn else None,
                )
                if self._on_attach_wheel is not None:
                    self._on_attach_wheel(self._voice_toggle_btn)
            else:
                self._voice_toggle_btn.configure(text=lbl_text)
            if not self._voice_toggle_btn.winfo_manager():
                self._voice_toggle_btn.pack(fill="x", anchor="w", pady=(self.px(6), 0))
        elif self._voice_toggle_btn is not None and self._voice_toggle_btn.winfo_manager():
            self._voice_toggle_btn.pack_forget()

    def _toggle_voice_expand(self, _event=None) -> str:
        def _do() -> None:
            self._voice_expanded = not self._voice_expanded
            if self._on_toggle_voice_expand is not None:
                self._on_toggle_voice_expand(self._voice_expanded)
            if self._last_render_args is not None:
                content, max_text_w, is_error, is_streaming, workdir, extra_workdirs, attachments = self._last_render_args
                self._render_sig = None
                self.set_content(
                    content,
                    max_text_w,
                    is_error=is_error,
                    is_streaming=is_streaming,
                    workdir=workdir,
                    extra_workdirs=extra_workdirs,
                    attachments=attachments,
                )

        if self._on_atomic_update is not None:
            self._on_atomic_update(_do)
        else:
            _do()
        return "break"

    def _clear_dynamic_tags(self) -> None:
        t = self.text
        for tg in list(self._link_targets.keys()):
            try:
                t.tag_delete(tg)
            except tk.TclError:
                pass
        for tg in list(self._tl_tog_tags.keys()):
            try:
                t.tag_delete(tg)
            except tk.TclError:
                pass
        for tg in list(self._tl_seg_tags.keys()):
            try:
                t.tag_delete(tg)
            except tk.TclError:
                pass
        self._link_targets.clear()
        self._tl_tog_tags.clear()
        self._tl_seg_tags.clear()
        self._tl_hover_tag = None
        self._tl_press_info = None
        self._inline_photos.clear()
        self._preview_jobs.clear()
        if self._preview_poll is not None:
            self.after_cancel(self._preview_poll)
            self._preview_poll = None

    def _deactivate_timeline_view(self) -> None:
        if not self._tl_active:
            return
        self._tl_active = False
        self._preview_cache.clear()
        self._tl_sig = None
        self._tl_last_args = None
        self._render_sig = None

    def _find_tl_tog_tag(self, widget: tk.Text, event) -> str | None:
        try:
            idx = widget.index(f"@{event.x},{event.y}")
            dli = widget.dlineinfo(idx)
            if dli is not None:
                _lx, ly, _lw, lh, _bl = dli
                if event.y < ly - 2 or event.y > ly + lh + 2:
                    return None
            for tg in widget.tag_names(idx):
                if tg in self._tl_tog_tags:
                    return tg
        except tk.TclError:
            pass
        return None

    def _on_rich_text_press(self, event, widget: tk.Text) -> None:
        """Record press position for both timeline toggles and clickable links without blocking text selection."""
        tg = self._find_tl_tog_tag(widget, event)
        if tg is not None:
            self._tl_press_info = (event.x_root, event.y_root, tg, widget)
            self._link_press_info = None
            return None
        self._tl_press_info = None
        tn = self._find_link_tag(widget, event)
        if tn is not None:
            self._link_press_info = (event.x_root, event.y_root, tn, widget)
        else:
            self._link_press_info = None
        return None

    def _on_rich_text_multi_click(self, event, widget: tk.Text) -> str | None:
        """Prevent Tk Text's default word/line selection when rapidly clicking a thinking/tool toggle header."""
        tg = self._find_tl_tog_tag(widget, event)
        if tg is None:
            return None
        try:
            widget.tag_remove("sel", "1.0", "end")
        except tk.TclError:
            pass
        self._tl_press_info = (event.x_root, event.y_root, tg, widget)
        self._link_press_info = None
        return "break"

    def _on_rich_text_release(self, event, widget: tk.Text) -> str | None:
        tl_info = self._tl_press_info
        self._tl_press_info = None
        if tl_info is not None and tl_info[3] is widget:
            if abs(event.x_root - tl_info[0]) <= 5 and abs(event.y_root - tl_info[1]) <= 5:
                # Treat small pointer jitter (<=5px) on a toggle header as a clean click, not text selection.
                try:
                    widget.tag_remove("sel", "1.0", "end")
                except tk.TclError:
                    pass
                meta = self._tl_tog_tags.get(tl_info[2])
                if meta is not None:
                    self._toggle_tl_segment(meta[0], meta[1])
                    return "break"
            return None
        return self._on_link_base_release(event, widget)

    def _on_tl_toggle_motion(self, event, widget: tk.Text) -> None:
        tg = self._find_tl_tog_tag(widget, event)
        if tg == self._tl_hover_tag:
            return
        if self._tl_hover_tag is not None:
            try:
                widget.tag_configure(self._tl_hover_tag, background="")
            except tk.TclError:
                pass
        self._tl_hover_tag = tg
        if tg is not None:
            try:
                widget.tag_configure(tg, background="#F1F5F9")
                widget.configure(cursor="hand2")
            except tk.TclError:
                pass
        else:
            try:
                widget.configure(cursor="xterm")
            except tk.TclError:
                pass

    def _on_tl_toggle_leave(self, widget: tk.Text) -> None:
        if self._tl_hover_tag is not None:
            try:
                widget.tag_configure(self._tl_hover_tag, background="")
            except tk.TclError:
                pass
            self._tl_hover_tag = None
        try:
            widget.configure(cursor="xterm")
        except tk.TclError:
            pass

    def _on_tl_toggle_press(self, event, widget: tk.Text) -> None:
        tg = self._find_tl_tog_tag(widget, event)
        if tg is not None:
            self._tl_press_info = (event.x_root, event.y_root, tg, widget)
        else:
            self._tl_press_info = None
        return None

    def _on_tl_toggle_release(self, event, widget: tk.Text) -> str | None:
        info = self._tl_press_info
        self._tl_press_info = None
        if info is None or info[3] is not widget:
            return None
        if abs(event.x_root - info[0]) > 4 or abs(event.y_root - info[1]) > 4:
            return None
        try:
            if widget.get("sel.first", "sel.last"):
                return None
        except tk.TclError:
            pass
        meta = self._tl_tog_tags.get(info[2])
        if meta is None:
            return None
        seg_id, default_exp = meta
        self._toggle_tl_segment(seg_id, default_exp)
        return "break"

    def _toggle_tl_segment(self, seg_id: str, default_exp: bool) -> None:
        if not self._tl_active or self._tl_last_args is None:
            return

        def _do() -> None:
            cur_exp = bool(self._tl_expand_state.get(seg_id, default_exp))
            self._tl_expand_state[seg_id] = not cur_exp
            eff_segs, max_text_w, content, is_error, is_streaming, workdir, extra_workdirs, attachments, meta, timestamp = self._tl_last_args
            self._tl_sig = None
            self.set_timeline(
                eff_segs,
                max_text_w,
                content=content,
                is_error=is_error,
                is_streaming=is_streaming,
                workdir=workdir,
                extra_workdirs=extra_workdirs,
                attachments=attachments,
                meta=meta,
                timestamp=timestamp,
            )

        if self._on_atomic_update is not None:
            self._on_atomic_update(_do)
        else:
            _do()
            if self._on_timeline_layout_changed is not None:
                self._on_timeline_layout_changed()

    def _insert_read_preview(self, path: str, workdir: str, extra_dirs: list[str] | None) -> None:
        target = _resolve_target(path, Path(path).name, workdir, extra_dirs)
        if not target or target.kind != "image":
            return
        t = self.text
        try:
            stamp = Path(target.target).stat().st_mtime_ns
        except (OSError, ValueError):
            t.insert("end", "原图已移动或无法访问\n", ("tl_proc_note",))
            return
        width, height = min(self.px(186), self._current_target_w - self.px(34)), self.px(108)
        job = request_read_preview(target.target, stamp, width, height, self.px(5))
        tag = f"link_{len(self._link_targets)}"
        self._link_targets[tag] = target
        photo = self._preview_cache.get(job)
        if photo is None:
            photo = tk.PhotoImage(master=t, width=width, height=height)
            photo.put("#F1F5F9", to=(0, 0, width, height))
            self._preview_jobs.append((job, photo))
            if self._preview_poll is None:
                self._preview_poll = self.after_idle(self._paint_read_previews)
        self._inline_photos.append(photo)
        start = t.index("end-1c")
        t.image_create("end", image=photo, padx=self.px(22), pady=self.px(4))
        for name in (tag, "link_base"):
            t.tag_add(name, start, "end-1c")
        t.insert("end", "\n", ("tl_tool_row",))

    def _paint_read_previews(self) -> None:
        self._preview_poll = None
        pending = []
        for job, photo in self._preview_jobs:
            if not job.done():
                pending.append((job, photo))
                continue
            data = job.result()
            photo.blank()
            if data:
                image = tk.PhotoImage(master=self, data=data, format="png")
            else:
                image = make_file_badge_icon(self, "img", size=self.px(28))
            y = (photo.height() - image.height()) // 2
            self.tk.call(str(photo), "copy", str(image), "-to", 0, y)
            if len(self._preview_cache) >= 32:
                self._preview_cache.pop(next(iter(self._preview_cache)))
            self._preview_cache[job] = photo
        self._preview_jobs = pending
        if pending:
            self._preview_poll = self.after(32, self._paint_read_previews)

    def set_timeline(
        self,
        timeline: list[dict],
        max_text_w: int,
        *,
        content: str = "",
        is_error: bool = False,
        is_streaming: bool = False,
        workdir: str = "",
        extra_workdirs: list[str] | None = None,
        attachments: list[str] | None = None,
        meta: str = "",
        timestamp: str = "",
    ) -> None:
        """Render unified collapsible thinking/tool process block + final Markdown inside ONE tk.Text."""
        self._max_text_w = max(self.px(180), max_text_w)
        self._raw_content = content or ""
        _vp, _fp, is_voice = _split_voice_sections(self._raw_content) if (self.side == "left" and not is_error) else ("", "", False)
        if not timeline or self.side != "left" or is_voice:
            self._deactivate_timeline_view()
            self.set_content(
                content,
                max_text_w,
                is_error=is_error,
                is_streaming=is_streaming,
                workdir=workdir,
                extra_workdirs=extra_workdirs,
                attachments=attachments,
            )
            return

        eff_segs: list[dict] = [dict(s) for s in timeline if isinstance(s, dict) and s.get("kind") in ("thinking", "tool", "text")]
        has_text_seg = any(s.get("kind") == "text" and str(s.get("text") or "").strip() for s in eff_segs)
        clean_content = (content or "").strip()
        if not is_streaming and clean_content:
            if not has_text_seg:
                eff_segs.append({"kind": "text", "id": "_fallback_txt", "text": clean_content, "_is_error": is_error})
            elif is_error and "⚠" in clean_content:
                err_idx = clean_content.rfind("⚠")
                err_tail = clean_content[err_idx:].strip()
                last_txt = next((str(s.get("text") or "") for s in reversed(eff_segs) if s.get("kind") == "text"), "")
                if err_tail and err_tail not in last_txt:
                    eff_segs.append({"kind": "text", "id": "_err_tail", "text": err_tail, "_is_error": True})

        if not eff_segs:
            self._deactivate_timeline_view()
            self.set_content(
                content, max_text_w, is_error=is_error, is_streaming=is_streaming,
                workdir=workdir, extra_workdirs=extra_workdirs, attachments=attachments,
            )
            return

        # Hide legacy top tool pill / voice controls; keep single self.text_host mapped!
        if self.tool_detail_wrap is not None and self.tool_detail_wrap.winfo_manager():
            self.tool_detail_wrap.pack_forget()
        if self.tool_label is not None and self.tool_label.winfo_manager():
            self.tool_label.pack_forget()
        if self._voice_badge is not None and self._voice_badge.winfo_manager():
            self._voice_badge.pack_forget()
        if self._voice_toggle_btn is not None and self._voice_toggle_btn.winfo_manager():
            self._voice_toggle_btn.pack_forget()
        if not self.text_host.winfo_manager():
            if self.media_box is not None and self.media_box.winfo_manager():
                self.text_host.pack(before=self.media_box, fill="x", expand=True)
            else:
                self.text_host.pack(fill="x", expand=True)

        self._tl_active = True
        self._render_sig = None
        self._tl_last_args = (eff_segs, max_text_w, content, is_error, is_streaming, workdir, extra_workdirs, attachments, meta, timestamp)

        process_segs, final_segs = _split_timeline_process(eff_segs)
        has_final_output = any(s.get("kind") == "text" and str(s.get("text") or "").strip() for s in final_segs)
        work_sec = _parse_work_seconds(meta, timestamp, is_streaming)
        proc_hdr_txt, is_live_phase = (
            _summarize_process_header(
                process_segs,
                is_streaming=is_streaming,
                has_final_output=has_final_output,
                work_sec=work_sec,
            )
            if process_segs
            else ("", False)
        )
        # Auto-expand while actively thinking/running tools; auto-collapse as soon as final output starts or turn ends!
        proc_key = "_proc_live" if is_live_phase else "_proc_done"
        proc_default_exp = is_live_phase
        proc_expanded = bool(self._tl_expand_state.get(proc_key, proc_default_exp)) if process_segs else False
        live_show_all = bool(self._tl_expand_state.get("_proc_live_all", False))

        target_w = self._estimate_timeline_width(
            eff_segs,
            is_streaming=is_streaming,
            proc_header=proc_hdr_txt,
            final_segs=final_segs,
        )
        self._current_target_w = target_w

        sig_items = []
        for idx, s in enumerate(eff_segs):
            kind = s.get("kind")
            sid = str(s.get("id") or f"seg_{idx}")
            if kind == "thinking":
                done = bool(s.get("done", False)) or (not is_streaming) or has_final_output
                exp = bool(self._tl_expand_state.get(sid, not done))
                sig_items.append((kind, sid, s.get("text"), done, exp))
            elif kind == "tool":
                exp = bool(self._tl_expand_state.get(sid, False))
                sig_items.append((kind, sid, s.get("name"), s.get("title"), s.get("detail"), s.get("status"), s.get("output"), exp))
            else:
                sig_items.append((kind, sid, s.get("text"), bool(s.get("_is_error"))))
        sig = (
            target_w,
            is_streaming,
            is_error,
            proc_hdr_txt,
            proc_expanded,
            live_show_all,
            workdir,
            tuple(extra_workdirs or ()),
            tuple(attachments or ()),
            tuple(sig_items),
        )
        if sig == self._tl_sig:
            return
        self._tl_sig = sig
        if not proc_expanded:
            self._preview_cache.clear()

        self._clear_embedded_widgets()
        self._clear_dynamic_tags()

        t = self.text
        t.configure(state="normal")
        t.delete("1.0", "end")

        found_images: list[str] = []
        glyph_map = {
            "running": ("● ", "tl_glyph_running"),
            "done": ("✓ ", "tl_glyph_done"),
            "error": ("✗ ", "tl_glyph_error"),
            "denied": ("⊘ ", "tl_glyph_denied"),
        }

        if process_segs:
            proc_arrow = "▾" if proc_expanded else "▸"
            proc_style = "tl_proc_hdr_live" if is_live_phase else "tl_proc_hdr"
            proc_tog = "tl_tog_proc"
            self._tl_tog_tags[proc_tog] = (proc_key, proc_default_exp)
            t.insert("end", f"{proc_arrow} {proc_hdr_txt}\n", (proc_style, "tl_toggle_base", proc_tog))

            if proc_expanded:
                visible_proc = list(enumerate(process_segs))
                hidden_cnt = 0
                if is_live_phase and not live_show_all and len(visible_proc) > 7:
                    hidden_cnt = len(visible_proc) - 6
                    visible_proc = visible_proc[-6:]
                    clip_tog = "tl_tog_live_all"
                    self._tl_tog_tags[clip_tog] = ("_proc_live_all", False)
                    t.insert("end", "▏ ", ("tl_proc_clip", "tl_proc_rail"))
                    t.insert(
                        "end",
                        f"… 较早的 {hidden_cnt} 步已折叠（点击展开全部）\n",
                        ("tl_proc_clip", "tl_toggle_base", clip_tog),
                    )

                for idx, seg in visible_proc:
                    kind = str(seg.get("kind") or "")
                    seg_id = str(seg.get("id") or f"seg_{idx}")
                    seg_tag = f"tl_seg_{idx}"
                    self._tl_seg_tags[seg_tag] = seg
                    seg_start = t.index("end-1c")

                    if kind == "thinking":
                        raw_t = str(seg.get("text") or "").strip()
                        done = bool(seg.get("done", False)) or (not is_streaming) or has_final_output
                        default_exp = not done
                        expanded = bool(self._tl_expand_state.get(seg_id, default_exp))
                        arrow = "▾" if expanded else "▸"
                        n_chars = len(raw_t)
                        if not done:
                            hdr_txt = f"{arrow} 思考中…（{n_chars} 字）" if n_chars else f"{arrow} 思考中…"
                            hdr_style = "tl_think_hdr_live"
                        else:
                            hdr_txt = f"{arrow} 思考过程 · {n_chars} 字" if n_chars else f"{arrow} 思考过程"
                            hdr_style = "tl_think_hdr"

                        t.insert("end", "▏ ", (hdr_style, "tl_proc_rail"))
                        if raw_t:
                            tog_tag = f"tl_tog_{idx}"
                            self._tl_tog_tags[tog_tag] = (seg_id, default_exp)
                            t.insert("end", hdr_txt + "\n", (hdr_style, "tl_toggle_base", tog_tag))
                        else:
                            t.insert("end", hdr_txt + "\n", (hdr_style,))

                        if expanded and raw_t:
                            if not done:
                                all_lines = [ln for ln in raw_t.splitlines() if ln.strip()] or [raw_t]
                                tail = all_lines[-4:]
                                clipped = len(all_lines) > 4
                                joined = "\n".join(tail)
                                if len(joined) > 300:
                                    joined = joined[-300:]
                                    clipped = True
                                disp_lines = joined.splitlines() or [joined]
                                if clipped:
                                    disp_lines[0] = "… " + disp_lines[0].lstrip()
                                for ln in disp_lines:
                                    t.insert("end", "▏ ", ("tl_think_body", "tl_think_bar"))
                                    self._insert_safe_text(t, ln, ("tl_think_body",))
                                    t.insert("end", "\n", ("tl_think_body",))
                            else:
                                all_lines = raw_t.splitlines() or [raw_t]
                                max_ln, max_ch = 64, 4200
                                shown_ch = 0
                                truncated = False
                                for li, ln in enumerate(all_lines):
                                    if li >= max_ln or shown_ch >= max_ch:
                                        truncated = True
                                        break
                                    shown_ch += len(ln) + 1
                                    t.insert("end", "▏ ", ("tl_think_body", "tl_think_bar"))
                                    self._insert_safe_text(t, ln, ("tl_think_body",))
                                    t.insert("end", "\n", ("tl_think_body",))
                                if truncated:
                                    t.insert("end", "▏ ", ("tl_think_body", "tl_think_bar"))
                                    t.insert("end", f"…（共 {n_chars} 字，右键可复制完整思考过程）\n", ("tl_think_body", "tl_more_hint"))

                    elif kind == "tool":
                        title = str(seg.get("title") or seg.get("name") or "执行步骤").strip()
                        detail = str(seg.get("detail") or "").strip()
                        output = str(seg.get("output") or "").strip()
                        status = str(seg.get("status") or "running").strip()
                        has_det = bool(detail or output)
                        expanded = bool(self._tl_expand_state.get(seg_id, False)) and has_det

                        g_txt, g_tag = glyph_map.get(status, ("✓ ", "tl_glyph_done"))
                        if "  " in title:
                            verb_txt, target_txt = title.split("  ", 1)
                            verb_txt, target_txt = verb_txt.strip(), target_txt.strip()
                        else:
                            verb_txt, target_txt = "步骤", title

                        row_base: tuple[str, ...] = ("tl_tool_row",)
                        if has_det:
                            tog_tag = f"tl_tog_{idx}"
                            self._tl_tog_tags[tog_tag] = (seg_id, False)
                            row_base = ("tl_tool_row", "tl_toggle_base", tog_tag)

                        t.insert("end", "▏ ", ("tl_tool_row", "tl_proc_rail"))
                        t.insert("end", g_txt, (*row_base, g_tag))
                        t.insert("end", f"{verb_txt}  ", (*row_base, "tl_tool_verb"))
                        self._insert_safe_text(t, target_txt, (*row_base, "tl_tool_target"))
                        if has_det:
                            t.insert("end", "  ▾" if expanded else "  ▸", (*row_base, "tl_tool_chev"))
                        t.insert("end", "\n", row_base)

                        if image_path := read_image_path(seg):
                            self._insert_read_preview(image_path, workdir, extra_workdirs)

                        if expanded:
                            det_lines: list[tuple[str, bool]] = []
                            if detail:
                                for ln in detail.splitlines():
                                    det_lines.append((ln, False))
                            if output:
                                if detail:
                                    det_lines.append(("输出:", True))
                                for ln in output.splitlines():
                                    det_lines.append((ln, False))
                            max_ln, max_ch = 36, 2600
                            shown_ch = 0
                            truncated = False
                            for li, (ln, is_lbl) in enumerate(det_lines):
                                if li >= max_ln or shown_ch >= max_ch:
                                    truncated = True
                                    break
                                shown_ch += len(ln) + 1
                                t.insert("end", "▏ ", ("tl_tool_detail", "tl_tool_bar"))
                                if is_lbl:
                                    t.insert("end", ln + "\n", ("tl_tool_detail", "tl_tool_out_lbl"))
                                else:
                                    self._insert_safe_text(t, ln, ("tl_tool_detail",))
                                    t.insert("end", "\n", ("tl_tool_detail",))
                            if truncated:
                                t.insert("end", "▏ ", ("tl_tool_detail", "tl_tool_bar"))
                                t.insert("end", f"…（共 {len(det_lines)} 行，右键可复制完整详情）\n", ("tl_tool_detail", "tl_more_hint"))

                    else:
                        # Intermediate pre-final commentary inside the folded process
                        raw_note = str(seg.get("text") or "").strip()
                        if raw_note:
                            note_lines = [ln for ln in raw_note.splitlines() if ln.strip()]
                            clipped_note = len(note_lines) > 8
                            for ln in note_lines[:8]:
                                t.insert("end", "▏ ", ("tl_proc_note", "tl_proc_rail"))
                                self._insert_safe_text(t, ln, ("tl_proc_note",))
                                t.insert("end", "\n", ("tl_proc_note",))
                            if clipped_note:
                                t.insert("end", "▏ ", ("tl_proc_clip", "tl_proc_rail"))
                                t.insert("end", "…\n", ("tl_proc_clip",))

                    seg_end = t.index("end-1c")
                    t.tag_add(seg_tag, seg_start, seg_end)

        # Final answer section (always shown cleanly below the single process fold!)
        if final_segs:
            if process_segs:
                t.insert("end", "\n", ("tl_seg_gap",))
            base_idx = len(process_segs)
            for f_off, seg in enumerate(final_segs):
                idx = base_idx + f_off
                seg_tag = f"tl_seg_{idx}"
                self._tl_seg_tags[seg_tag] = seg
                seg_start = t.index("end-1c")
                raw_txt = str(seg.get("text") or "")
                seg_is_err = bool(seg.get("_is_error"))
                blocks = () if (seg_is_err and raw_txt.startswith("⚠")) else _parse_markdown_cached(raw_txt)
                self._render_markdown_into(
                    t,
                    raw_txt,
                    blocks=blocks,
                    target_w=target_w,
                    is_error=seg_is_err,
                    is_streaming=is_streaming,
                    workdir=workdir,
                    extra_workdirs=extra_workdirs,
                    found_images=found_images,
                    embedded_widgets=self._embedded_widgets,
                    embedded_syncs=self._embedded_syncs,
                    clear=False,
                    finalize=False,
                )
                seg_end = t.index("end-1c")
                t.tag_add(seg_tag, seg_start, seg_end)

        if t.get("end-2c", "end-1c") == "\n":
            t.delete("end-2c", "end-1c")
        # Raise `tl_proc_rail` above text-color tags for uniform left-rail tint, and `sel` above all tags!
        t.tag_raise("tl_proc_rail")
        t.tag_configure("sel", background=self._sel_bg, foreground="#14181F")
        t.tag_raise("sel")
        t.yview_moveto(0.0)
        t.configure(state="disabled")

        for att in attachments or []:
            lt = _resolve_target(att, Path(att).name, workdir, extra_workdirs)
            if lt and lt.kind == "image" and lt.exists and lt.target not in found_images:
                found_images.append(lt.target)
        self._render_inline_images(found_images)
        self._fit_size(target_w)

    def _estimate_timeline_width(
        self,
        segs: list[dict],
        *,
        is_streaming: bool,
        proc_header: str = "",
        final_segs: list[dict] | None = None,
    ) -> int:
        # Independent of _tl_expand_state so expanding/collapsing never causes horizontal reflow jump!
        widest = self.px(320)
        if proc_header:
            hw = self._tl_hdr_bold_font.measure(f"▸ {proc_header}") + self.px(44)
            widest = max(widest, min(self._max_text_w, hw))
        check_segs = final_segs if (final_segs is not None and final_segs) else segs
        for seg in check_segs:
            kind = seg.get("kind")
            if kind == "text":
                txt = str(seg.get("text") or "")
                blocks = _parse_markdown_cached(txt) if txt else ()
                w = self._estimate_target_width(txt, blocks, is_streaming=is_streaming)
                widest = max(widest, w)
            elif kind == "thinking":
                t_len = len(str(seg.get("text") or ""))
                if t_len > 30 or not seg.get("done"):
                    widest = max(widest, min(self._max_text_w, self.px(520)))
            elif kind == "tool":
                title = str(seg.get("title") or "")
                tw = self._tl_code_font.measure(title) + self.px(82)
                widest = max(widest, min(self._max_text_w, max(self.px(340), tw)))
                if seg.get("detail") or seg.get("output"):
                    widest = max(widest, min(self._max_text_w, self.px(520)))
        if self._rendered_images:
            widest = max(widest, min(self._max_text_w, self.px(360)))
        return max(self.px(260), min(self._max_text_w, widest))

    def set_content(
        self,
        content: str,
        max_text_w: int,
        *,
        is_error: bool = False,
        is_streaming: bool = False,
        workdir: str = "",
        extra_workdirs: list[str] | None = None,
        attachments: list[str] | None = None,
    ) -> None:
        if self._tl_active:
            self._deactivate_timeline_view()
        self._max_text_w = max(self.px(180), max_text_w)
        self._raw_content = content or ""
        self._last_render_args = (content, max_text_w, is_error, is_streaming, workdir, extra_workdirs, attachments)
        voice_part, full_part, is_voice = _split_voice_sections(self._raw_content) if (self.side == "left" and not is_error) else ("", "", False)
        if is_voice:
            if full_part and self._voice_expanded:
                txt = f"{voice_part}\n\n---\n\n{full_part}" if voice_part else full_part
            else:
                txt = voice_part if voice_part else ("…" if is_streaming else full_part)
        else:
            txt = content if content else "…"

        sig = (
            txt, self._max_text_w, is_error, is_streaming, workdir,
            tuple(extra_workdirs or ()), tuple(attachments or ()),
            is_voice, bool(full_part), self._voice_expanded,
        )
        if sig == self._render_sig:
            return
        self._render_sig = sig

        self._ensure_voice_controls(is_voice, bool(full_part))

        blocks = () if (is_error and txt.startswith("⚠")) else _parse_markdown_cached(txt)
        target_w = self._estimate_target_width(txt, blocks, is_streaming=is_streaming)
        if is_voice and full_part:
            target_w = max(target_w, min(self._max_text_w, self.px(290)))
        self._current_target_w = target_w
        self._last_blocks = blocks
        self._last_display_txt = txt
        self._last_is_voice_full = bool(is_voice and full_part)
        found_images: list[str] = []
        self._render_markdown(
            txt,
            blocks=blocks,
            target_w=target_w,
            is_error=is_error,
            is_streaming=is_streaming,
            workdir=workdir,
            extra_workdirs=extra_workdirs,
            found_images=found_images,
        )
        for att in attachments or []:
            lt = _resolve_target(att, Path(att).name, workdir, extra_workdirs)
            if lt and lt.kind == "image" and lt.exists and lt.target not in found_images:
                found_images.append(lt.target)
        self._render_inline_images(found_images)
        self._fit_size(target_w)

    def resize_width(self, max_text_w: int) -> bool:
        """Fast width-only reflow on window resize: avoids re-parsing/rebuilding Markdown unless embedded blocks need it."""
        new_max = max(self.px(180), max_text_w)
        if new_max == self._max_text_w:
            return False
        self._max_text_w = new_max
        if self._tl_active and self._tl_last_args is not None:
            eff_segs, _old_w, content, is_error, is_streaming, workdir, extra_workdirs, attachments, meta, timestamp = self._tl_last_args
            process_segs, final_segs = _split_timeline_process(eff_segs)
            has_final_output = any(s.get("kind") == "text" and str(s.get("text") or "").strip() for s in final_segs)
            proc_hdr_txt, _ = (
                _summarize_process_header(
                    process_segs,
                    is_streaming=is_streaming,
                    has_final_output=has_final_output,
                    work_sec=_parse_work_seconds(meta, timestamp, is_streaming),
                )
                if process_segs
                else ("", False)
            )
            target_w = self._estimate_timeline_width(
                eff_segs,
                is_streaming=is_streaming,
                proc_header=proc_hdr_txt,
                final_segs=final_segs,
            )
            if abs(target_w - self._current_target_w) < 2:
                return False
            if self._embedded_widgets and abs(target_w - self._current_target_w) >= self.px(14):
                self._tl_sig = None
                self.set_timeline(
                    eff_segs,
                    new_max,
                    content=content,
                    is_error=is_error,
                    is_streaming=is_streaming,
                    workdir=workdir,
                    extra_workdirs=extra_workdirs,
                    attachments=attachments,
                    meta=meta,
                    timestamp=timestamp,
                )
                return True
            self._current_target_w = target_w
            self._tl_last_args = (eff_segs, new_max, content, is_error, is_streaming, workdir, extra_workdirs, attachments, meta, timestamp)
            if self._tl_sig is not None:
                sig_l = list(self._tl_sig)
                sig_l[0] = target_w
                self._tl_sig = tuple(sig_l)
            self._fit_size(target_w)
            return True
        is_streaming = bool(self._last_render_args[3]) if self._last_render_args is not None else False
        target_w = self._estimate_target_width(self._last_display_txt, self._last_blocks, is_streaming=is_streaming)
        if self._last_is_voice_full:
            target_w = max(target_w, min(self._max_text_w, self.px(290)))
        if abs(target_w - self._current_target_w) < 2:
            return False
        # Embedded code cards / tables / math blocks have fixed pixel widths; re-render only if width shifted meaningfully.
        if self._embedded_widgets and self._last_render_args is not None and abs(target_w - self._current_target_w) >= self.px(14):
            content, _old_w, is_error, is_streaming, workdir, extra_workdirs, attachments = self._last_render_args
            self.set_content(
                content,
                new_max,
                is_error=is_error,
                is_streaming=is_streaming,
                workdir=workdir,
                extra_workdirs=extra_workdirs,
                attachments=attachments,
            )
            return True
        self._current_target_w = target_w
        if self._last_render_args is not None:
            c, _w, ie, ist, wd, ewd, att = self._last_render_args
            self._last_render_args = (c, new_max, ie, ist, wd, ewd, att)
        if self._render_sig is not None:
            sig_l = list(self._render_sig)
            sig_l[1] = new_max
            self._render_sig = tuple(sig_l)
        self._fit_size(target_w)
        if self._tool_expanded:
            self._fit_tool_detail_height()
        return True

    def _estimate_target_width(self, raw: str, blocks: list[MdBlock], *, is_streaming: bool) -> int:
        has_wide_block = any(b.kind in ("table", "code", "hr", "math") for b in blocks)
        if has_wide_block and not is_streaming:
            if any(b.kind == "table" for b in blocks):
                return self._max_text_w
            return min(self._max_text_w, max(self.px(360), int(self._max_text_w * 0.92)))

        lines = raw.splitlines() or ["…"]
        # Fast-path for long messages: skip per-line Tcl font.measure() when clearly full-width
        if len(lines) > 10 or any(len(ln) > 76 for ln in lines):
            return self._max_text_w

        widest = 0
        for line in lines:
            plain = _strip_md_syntax_for_measure(line)
            w_px = self._body_font.measure(plain) + self.px(32)
            if w_px > widest:
                widest = w_px
                if widest >= self._max_text_w:
                    break
        if any(b.kind in ("heading", "list_item", "quote") for b in blocks):
            widest += self.px(28)
        if self.tool_label is not None and self.tool_label.winfo_manager():
            if self._tool_expanded:
                widest = max(widest, min(self._max_text_w, self.px(420)))
            else:
                widest = max(widest, self.px(240))
        if self._rendered_images:
            widest = max(widest, min(self._max_text_w, self.px(320)))
        target_w = max(self.px(48), min(self._max_text_w, widest))
        if target_w < self._max_text_w and ("```" in raw or "\n| " in raw):
            target_w = min(self._max_text_w, max(target_w, self.px(340)))
        return target_w

    def _clear_embedded_widgets(self) -> None:
        for w in self._embedded_widgets:
            try:
                if w.winfo_exists():
                    w.destroy()
            except Exception:
                pass
        self._embedded_widgets.clear()
        self._embedded_syncs.clear()

    def _render_markdown(
        self,
        raw: str,
        *,
        blocks: list[MdBlock] | tuple[MdBlock, ...],
        target_w: int,
        is_error: bool,
        is_streaming: bool,
        workdir: str,
        extra_workdirs: list[str] | None,
        found_images: list[str],
    ) -> None:
        self._clear_embedded_widgets()
        self._clear_dynamic_tags()
        self._render_markdown_into(
            self.text,
            raw,
            blocks=blocks,
            target_w=target_w,
            is_error=is_error,
            is_streaming=is_streaming,
            workdir=workdir,
            extra_workdirs=extra_workdirs,
            found_images=found_images,
            embedded_widgets=self._embedded_widgets,
            embedded_syncs=self._embedded_syncs,
            clear=True,
            finalize=True,
        )

    def _render_markdown_into(
        self,
        t: tk.Text,
        raw: str,
        *,
        blocks: list[MdBlock] | tuple[MdBlock, ...],
        target_w: int,
        is_error: bool,
        is_streaming: bool,
        workdir: str,
        extra_workdirs: list[str] | None,
        found_images: list[str],
        embedded_widgets: list[tk.Misc],
        embedded_syncs: list[Callable[[], bool]],
        clear: bool = True,
        finalize: bool = True,
    ) -> None:
        if clear:
            t.configure(state="normal")
            t.delete("1.0", "end")

        if is_error and raw.startswith("⚠"):
            self._insert_safe_text(t, raw, ("err",))
            if not finalize:
                t.insert("end", "\n", ("err",))
            else:
                t.tag_raise("sel")
                t.yview_moveto(0.0)
                t.configure(state="disabled")
            return

        if not blocks:
            self._insert_inline(t, raw, workdir, extra_workdirs, found_images, is_streaming=is_streaming)
            if not finalize:
                t.insert("end", "\n")
            else:
                t.tag_raise("sel")
                t.yview_moveto(0.0)
                t.configure(state="disabled")
            return

        embed_w = max(self.px(200), target_w - self.px(6))
        bullet_glyphs = ("•", "◦", "▪", "·")

        for blk in blocks:

            if blk.kind == "heading":
                h_tag = f"h{min(4, max(1, blk.level))}"
                self._insert_inline(
                    t, blk.text, workdir, extra_workdirs, found_images, base_tags=(h_tag,), is_streaming=is_streaming
                )
                t.insert("end", "\n", (h_tag,))

            elif blk.kind == "hr":
                if is_streaming:
                    t.insert("end", "────────────────────────\n", ("muted",))
                else:
                    hr_img = self._get_hr_photo(embed_w)
                    self._inline_photos.append(hr_img)
                    t.image_create("end", image=hr_img, pady=self.px(5))
                    t.insert("end", "\n", ("hr_line",))

            elif blk.kind == "math":
                if is_streaming:
                    t.insert("end", prettify_latex_fallback(blk.text) + "\n", ("codeblock",))
                else:
                    card = self._create_math_block_widget(
                        blk.text, embed_w, parent_text=t, embedded_widgets=embedded_widgets
                    )
                    if card is not None:
                        t.window_create("end", window=card, pady=self.px(4))
                        t.insert("end", "\n", ("block_embed",))
                    else:
                        t.insert("end", prettify_latex_fallback(blk.text) + "\n", ("codeblock",))

            elif blk.kind == "code":
                if is_streaming:
                    hdr = f"[{blk.lang}]\n" if blk.lang else ""
                    t.insert("end", hdr + blk.text.strip("\n") + "\n", ("codeblock",))
                else:
                    card = self._create_code_widget(
                        blk.text, blk.lang, embed_w,
                        parent_text=t, embedded_widgets=embedded_widgets, embedded_syncs=embedded_syncs,
                    )
                    t.window_create("end", window=card, pady=self.px(4))
                    t.insert("end", "\n", ("block_embed",))

            elif blk.kind == "table":
                if is_streaming:
                    # Lightweight aligned text preview while streaming (avoids widget churn)
                    all_rows = [blk.headers, *blk.rows]
                    for r_i, row in enumerate(all_rows):
                        row_txt = " | ".join(_strip_md_syntax_for_measure(c) for c in row)
                        t.insert("end", row_txt + "\n", ("bold",) if r_i == 0 else ("codeblock",))
                else:
                    tbl = self._create_table_widget(
                        blk, embed_w, workdir, extra_workdirs, found_images,
                        parent_text=t, embedded_widgets=embedded_widgets,
                    )
                    t.window_create("end", window=tbl, pady=self.px(4))
                    t.insert("end", "\n", ("block_embed",))

            elif blk.kind == "quote":
                q_lines = blk.text.splitlines() or [""]
                for qi, ql in enumerate(q_lines):
                    t.insert("end", "▎ ", ("quote", "quote_bar"))
                    self._insert_inline(
                        t, ql, workdir, extra_workdirs, found_images, base_tags=("quote",), is_streaming=is_streaming
                    )
                    t.insert("end", "\n", ("quote",))

            elif blk.kind == "list_item":
                li_tag = f"li_{min(3, max(0, blk.level))}"
                if blk.ordered:
                    mark = f"{blk.marker} "
                elif blk.checked is True:
                    mark = "☑ "
                elif blk.checked is False:
                    mark = "☐ "
                else:
                    mark = f"{bullet_glyphs[min(3, max(0, blk.level))]} "
                t.insert("end", mark, (li_tag, "list_marker"))
                self._insert_inline(
                    t, blk.text, workdir, extra_workdirs, found_images, base_tags=(li_tag,), is_streaming=is_streaming
                )
                t.insert("end", "\n", (li_tag,))

            else:
                self._insert_inline(
                    t, blk.text, workdir, extra_workdirs, found_images, base_tags=("para",), is_streaming=is_streaming
                )
                t.insert("end", "\n", ("para",))

        if finalize:
            if t.get("end-2c", "end-1c") == "\n":
                t.delete("end-2c", "end-1c")
            # Raise `sel` AFTER dynamic `link_*` tags were added so selection highlight always wins!
            t.tag_raise("sel")
            t.yview_moveto(0.0)
            t.configure(state="disabled")

    def _get_hr_photo(self, width: int) -> tk.PhotoImage:
        """Zero-HWND cached 1px horizontal rule image (eliminates nested Frame HWNDs inside tk.Text)."""
        line_col = "#73CC49" if self.side == "right" else "#E2E8F0"
        w_bucket = max(80, (int(width) // 16) * 16)
        root = self._root()
        cache = getattr(root, "_aichat_hr_cache", None)
        if cache is None:
            cache = root._aichat_hr_cache = {}
        key = (line_col, w_bucket)
        img = cache.get(key)
        if img is None:
            img = tk.PhotoImage(master=root, width=w_bucket, height=1)
            img.put(line_col, to=(0, 0, w_bucket, 1))
            if len(cache) > 64:
                cache.clear()
            cache[key] = img
        return img

    def _insert_safe_text(self, t: tk.Text, text: str, tags: tuple[str, ...] = ()) -> None:
        """Insert text into tk.Text, rendering emoji as cached full-color PIL PhotoImages (eliminates 500ms Tk freezes)."""
        if not text:
            return
        clean = _VS_STRIP_RE.sub("", text)
        if not clean:
            return
        if not _SMP_EMOJI_RE.search(clean):
            t.insert("end", clean, tags)
            return
        em_sz = self.px(16)
        if "h1" in tags:
            em_sz = self.px(20)
        elif "h2" in tags:
            em_sz = self.px(18)
        elif "h3" in tags:
            em_sz = self.px(17)
        pos = 0
        for m in _SMP_EMOJI_RE.finditer(clean):
            if m.start() > pos:
                t.insert("end", clean[pos:m.start()], tags)
            ch = m.group(0)
            # Keep structural UI symbols (checkboxes, arrows, bullets) as crisp text; render pictograph emojis as color PNG
            if ch in ("☑", "☐", "✓", "✗", "✔", "✖"):
                t.insert("end", ch, tags)
            else:
                ph = make_emoji_photo(self, ch, size=em_sz)
                if ph is not None:
                    self._inline_photos.append(ph)
                    t.image_create("end", image=ph, align="center", padx=1)
                else:
                    t.insert("end", ch, (*tags, "emoji") if self._emoji_font is not None else tags)
            pos = m.end()
        if pos < len(clean):
            t.insert("end", clean[pos:], tags)

    def _create_math_block_widget(
        self,
        expr: str,
        width: int,
        *,
        parent_text: tk.Text | None = None,
        embedded_widgets: list[tk.Misc] | None = None,
    ) -> tk.Frame | None:
        host_txt = parent_text if parent_text is not None else self.text
        ew_list = embedded_widgets if embedded_widgets is not None else self._embedded_widgets
        is_right = self.side == "right"
        card_bg = "#8AE35E" if is_right else "#F8FAFC"
        border_col = "#73CC49" if is_right else "#E2E8F0"
        fg_col = "#123C15" if is_right else "#0F172A"
        dpi = max(96, round(96 * self.scale))
        rendered = render_latex_photo(
            self,
            expr,
            display=True,
            fontsize=11.5,
            fg_hex=fg_col,
            bg_hex=card_bg,
            dpi=dpi,
            max_width=max(self.px(160), width - self.px(24)),
        )
        if rendered is None:
            return None
        photo, _img_w, img_h = rendered
        self._inline_photos.append(photo)
        pad_y = self.px(8)
        card_h = max(self.px(30), img_h + pad_y * 2 + 2)
        card = tk.Frame(
            host_txt,
            bg=card_bg,
            highlightbackground=border_col,
            highlightthickness=1,
            width=width,
            height=card_h,
        )
        card.pack_propagate(False)
        lbl = tk.Label(card, image=photo, bg=card_bg, borderwidth=0, highlightthickness=0)
        lbl.place(relx=0.5, rely=0.5, anchor="center")

        def _on_rclick(ev, raw_tex=expr) -> str:
            menu = ThemedMenu(self, tearoff=False)
            menu.add_command(
                label="复制 LaTeX 公式",
                command=lambda s=raw_tex: (self._on_copy_text(s), self._on_notify("已复制 LaTeX 公式", "success")),
            )
            menu.add_command(label="复制整条消息", command=lambda: self._on_copy_text(self._raw_content))
            menu.tk_popup(ev.x_root, ev.y_root)
            return "break"

        card.bind("<Button-3>", _on_rclick)
        lbl.bind("<Button-3>", _on_rclick)
        Tooltip(lbl, "右键可复制原始 LaTeX 公式")
        ew_list.append(card)
        if self._on_attach_wheel is not None:
            self._on_attach_wheel(card)
            self._on_attach_wheel(lbl)
        return card

    def _create_code_widget(
        self,
        code_text: str,
        lang: str,
        width: int,
        *,
        parent_text: tk.Text | None = None,
        embedded_widgets: list[tk.Misc] | None = None,
        embedded_syncs: list[Callable[[], bool]] | None = None,
    ) -> tk.Frame:
        host_txt = parent_text if parent_text is not None else self.text
        ew_list = embedded_widgets if embedded_widgets is not None else self._embedded_widgets
        es_list = embedded_syncs if embedded_syncs is not None else self._embedded_syncs
        is_right = self.side == "right"
        card_bg = "#86E15A" if is_right else "#F6F8FA"
        hdr_bg = "#7BD64F" if is_right else "#EDF1F7"
        border_col = "#6CC642" if is_right else "#DCE3EC"
        fg_col = "#123C15" if is_right else "#1E293B"
        muted_col = "#225B24" if is_right else "#64748B"
        link_col = "#095496" if is_right else "#087DFF"

        clean_code = _VS_STRIP_RE.sub("", code_text.strip("\n"))
        card = tk.Frame(
            host_txt,
            bg=card_bg,
            highlightbackground=border_col,
            highlightthickness=1,
            width=width,
        )

        # Compact header bar: language badge + one-click Copy button
        hdr = tk.Frame(card, bg=hdr_bg, padx=self.px(8), pady=self.px(3))
        hdr.pack(fill="x")
        lang_lbl = (lang or "CODE").upper()[:18]
        tk.Label(
            hdr,
            text=lang_lbl,
            bg=hdr_bg,
            fg=muted_col,
            font=("Microsoft YaHei UI", 7, "bold"),
        ).pack(side="left")

        copy_lbl = tk.Label(
            hdr,
            text="复制",
            bg=hdr_bg,
            fg=link_col,
            font=("Microsoft YaHei UI", 8),
            cursor="hand2",
        )
        copy_lbl.pack(side="right")

        def _copy_code(_e=None, txt=clean_code) -> str:
            self._on_copy_text(txt)
            self._on_notify("已复制代码块", "success")
            return "break"

        copy_lbl.bind("<Button-1>", _copy_code)
        copy_lbl.bind("<Enter>", lambda _e, w=copy_lbl: w.configure(font=("Microsoft YaHei UI", 8, "underline")))
        copy_lbl.bind("<Leave>", lambda _e, w=copy_lbl: w.configure(font=("Microsoft YaHei UI", 8)))

        inner_w = max(self.px(120), width - self.px(18))
        line_h = self._code_linespace + self.px(3)
        code_lines = clean_code.splitlines() or [""]
        est_lines = 0
        if len(code_lines) <= 24:
            for ln in code_lines:
                lw = max(1, self._code_font.measure(ln))
                est_lines += max(1, (lw + inner_w - 1) // inner_w)
        else:
            ch_w = max(5.0, self._em_px * 0.56)
            for ln in code_lines:
                lw = max(1, int(len(ln) * ch_w))
                est_lines += max(1, (lw + inner_w - 1) // inner_w)
        est_h = max(line_h, est_lines * line_h + self.px(6))

        body_host = tk.Frame(card, bg=card_bg, width=inner_w, height=est_h)
        body_host.pack_propagate(False)
        body_host.pack(fill="x", padx=self.px(8), pady=(self.px(6), self.px(6)))

        code_box = tk.Text(
            body_host,
            bg=card_bg,
            fg=fg_col,
            font=self._code_font,
            wrap="char",
            borderwidth=0,
            highlightthickness=0,
            relief="flat",
            padx=0,
            pady=0,
            spacing1=self.px(1),
            spacing2=self.px(2),
            selectbackground="#78D64B" if is_right else "#CCE4FF",
            selectforeground="#14181F",
            inactiveselectbackground="#78D64B" if is_right else "#CCE4FF",
            cursor="xterm",
            takefocus=False,
        )
        code_box.pack(fill="both", expand=True)
        code_box.insert("1.0", clean_code)
        code_box.tag_raise("sel")
        code_box.configure(state="disabled")
        self._bind_selectable_text(
            code_box,
            on_rclick=lambda e, w=code_box, raw_c=clean_code: self._on_embedded_text_right_click(e, w, raw_c),
        )

        def _sync_code_h() -> bool:
            if not code_box.winfo_exists() or not body_host.winfo_exists():
                return False
            try:
                if code_box.winfo_width() < self.px(40):
                    return False
                ypix = int(code_box.tk.call(code_box._w, "count", "-update", "-ypixels", "1.0", "end"))
                h_px = max(line_h, ypix + self.px(4))
                if abs(body_host.winfo_reqheight() - h_px) > 1:
                    body_host.configure(height=h_px)
                    return True
            except Exception:
                pass
            return False

        ew_list.append(card)
        es_list.append(_sync_code_h)
        if self._on_attach_wheel is not None:
            self._on_attach_wheel(card)
        return card

    def _tokenize_cell_runs(
        self,
        cell_text: str,
        is_hdr: bool,
        workdir: str,
        extra_workdirs: list[str] | None,
        found_images: list[str],
    ) -> list[tuple[str, str, LinkTarget | None]]:
        """Parse inline Markdown inside a table cell into (text, style, LinkTarget|None) runs."""
        runs: list[tuple[str, str, LinkTarget | None]] = []

        def _walk(seg: str, bold: bool) -> None:
            pos = 0
            for m in _INLINE_RE.finditer(seg):
                if m.start() > pos:
                    runs.append((seg[pos:m.start()], "bold" if bold else "normal", None))
                tok = m.group(0)
                if m.group(1) or m.group(2):
                    is_img = bool(m.group(1))
                    inner = tok[1:] if is_img else tok
                    sep = inner.find("](")
                    lbl = inner[1:sep].strip()
                    raw_tgt = inner[sep + 2:-1].strip()
                    lt = _resolve_target(raw_tgt, lbl, workdir, extra_workdirs)
                    if lt is not None:
                        if lt.kind == "image" and lt.exists and lt.target not in found_images:
                            found_images.append(lt.target)
                        runs.append((lt.label, "link", lt))
                    else:
                        runs.append((tok, "bold" if bold else "normal", None))
                elif m.group(3):
                    code_txt = tok[1:-1]
                    lt = None
                    if any(ch in code_txt for ch in ("/", "\\", ".")) and len(code_txt) <= 260 and "\n" not in code_txt:
                        cand = _resolve_target(code_txt, Path(code_txt).name or code_txt, workdir, extra_workdirs)
                        if cand is not None and cand.exists and cand.kind in ("file", "image", "dir"):
                            lt = cand
                    if lt is not None:
                        if lt.kind == "image" and lt.exists and lt.target not in found_images:
                            found_images.append(lt.target)
                        runs.append((lt.label, "link", lt))
                    else:
                        runs.append((code_txt, "code_bold" if bold else "code", None))
                elif m.group(4) or m.group(5) or m.group(6):
                    if m.group(4):
                        inner_tex = tok[2:-2].strip()
                        ok_tex = bool(inner_tex)
                    elif m.group(5):
                        inner_tex = tok[2:-2].strip()
                        ok_tex = bool(inner_tex)
                    else:
                        inner_tex = tok[1:-1].strip()
                        ok_tex = looks_like_inline_math(inner_tex)
                    if ok_tex:
                        runs.append((prettify_latex_fallback(inner_tex), "bold" if bold else "normal", None))
                    else:
                        runs.append((tok, "bold" if bold else "normal", None))
                elif m.group(7):
                    _walk(tok[2:-2], True)
                elif m.group(8):
                    runs.append((tok[2:-2], "strike", None))
                elif m.group(9):
                    runs.append((tok[1:-1], "bold" if bold else "normal", None))
                elif m.group(10):
                    clean_url = tok.rstrip(".,;:!?)")
                    trailing = tok[len(clean_url):]
                    lt = LinkTarget(kind="url", label=clean_url, target=clean_url, badge_kind="url", exists=True)
                    runs.append((clean_url, "link", lt))
                    if trailing:
                        runs.append((trailing, "bold" if bold else "normal", None))
                elif m.group(11):
                    clean_p = tok.rstrip(".,;:!?)`\"'")
                    trailing = tok[len(clean_p):]
                    lt = _resolve_target(clean_p, Path(clean_p).name or clean_p, workdir, extra_workdirs)
                    if lt is not None:
                        runs.append((lt.label, "link", lt))
                    else:
                        runs.append((clean_p, "bold" if bold else "normal", None))
                    if trailing:
                        runs.append((trailing, "bold" if bold else "normal", None))
                elif m.group(12):
                    runs.append((tok, "mention", None))
                pos = m.end()
            if pos < len(seg):
                runs.append((seg[pos:], "bold" if bold else "normal", None))

        _walk(_VS_STRIP_RE.sub("", cell_text or ""), is_hdr)
        return runs

    def _wrap_cell_runs(
        self,
        runs: list[tuple[str, str, LinkTarget | None]],
        max_w: int,
    ) -> list[list[tuple[str, str, LinkTarget | None, int]]]:
        """Deterministically wrap styled inline runs into visual lines fitting `max_w` px."""
        code_pad = self.px(4)
        font_map = {
            "normal": self._table_font,
            "bold": self._table_bold_font,
            "code": self._table_code_font,
            "code_bold": self._table_code_font,
            "link": self._table_bold_font,
            "mention": self._table_bold_font,
            "strike": self._table_font,
        }
        lines: list[list[tuple[str, str, LinkTarget | None, int]]] = [[]]
        line_run_ids: list[list[int]] = [[]]
        cur_w = 0

        def _push_line() -> None:
            nonlocal cur_w
            if lines[-1]:
                lines.append([])
                line_run_ids.append([])
                cur_w = 0

        for run_idx, (text, style, lt) in enumerate(runs):
            if not text:
                continue
            fnt = font_map.get(style, self._table_font)
            is_code = style in ("code", "code_bold")
            pad = code_pad if is_code else 0
            chunks = re.findall(r"[A-Za-z0-9_./:-]+|\s+|.", text)
            for ch in chunks:
                if ch == "\n":
                    _push_line()
                    continue
                can_merge = (
                    bool(lines[-1])
                    and line_run_ids[-1][-1] == run_idx
                    and lines[-1][-1][1] == style
                    and lines[-1][-1][2] is lt
                )
                if can_merge:
                    prev_t, prev_s, prev_l, prev_w = lines[-1][-1]
                    merged = prev_t + ch
                    new_w = fnt.measure(merged) + pad
                    delta_w = new_w - prev_w
                    if cur_w + delta_w <= max_w:
                        lines[-1][-1] = (merged, prev_s, prev_l, new_w)
                        cur_w += delta_w
                        continue
                cw = fnt.measure(ch) + pad
                if cur_w > 0 and cur_w + cw > max_w:
                    if cw > max_w and len(ch) > 1:
                        _push_line()
                        buf = ""
                        for c_char in ch:
                            cand = buf + c_char
                            if buf and fnt.measure(cand) + pad > max_w:
                                lines[-1].append((buf, style, lt, fnt.measure(buf) + pad))
                                line_run_ids[-1].append(run_idx)
                                _push_line()
                                buf = c_char
                            else:
                                buf = cand
                        if buf:
                            bw = fnt.measure(buf) + pad
                            lines[-1].append((buf, style, lt, bw))
                            line_run_ids[-1].append(run_idx)
                            cur_w = bw
                        continue
                    _push_line()
                    if not ch.strip():
                        continue
                lines[-1].append((ch, style, lt, cw))
                line_run_ids[-1].append(run_idx)
                cur_w += cw

        return lines if any(lines) else [[]]

    def _create_table_widget(
        self,
        blk: MdBlock,
        width: int,
        workdir: str,
        extra_workdirs: list[str] | None,
        found_images: list[str],
        *,
        parent_text: tk.Text | None = None,
        embedded_widgets: list[tk.Misc] | None = None,
    ) -> tk.Canvas:
        """Render a crisp GFM Markdown table on a single deterministic tk.Canvas with drag-selection & Ctrl+C."""
        host_txt = parent_text if parent_text is not None else self.text
        ew_list = embedded_widgets if embedded_widgets is not None else self._embedded_widgets
        is_right = self.side == "right"
        border_col = "#6CC642" if is_right else "#D8DEE6"
        hdr_bg = "#80DC54" if is_right else "#F1F5F9"
        row_bg_a = "#95EC69" if is_right else "#FFFFFF"
        row_bg_b = "#8CE65F" if is_right else "#F8FAFC"
        fg_hdr = "#0F172A"
        fg_body = "#1F2937"
        link_fg = "#095496" if is_right else "#087DFF"
        mention_fg = "#0B532B" if is_right else "#0A66C2"
        code_bg = "#7BD64F" if is_right else "#EEF2F6"
        code_fg = "#124116" if is_right else "#1E293B"
        sel_bg = self._sel_bg

        col_count = max(1, len(blk.headers))
        all_rows = [blk.headers, *blk.rows]
        pad_x = self.px(8)
        pad_y = self.px(6)
        line_h = self._table_font.metrics("linespace") + self.px(4)
        table_w = max(self.px(220), width)

        # Smart proportional column widths
        avail_w = table_w - 2
        desired: list[int] = []
        for c in range(col_count):
            sample_w = [self._table_bold_font.measure(_strip_md_syntax_for_measure(blk.headers[c])) + pad_x * 2 + self.px(10)]
            for r in blk.rows[:30]:
                val = r[c] if c < len(r) else ""
                sample_w.append(self._table_font.measure(_strip_md_syntax_for_measure(val)) + pad_x * 2 + self.px(10))
            sample_w.sort()
            p80 = sample_w[min(len(sample_w) - 1, max(0, int(len(sample_w) * 0.8)))]
            desired.append(max(self.px(64), min(p80, int(avail_w * 0.56))))

        min_col = max(self.px(58), min(self.px(96), avail_w // max(col_count, 2)))
        total_des = sum(desired)
        if total_des <= avail_w:
            scale_up = avail_w / max(1, total_des)
            col_widths = [max(min_col, int(d * scale_up)) for d in desired]
        else:
            extras = [max(0, d - min_col) for d in desired]
            rem = max(0, avail_w - min_col * col_count)
            sum_ex = sum(extras)
            if sum_ex > 0:
                col_widths = [min_col + int(rem * (ex / sum_ex)) for ex in extras]
            else:
                col_widths = [avail_w // col_count] * col_count
        diff = avail_w - sum(col_widths)
        if diff != 0:
            widest_i = max(range(col_count), key=lambda idx: col_widths[idx])
            col_widths[widest_i] = max(self.px(48), col_widths[widest_i] + diff)

        # Pre-layout every cell deterministically to compute exact row heights & total Canvas height
        laid_out: list[tuple[int, list[list[list[tuple[str, str, LinkTarget | None, int]]]]]] = []
        total_h = 2
        for r_idx, row in enumerate(all_rows):
            is_hdr = r_idx == 0
            row_wrapped: list[list[list[tuple[str, str, LinkTarget | None, int]]]] = []
            max_lines = 1
            for c_idx in range(col_count):
                cell_txt = row[c_idx] if c_idx < len(row) else ""
                runs = self._tokenize_cell_runs(cell_txt, is_hdr, workdir, extra_workdirs, found_images)
                wlines = self._wrap_cell_runs(runs, max(self.px(24), col_widths[c_idx] - pad_x * 2))
                row_wrapped.append(wlines)
                if len(wlines) > max_lines:
                    max_lines = len(wlines)
            row_h = max_lines * line_h + pad_y * 2
            laid_out.append((row_h, row_wrapped))
            total_h += row_h

        cv = tk.Canvas(
            host_txt,
            width=table_w,
            height=total_h,
            bg=row_bg_a,
            highlightthickness=0,
            borderwidth=0,
            takefocus=False,
        )

        font_map = {
            "normal": self._table_font,
            "bold": self._table_bold_font,
            "code": self._table_code_font,
            "code_bold": self._table_code_font,
            "link": self._table_bold_font,
            "mention": self._table_bold_font,
            "strike": self._table_font,
        }
        cell_rects: list[tuple[int, int, int, int, int, int, str]] = []
        link_items: dict[int, LinkTarget] = {}
        y = 1

        for r_idx, (row_h, row_wrapped) in enumerate(laid_out):
            is_hdr = r_idx == 0
            bg = hdr_bg if is_hdr else (row_bg_a if (r_idx % 2 == 1) else row_bg_b)
            cv.create_rectangle(1, y, table_w - 1, y + row_h, fill=bg, outline="", tags=("tbl_bg",))

            x = 1
            for c_idx, wlines in enumerate(row_wrapped):
                cw = col_widths[c_idx]
                raw_cell = all_rows[r_idx][c_idx] if c_idx < len(all_rows[r_idx]) else ""
                cell_rects.append((r_idx, c_idx, x, y, x + cw, y + row_h, raw_cell))
                align = blk.alignments[c_idx] if c_idx < len(blk.alignments) else "left"

                ly = y + pad_y
                for seg_line in wlines:
                    line_w = sum(seg[3] for seg in seg_line)
                    if align == "center":
                        lx = x + max(pad_x, (cw - line_w) // 2)
                    elif align == "right":
                        lx = x + max(pad_x, cw - pad_x - line_w)
                    else:
                        lx = x + pad_x

                    for seg_txt, style, lt, seg_w in seg_line:
                        fnt = font_map.get(style, self._table_font)
                        if style in ("code", "code_bold"):
                            cv.create_rectangle(
                                lx,
                                ly + self.px(1),
                                lx + seg_w,
                                ly + line_h - self.px(2),
                                fill=code_bg,
                                outline="",
                                tags=("tbl_bg",),
                            )
                            cv.create_text(
                                lx + self.px(2),
                                ly + line_h // 2,
                                text=seg_txt,
                                font=fnt,
                                fill=code_fg,
                                anchor="w",
                                tags=("tbl_fg",),
                            )
                        elif style == "link" and lt is not None:
                            item_id = cv.create_text(
                                lx,
                                ly + line_h // 2,
                                text=seg_txt,
                                font=fnt,
                                fill=link_fg,
                                anchor="w",
                                tags=("tbl_link", "tbl_fg"),
                            )
                            link_items[item_id] = lt
                        else:
                            col_fg = mention_fg if style == "mention" else (fg_hdr if is_hdr else fg_body)
                            if style == "strike":
                                col_fg = "#6B7280"
                            cv.create_text(
                                lx,
                                ly + line_h // 2,
                                text=seg_txt,
                                font=fnt,
                                fill=col_fg,
                                anchor="w",
                                tags=("tbl_fg",),
                            )
                            if style == "strike":
                                mid_y = ly + line_h // 2
                                cv.create_line(lx, mid_y, lx + seg_w, mid_y, fill="#6B7280", width=1, tags=("tbl_fg",))
                        lx += seg_w
                    ly += line_h

                x += cw
                if c_idx < col_count - 1:
                    cv.create_line(x, y, x, y + row_h, fill=border_col, width=1, tags=("tbl_fg",))

            y += row_h
            if r_idx < len(laid_out) - 1:
                cv.create_line(1, y, table_w - 1, y, fill=border_col, width=1, tags=("tbl_fg",))

        # Crisp 1px outer border
        cv.create_rectangle(0, 0, table_w - 1, total_h - 1, outline=border_col, width=1, tags=("tbl_fg",))

        # Build Markdown text of this table for convenient right-click copy
        md_lines = [
            "| " + " | ".join(blk.headers) + " |",
            "| " + " | ".join("---" for _ in blk.headers) + " |",
            *("| " + " | ".join(r) + " |" for r in blk.rows),
        ]
        table_md = "\n".join(md_lines)

        sel_state: dict = {
            "anchor_xy": None,
            "anchor_rc": None,
            "dragged": False,
            "span": None,  # (r0, r1, c0, c1)
        }

        def _hit_link(ev) -> LinkTarget | None:
            ids = cv.find_overlapping(ev.x - 2, ev.y - 2, ev.x + 2, ev.y + 2)
            for iid in reversed(ids):
                if iid in link_items:
                    return link_items[iid]
            return None

        def _hit_cell(px_x: int, px_y: int) -> tuple[int, int] | None:
            for r_i, c_i, x0, y0, x1, y1, _txt in cell_rects:
                if x0 <= px_x <= x1 and y0 <= px_y <= y1:
                    return (r_i, c_i)
            return None

        def _paint_selection(span: tuple[int, int, int, int] | None) -> None:
            cv.delete("tbl_sel")
            if span is None:
                return
            r_lo, r_hi, c_lo, c_hi = span
            for r_i, c_i, x0, y0, x1, y1, _txt in cell_rects:
                if r_lo <= r_i <= r_hi and c_lo <= c_i <= c_hi:
                    cv.create_rectangle(x0 + 1, y0 + 1, x1 - 1, y1 - 1, fill=sel_bg, outline="", tags=("tbl_sel",))
            cv.tag_raise("tbl_fg")

        def _selected_tsv() -> str:
            span = sel_state["span"]
            if span is None:
                return ""
            r_lo, r_hi, c_lo, c_hi = span
            rows_out: list[str] = []
            for r_i in range(r_lo, r_hi + 1):
                vals: list[str] = []
                for c_i in range(c_lo, c_hi + 1):
                    raw_c = all_rows[r_i][c_i] if (r_i < len(all_rows) and c_i < len(all_rows[r_i])) else ""
                    vals.append(_strip_md_syntax_for_measure(raw_c).strip())
                rows_out.append("\t".join(vals))
            return "\n".join(rows_out)

        def _on_motion(ev) -> None:
            cv.configure(cursor="hand2" if _hit_link(ev) is not None else "xterm")

        def _on_press(ev) -> None:
            cv.focus_set()
            sel_state["anchor_xy"] = (ev.x, ev.y)
            sel_state["anchor_rc"] = _hit_cell(ev.x, ev.y)
            sel_state["dragged"] = False
            sel_state["span"] = None
            _paint_selection(None)

        def _on_drag(ev) -> None:
            anc_xy = sel_state["anchor_xy"]
            anc_rc = sel_state["anchor_rc"]
            if anc_xy is None or anc_rc is None:
                return
            if not sel_state["dragged"]:
                if abs(ev.x - anc_xy[0]) < 4 and abs(ev.y - anc_xy[1]) < 4:
                    return
                sel_state["dragged"] = True
            cur_rc = _hit_cell(max(1, min(table_w - 2, ev.x)), max(1, min(total_h - 2, ev.y))) or anc_rc
            span = (min(anc_rc[0], cur_rc[0]), max(anc_rc[0], cur_rc[0]), min(anc_rc[1], cur_rc[1]), max(anc_rc[1], cur_rc[1]))
            if span != sel_state["span"]:
                sel_state["span"] = span
                _paint_selection(span)

        def _on_release(ev) -> str | None:
            was_drag = sel_state["dragged"]
            sel_state["anchor_xy"] = None
            sel_state["anchor_rc"] = None
            if was_drag:
                return "break"
            lt = _hit_link(ev)
            if lt is None:
                return None
            if lt.kind == "url":
                webbrowser.open(lt.target)
            elif lt.kind == "image" and Path(lt.target).is_file():
                self._on_open_image(lt.target)
            elif Path(lt.target).exists():
                if not open_path_default(lt.target):
                    self._on_notify(f"无法打开：{lt.target}", "warning")
            else:
                self._on_notify(f"未找到本地文件：{lt.target}", "warning")
            return "break"

        def _on_copy_tbl(_ev=None) -> str | None:
            txt_sel = _selected_tsv()
            if txt_sel:
                self._on_copy_text(txt_sel)
                return "break"
            return None

        def _on_right_click(ev) -> str:
            lt = _hit_link(ev)
            if lt is not None:
                self._show_path_menu(ev, lt)
                return "break"
            hit_cell = ""
            for _ri, _ci, x0, y0, x1, y1, txt in cell_rects:
                if x0 <= ev.x <= x1 and y0 <= ev.y <= y1:
                    hit_cell = txt
                    break
            menu = ThemedMenu(self, tearoff=False)
            sel_txt = _selected_tsv()
            if sel_txt:
                menu.add_command(label="复制选中单元格", command=lambda s=sel_txt: self._on_copy_text(s))
            if hit_cell:
                menu.add_command(label="复制单元格内容", command=lambda s=hit_cell: self._on_copy_text(s))
            menu.add_command(label="复制整张表格 (Markdown)", command=lambda s=table_md: self._on_copy_text(s))
            menu.add_command(label="复制整条消息", command=lambda: self._on_copy_text(self._raw_content))
            menu.tk_popup(ev.x_root, ev.y_root)
            return "break"

        cv.bind("<Motion>", _on_motion)
        cv.bind("<ButtonPress-1>", _on_press)
        cv.bind("<B1-Motion>", _on_drag)
        cv.bind("<ButtonRelease-1>", _on_release)
        cv.bind("<Control-c>", _on_copy_tbl)
        cv.bind("<Control-C>", _on_copy_tbl)
        cv.bind("<Button-3>", _on_right_click)

        ew_list.append(cv)
        if self._on_attach_wheel is not None:
            self._on_attach_wheel(cv)
        return cv

    def _on_embedded_text_right_click(self, event, widget: tk.Text, raw_fallback: str) -> str:
        try:
            idx = widget.index(f"@{event.x},{event.y}")
            for tg in widget.tag_names(idx):
                if tg in self._link_targets:
                    self._show_path_menu(event, self._link_targets[tg])
                    return "break"
        except Exception:
            pass
        menu = ThemedMenu(self, tearoff=False)
        try:
            selected = widget.get("sel.first", "sel.last")
        except tk.TclError:
            selected = ""
        if selected:
            menu.add_command(label="复制选中内容", command=lambda s=selected: self._on_copy_text(s))
        if raw_fallback:
            menu.add_command(label="复制单元格/代码块", command=lambda s=raw_fallback: self._on_copy_text(s))
        menu.add_command(label="复制整条消息", command=lambda: self._on_copy_text(self._raw_content))
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _add_link_token(
        self,
        t: tk.Text,
        lt: LinkTarget,
        found_images: list[str],
        base_tags: tuple[str, ...] = (),
    ) -> None:
        if lt.kind == "image" and lt.exists and lt.target not in found_images:
            found_images.append(lt.target)

        tag_name = f"link_{len(self._link_targets)}"
        self._link_targets[tag_name] = lt

        badge = make_file_badge_icon(self, lt.badge_kind, size=self.px(13))
        self._inline_photos.append(badge)
        start_idx = t.index("end-1c")
        t.image_create("end", image=badge, padx=self.px(2))
        tags = (*base_tags, "link_base", tag_name)
        t.insert("end", lt.label, tags)
        end_idx = t.index("end-1c")
        t.tag_add(tag_name, start_idx, end_idx)
        t.tag_add("link_base", start_idx, end_idx)

    def _insert_inline(
        self,
        t: tk.Text,
        segment: str,
        workdir: str,
        extra_workdirs: list[str] | None,
        found_images: list[str],
        base_tags: tuple[str, ...] = (),
        is_streaming: bool = False,
    ) -> None:
        pos = 0
        for m in _INLINE_RE.finditer(segment):
            if m.start() > pos:
                self._insert_safe_text(t, segment[pos:m.start()], base_tags)
            tok = m.group(0)
            if m.group(1) or m.group(2):
                # Markdown ![alt](target) or [label](target)
                is_img_md = bool(m.group(1))
                inner = tok[1:] if is_img_md else tok
                sep = inner.find("](")
                lbl = inner[1:sep].strip()
                raw_tgt = inner[sep + 2:-1].strip()
                lt = _resolve_target(raw_tgt, lbl, workdir, extra_workdirs)
                if lt is not None:
                    self._add_link_token(t, lt, found_images, base_tags=base_tags)
                else:
                    self._insert_safe_text(t, tok, base_tags)
            elif m.group(3):
                # Inline `code` — upgrade to clickable file link if it resolves to an existing local file/dir
                code_txt = tok[1:-1]
                lt = None
                if any(ch in code_txt for ch in ("/", "\\", ".")) and len(code_txt) <= 260 and "\n" not in code_txt:
                    cand = _resolve_target(code_txt, Path(code_txt).name or code_txt, workdir, extra_workdirs)
                    if cand is not None and cand.exists and cand.kind in ("file", "image", "dir"):
                        lt = cand
                if lt is not None:
                    self._add_link_token(t, lt, found_images, base_tags=base_tags)
                else:
                    c_tag = "code_bold" if "bold" in base_tags else "code"
                    self._insert_safe_text(t, code_txt, (*base_tags, c_tag))
            elif m.group(4) or m.group(5) or m.group(6):
                # Inline LaTeX math: \(...\), $$...$$, or $...$
                is_disp_inline = bool(m.group(5))
                if m.group(4) or m.group(5):
                    inner_tex = tok[2:-2].strip()
                    ok_tex = bool(inner_tex)
                else:
                    inner_tex = tok[1:-1].strip()
                    ok_tex = looks_like_inline_math(inner_tex)
                if not ok_tex:
                    self._insert_safe_text(t, tok, base_tags)
                elif is_streaming:
                    self._insert_safe_text(t, prettify_latex_fallback(inner_tex), base_tags)
                else:
                    in_quote = "quote" in base_tags
                    bg_hex = ("#8AE35E" if self.side == "right" else "#F6F8FB") if in_quote else self.fill
                    fg_hex = ("#1B4318" if self.side == "right" else "#475569") if in_quote else "#14181F"
                    fsize = 10.5
                    if "h1" in base_tags:
                        fsize = 13.0
                    elif "h2" in base_tags:
                        fsize = 12.0
                    elif "h3" in base_tags:
                        fsize = 11.2
                    dpi = max(96, round(96 * self.scale))
                    rendered = render_latex_photo(
                        self,
                        inner_tex,
                        display=is_disp_inline,
                        fontsize=fsize,
                        fg_hex=fg_hex,
                        bg_hex=bg_hex,
                        dpi=dpi,
                        max_width=max(self.px(140), self._max_text_w - self.px(16)),
                    )
                    if rendered is not None:
                        photo, _iw, _ih = rendered
                        self._inline_photos.append(photo)
                        t.image_create("end", image=photo, align="center", padx=self.px(1))
                    else:
                        self._insert_safe_text(t, prettify_latex_fallback(inner_tex), base_tags)
            elif m.group(7):
                # **bold** — recurse so **`code`**, **$math$**, and **[link](path)** render properly!
                bold_inner = tok[2:-2]
                next_tags = (*base_tags, "bold_italic" if "italic" in base_tags else "bold")
                self._insert_inline(
                    t, bold_inner, workdir, extra_workdirs, found_images, base_tags=next_tags, is_streaming=is_streaming
                )
            elif m.group(8):
                # ~~strikethrough~~
                self._insert_inline(
                    t, tok[2:-2], workdir, extra_workdirs, found_images, base_tags=(*base_tags, "strike"), is_streaming=is_streaming
                )
            elif m.group(9):
                # *italic*
                it_inner = tok[1:-1]
                next_tags = (*base_tags, "bold_italic" if "bold" in base_tags else "italic")
                self._insert_inline(
                    t, it_inner, workdir, extra_workdirs, found_images, base_tags=next_tags, is_streaming=is_streaming
                )
            elif m.group(10):
                # Bare URL
                clean_url = tok.rstrip(".,;:!?)")
                trailing = tok[len(clean_url):]
                lt = LinkTarget(kind="url", label=clean_url, target=clean_url, badge_kind="url", exists=True)
                self._add_link_token(t, lt, found_images, base_tags=base_tags)
                if trailing:
                    self._insert_safe_text(t, trailing, base_tags)
            elif m.group(11):
                # Bare Windows absolute path
                clean_p = tok.rstrip(".,;:!?)`\"'")
                trailing = tok[len(clean_p):]
                lt = _resolve_target(clean_p, Path(clean_p).name or clean_p, workdir, extra_workdirs)
                if lt is not None:
                    self._add_link_token(t, lt, found_images, base_tags=base_tags)
                else:
                    self._insert_safe_text(t, clean_p, base_tags)
                if trailing:
                    self._insert_safe_text(t, trailing, base_tags)
            elif m.group(12):
                self._insert_safe_text(t, tok, (*base_tags, "mention"))
            pos = m.end()
        if pos < len(segment):
            self._insert_safe_text(t, segment[pos:], base_tags)

    def _render_inline_images(self, image_paths: list[str]) -> None:
        if image_paths == self._rendered_images:
            return
        self._rendered_images = list(image_paths)
        if self.media_box is not None:
            for child in self.media_box.winfo_children():
                child.destroy()
        self._media_photos = []

        if not image_paths:
            if self.media_box is not None and self.media_box.winfo_manager():
                self.media_box.pack_forget()
            return

        if self.media_box is None:
            self.media_box = tk.Frame(self.inner, bg=self.fill, borderwidth=0, highlightthickness=0)

        max_thumb_w = min(self._max_text_w, self.px(360))
        max_thumb_h = self.px(260)
        any_added = False

        for img_path in image_paths[:4]:
            thumb_res = make_inline_thumbnail(self, img_path, max_thumb_w, max_thumb_h, radius=self.px(7))
            if thumb_res is None:
                continue
            photo, orig_w, orig_h = thumb_res
            self._media_photos.append(photo)
            any_added = True

            card = tk.Frame(self.media_box, bg=self.fill, borderwidth=0, highlightthickness=0)
            card.pack(anchor="w", pady=(self.px(8), self.px(2)))

            img_lbl = tk.Label(card, image=photo, bg=self.fill, borderwidth=0, cursor="hand2")
            img_lbl.pack(anchor="w")
            img_lbl.bind("<Button-1>", lambda _e, p=img_path: self._on_open_image(p))
            img_lbl.bind("<Button-3>", lambda e, p=img_path: self._show_path_menu(e, LinkTarget("image", Path(p).name, p, "img", True)))
            Tooltip(img_lbl, f"左键查看大图 · 右键打开所在文件夹\n{img_path}")

            cap_row = tk.Frame(card, bg=self.fill)
            cap_row.pack(fill="x", pady=(self.px(3), 0))
            name_txt = Path(img_path).name
            if len(name_txt) > 28:
                name_txt = name_txt[:25] + "…"
            tk.Label(
                cap_row,
                text=f"{name_txt}  {orig_w}×{orig_h}",
                bg=self.fill,
                fg="#78808C" if self.side == "left" else "#23571A",
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left")

            open_dir_lbl = tk.Label(
                cap_row,
                text="打开文件夹",
                bg=self.fill,
                fg="#087DFF" if self.side == "left" else "#095496",
                font=("Microsoft YaHei UI", 8),
                cursor="hand2",
            )
            open_dir_lbl.pack(side="right", padx=(self.px(10), 0))
            open_dir_lbl.bind("<Button-1>", lambda _e, p=img_path: self._reveal_or_warn(p))

        if any_added:
            if not self.media_box.winfo_manager():
                self.media_box.pack(fill="x", anchor="w")
            if self._on_attach_wheel is not None:
                self._on_attach_wheel(self.media_box)
        elif self.media_box.winfo_manager():
            self.media_box.pack_forget()

    def _find_link_tag(self, widget: tk.Text, event) -> str | None:
        try:
            idx = widget.index(f"@{event.x},{event.y}")
            for tg in widget.tag_names(idx):
                if tg in self._link_targets:
                    return tg
        except tk.TclError:
            pass
        return None

    def _on_link_base_press(self, event, widget: tk.Text) -> None:
        tn = self._find_link_tag(widget, event)
        if tn is not None:
            self._link_press_info = (event.x_root, event.y_root, tn, widget)
        else:
            self._link_press_info = None
        return None

    def _on_link_base_release(self, event, widget: tk.Text) -> str | None:
        info = self._link_press_info
        self._link_press_info = None
        if info is None or info[3] is not widget:
            return None
        if abs(event.x_root - info[0]) > 4 or abs(event.y_root - info[1]) > 4:
            return None
        try:
            if widget.get("sel.first", "sel.last"):
                return None
        except tk.TclError:
            pass
        return self._on_link_click(info[2])

    def _on_link_base_rclick(self, event, widget: tk.Text) -> str | None:
        tn = self._find_link_tag(widget, event)
        if tn is not None:
            return self._on_link_right_click(event, tn)
        return None

    def _on_link_hover(self, widget: tk.Text, tag_name: str, entering: bool) -> None:
        try:
            widget.tag_configure(tag_name, underline=entering)
            widget.configure(cursor="hand2" if entering else "xterm")
        except tk.TclError:
            pass

    def _on_link_click(self, tag_name: str) -> str:
        lt = self._link_targets.get(tag_name)
        if lt is None:
            return "break"
        if lt.kind == "url":
            webbrowser.open(lt.target)
        elif lt.kind == "image" and Path(lt.target).is_file():
            self._on_open_image(lt.target)
        elif Path(lt.target).exists():
            if not open_path_default(lt.target):
                self._on_notify(f"无法打开：{lt.target}", "warning")
        else:
            self._on_notify(f"未找到本地文件：{lt.target}", "warning")
        return "break"

    def _on_link_right_click(self, event, tag_name: str) -> str:
        lt = self._link_targets.get(tag_name)
        if lt is not None:
            self._show_path_menu(event, lt)
        return "break"

    def _on_text_right_click(self, event, widget: tk.Text | None = None) -> str | None:
        w = widget if widget is not None else self.text
        idx = w.index(f"@{event.x},{event.y}")
        hit_tags = w.tag_names(idx)
        # Let specific link tags handle their own menu if pointer is on a link
        for tg in hit_tags:
            if tg in self._link_targets:
                self._show_path_menu(event, self._link_targets[tg])
                return "break"

        menu = ThemedMenu(self, tearoff=False)
        try:
            selected = w.get("sel.first", "sel.last")
        except tk.TclError:
            selected = ""
        if selected:
            menu.add_command(label="复制选中内容", command=lambda s=selected: self._on_copy_text(s))

        # Context-aware timeline segment actions (thinking / tool steps)
        hit_seg: dict | None = None
        for tg in hit_tags:
            if tg in self._tl_seg_tags:
                hit_seg = self._tl_seg_tags[tg]
                break
        if hit_seg is not None:
            kind = hit_seg.get("kind")
            seg_id = str(hit_seg.get("id") or "")
            if kind == "thinking":
                t_val = str(hit_seg.get("text") or "").strip()
                if t_val:
                    done = bool(hit_seg.get("done", False))
                    cur_exp = bool(self._tl_expand_state.get(seg_id, not done))
                    menu.add_command(
                        label="收起思考过程" if cur_exp else "展开思考过程",
                        command=lambda sid=seg_id, d=not done: self._toggle_tl_segment(sid, d),
                    )
                    menu.add_command(label="复制完整思考过程", command=lambda s=t_val: self._on_copy_text(s))
                    menu.add_separator()
            elif kind == "tool":
                detail = str(hit_seg.get("detail") or "").strip()
                output = str(hit_seg.get("output") or "").strip()
                title = str(hit_seg.get("title") or "").strip()
                first_line = detail.splitlines()[0].strip() if detail else ""
                if first_line and len(first_line) <= 260:
                    p = Path(first_line)
                    try:
                        if p.exists():
                            is_d = p.is_dir()
                            menu.add_command(label="打开文件夹" if is_d else "打开文件", command=lambda fp=str(p): self._open_or_warn(fp))
                            menu.add_command(label="打开所在文件夹", command=lambda fp=str(p): self._reveal_or_warn(fp))
                            menu.add_command(label="复制文件夹" if is_d else "复制文件", command=lambda fp=str(p): self._copy_file_or_warn(fp))
                            menu.add_command(label="复制文件路径", command=lambda fp=str(p): self._on_copy_text(fp))
                            menu.add_separator()
                    except OSError:
                        pass
                parts = [p for p in (detail, ("输出:\n" + output) if (detail and output) else output) if p]
                comb = "\n\n".join(parts)
                if comb:
                    cur_exp = bool(self._tl_expand_state.get(seg_id, False))
                    menu.add_command(
                        label="收起步骤详情" if cur_exp else "展开步骤详情",
                        command=lambda sid=seg_id: self._toggle_tl_segment(sid, False),
                    )
                if title:
                    menu.add_command(label="复制步骤标题", command=lambda s=title: self._on_copy_text(s))
                if comb:
                    menu.add_command(label="复制步骤详情", command=lambda s=comb: self._on_copy_text(s))
                menu.add_separator()

        menu.add_command(label="复制整条消息", command=lambda: self._on_copy_text(self._raw_content))
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _show_path_menu(self, event, lt: LinkTarget) -> None:
        menu = ThemedMenu(self, tearoff=False)
        if lt.kind == "url":
            menu.add_command(label="在浏览器中打开链接", command=lambda: webbrowser.open(lt.target))
            menu.add_command(label="复制链接地址", command=lambda: self._on_copy_text(lt.target))
        else:
            if lt.kind == "image":
                menu.add_command(label="查看大图预览", command=lambda: self._open_img_or_warn(lt.target))
                menu.add_command(label="用系统默认程序打开", command=lambda: self._open_or_warn(lt.target))
            elif lt.kind == "dir":
                menu.add_command(label="打开文件夹", command=lambda: self._open_or_warn(lt.target))
            else:
                menu.add_command(label="打开文件", command=lambda: self._open_or_warn(lt.target))
            menu.add_command(label="打开所在文件夹", command=lambda: self._reveal_or_warn(lt.target))
            menu.add_separator()
            menu.add_command(
                label="复制文件夹" if lt.kind == "dir" else "复制文件",
                command=lambda: self._copy_file_or_warn(lt.target),
            )
            menu.add_command(label="复制文件路径", command=lambda: self._on_copy_text(lt.target))
        menu.tk_popup(event.x_root, event.y_root)

    def _open_img_or_warn(self, path: str) -> None:
        if Path(path).is_file():
            self._on_open_image(path)
        else:
            self._on_notify(f"图片文件不存在：{path}", "warning")

    def _open_or_warn(self, path: str) -> None:
        if not open_path_default(path):
            self._on_notify(f"文件或目录不存在：{path}", "warning")

    def _reveal_or_warn(self, path: str) -> None:
        if not reveal_in_explorer(path):
            self._on_notify(f"找不到路径：{path}", "warning")

    def _copy_file_or_warn(self, path: str) -> None:
        if copy_file_to_clipboard(path):
            self._on_notify(f"已复制文件到剪贴板：{Path(path).name}", "success")
        else:
            self._on_notify(f"复制文件失败（文件不存在或剪贴板被占用）：{path}", "warning")

    def _fit_text_widget_size(
        self,
        host: tk.Frame,
        tw: tk.Text,
        target_w: int,
        embedded_widgets: list[tk.Misc],
    ) -> None:
        line_h = self._body_linespace + self.px(5)
        # Fast exact measurement when already mapped at the same width (eliminates 1-frame overshoot jitter!)
        if tw.winfo_ismapped() and tw.winfo_width() >= self.px(32) and not embedded_widgets and abs(host.winfo_width() - target_w) <= 2:
            try:
                ypix = int(tw.tk.call(tw._w, "count", "-update", "-ypixels", "1.0", "end"))
                if ypix > 0:
                    exact_h = max(line_h, ypix + self.px(6))
                    host.configure(width=target_w, height=exact_h)
                    tw.yview_moveto(0.0)
                    return
            except Exception:
                pass
        rendered = tw.get("1.0", "end-1c")
        lines = rendered.splitlines() or ["…"]
        est_lines = 0
        em = self._em_px
        ascii_w = em * 0.56
        tw_px = max(1.0, float(target_w))
        for line in lines:
            if not line:
                est_lines += 1
            else:
                n = len(line)
                est_w = sum(em if ord(ch) > 127 else ascii_w for ch in line) if n <= 240 else n * (em * 0.72)
                est_lines += max(1, int((est_w + tw_px - 1) // tw_px))
        embed_h = 0
        for ew in embedded_widgets:
            try:
                eh = ew.winfo_reqheight()
                if eh > 1:
                    embed_h += eh + self.px(10)
            except Exception:
                pass
        est_h = max(line_h, est_lines * line_h + embed_h + self.px(8))
        host.configure(width=target_w, height=est_h)
        try:
            tw.yview_moveto(0.0)
        except Exception:
            pass

    def _fit_size(self, target_w: int) -> None:
        self._fit_text_widget_size(self.text_host, self.text, target_w, self._embedded_widgets)

    def _sync_exact_height(self) -> bool | None:
        """Report whether the estimated height changed, or None if not yet measurable."""
        if not self.winfo_exists() or not self.text.winfo_exists():
            return None
        try:
            if not self.text.winfo_ismapped() or self.text.winfo_width() < self.px(32):
                return None
            # Embedded code widgets must settle before Tk counts their lines.
            embedded_resized = False
            for sync_fn in self._embedded_syncs:
                if sync_fn():
                    embedded_resized = True
            tool_resized = self._fit_tool_detail_height() if self._tool_expanded else False
            if embedded_resized or tool_resized:
                self.text.update_idletasks()
            line_h = self._body_linespace + self.px(5)
            ypix = int(self.text.tk.call(self.text._w, "count", "-update", "-ypixels", "1.0", "end"))
            exact_h = max(line_h, ypix + self.px(6))
            if ypix <= 0 and not self._embedded_widgets:
                res = self.text.tk.call(self.text._w, "count", "-update", "-displaylines", "1.0", "end")
                display_lines = max(1, int(res))
                if display_lines > 1:
                    exact_h = display_lines * line_h + self.px(6)
            self.text.yview_moveto(0.0)
            if abs(self.text_host.winfo_reqheight() - exact_h) > 1:
                self.text_host.configure(height=exact_h)
                return True
            return tool_resized
        except Exception:
            return None


class _MessageRow:
    __slots__ = (
        "msg_id",
        "msg",
        "outer",
        "bubble",
        "header",
        "status_var",
        "meta_var",
        "retry_btn",
        "config_btn",
        "y",
        "height",
        "win_id",
        "mounted_y",
        "mounted_w",
        "synced_once",
        "materialized_w",
        "last_used",
    )

    def __init__(self, msg: ChatMessage, height: int) -> None:
        self.msg_id = msg.id
        self.msg = msg
        self.outer: tk.Frame | None = None
        self.bubble: SpeechBubble | None = None
        self.header: tk.Frame | None = None
        self.status_var: tk.StringVar | None = None
        self.meta_var: tk.StringVar | None = None
        self.retry_btn: tk.Label | None = None
        self.config_btn: tk.Label | None = None
        self.y: int = 0
        self.height: int = height
        self.win_id: int | None = None
        self.mounted_y: int = -1
        self.mounted_w: int = -1
        self.synced_once: bool = False
        self.materialized_w: int = 0
        self.last_used: int = 0


class _VirtualChatViewport(tk.Frame):
    """Frame-based virtualized viewport for chat rows using place() instead of Canvas.create_window().

    Avoids tk-native-win's Canvas DisplayWinItem WS_EX_COMPOSITED + synchronous RedrawWindow pass,
    which conflicts with TkTextNativePaint skipping tk.Text widgets that hold embedded images/windows
    (tables, code cards, inline icons, emoji) and causes solid black rectangles while scrolling.
    """

    def __init__(
        self,
        master: tk.Misc,
        *,
        background: str = CHAT_BG,
        yscrollcommand: Callable[[str, str], None] | None = None,
        **_kwargs,
    ) -> None:
        super().__init__(master, bg=background, borderwidth=0, highlightthickness=0)
        self._yscrollcommand = yscrollcommand
        self._scroll_y: int = 0
        self._scroll_h: int = 0
        self._next_id: int = 1
        # item_id -> [widget, content_x, content_y, width, anchor, last_placed_y]
        self._items: dict[int, list] = {}
        self._overlay_widget: tk.Widget | None = None
        self.bind("<Configure>", self._on_viewport_configure, add="+")

    def set_overlay_widget(self, widget: tk.Widget | None) -> None:
        self._overlay_widget = widget

    def configure(self, cnf=None, **kw):  # type: ignore[override]
        if "yscrollcommand" in kw:
            self._yscrollcommand = kw.pop("yscrollcommand")
        if "scrollregion" in kw:
            sr = kw.pop("scrollregion")
            if sr is not None and len(sr) >= 4:
                self._scroll_h = max(0, int(round(float(sr[3]) - float(sr[1]))))
                self._clamp_and_notify(reposition=True)
        if kw or cnf:
            return super().configure(cnf, **kw)
        return None

    config = configure

    def _view_h(self) -> int:
        return max(1, self.winfo_height())

    def _max_y(self) -> int:
        return max(0, self._scroll_h - self._view_h())

    def canvasy(self, screeny: int | float) -> float:
        return float(self._scroll_y + int(screeny))

    def create_window(
        self,
        coords: tuple[int | float, int | float],
        *,
        window: tk.Widget,
        anchor: str = "nw",
        width: int | float = 0,
    ) -> int:
        wid = self._next_id
        self._next_id += 1
        x = int(round(coords[0]))
        y = int(round(coords[1]))
        w = int(round(width)) if width else max(1, self.winfo_width())
        py = y - self._scroll_y
        self._items[wid] = [window, x, y, w, anchor, py]
        window.place(x=x, y=py, width=w, anchor=anchor)
        overlay = self._overlay_widget
        if overlay is not None and overlay is not window:
            try:
                if overlay.winfo_exists():
                    window.lower(overlay)
            except tk.TclError:
                pass
        return wid

    def coords(self, wid: int, x: int | float, y: int | float) -> None:
        rec = self._items.get(wid)
        if rec is None:
            return
        win = rec[0]
        ix = int(round(x))
        iy = int(round(y))
        py = iy - self._scroll_y
        changed = (ix != rec[1]) or (py != rec[5])
        rec[1] = ix
        rec[2] = iy
        rec[5] = py
        if changed:
            try:
                if win.winfo_exists():
                    win.place_configure(x=ix, y=py)
            except tk.TclError:
                pass

    def itemconfigure(self, wid: int, *, width: int | float | None = None) -> None:
        rec = self._items.get(wid)
        if rec is None or width is None:
            return
        w = int(round(width))
        if w != rec[3]:
            rec[3] = w
            win = rec[0]
            try:
                if win.winfo_exists():
                    win.place_configure(width=w)
            except tk.TclError:
                pass

    def delete(self, wid: int) -> None:
        rec = self._items.pop(wid, None)
        if rec is None:
            return
        win = rec[0]
        try:
            if win.winfo_exists():
                win.place_forget()
        except tk.TclError:
            pass

    def _reposition_all(self) -> None:
        sy = self._scroll_y
        for rec in self._items.values():
            win, x, y, _w, _anc, last_py = rec
            py = y - sy
            if py == last_py:
                continue
            rec[5] = py
            try:
                if win.winfo_exists():
                    win.place_configure(x=x, y=py)
            except tk.TclError:
                pass

    def _notify_yscroll(self) -> None:
        if not self._yscrollcommand:
            return
        vh = self._view_h()
        th = max(vh, self._scroll_h, 1)
        first = max(0.0, min(1.0, self._scroll_y / float(th)))
        last = max(first, min(1.0, (self._scroll_y + vh) / float(th)))
        self._yscrollcommand(f"{first:.6f}", f"{last:.6f}")

    def _clamp_and_notify(self, *, reposition: bool = True) -> None:
        old = self._scroll_y
        self._scroll_y = max(0, min(self._max_y(), self._scroll_y))
        if reposition and self._scroll_y != old:
            self._reposition_all()
        self._notify_yscroll()

    def _on_viewport_configure(self, _event=None) -> None:
        self._clamp_and_notify(reposition=True)

    def yview(self, *args):
        if not args:
            vh = self._view_h()
            th = max(vh, self._scroll_h, 1)
            first = max(0.0, min(1.0, self._scroll_y / float(th)))
            last = max(first, min(1.0, (self._scroll_y + vh) / float(th)))
            return (first, last)
        op = args[0]
        if op == "moveto":
            frac = float(args[1])
            vh = self._view_h()
            th = max(vh, self._scroll_h, 1)
            target = int(round(frac * th))
            new_y = max(0, min(self._max_y(), target))
            if new_y != self._scroll_y:
                self._scroll_y = new_y
                self._reposition_all()
            self._notify_yscroll()
        elif op == "scroll":
            n = int(args[1])
            what = str(args[2]) if len(args) >= 3 else "units"
            if what == "pages":
                delta = n * max(1, int(self._view_h() * 0.9))
            else:
                delta = n
            new_y = max(0, min(self._max_y(), self._scroll_y + delta))
            if new_y != self._scroll_y:
                self._scroll_y = new_y
                self._reposition_all()
            self._notify_yscroll()
        return None

    def yview_moveto(self, frac: float) -> None:
        self.yview("moveto", frac)

    def yview_scroll(self, n: int, what: str) -> None:
        self.yview("scroll", n, what)


class ChatMessageArea(ttk.Frame):
    """Scrollable WeChat chat canvas with lazy materialization, O(log N) viewport windowing, and coalesced 1px scroll."""

    _MAX_MATERIALIZED = 26

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_mention_employee: Callable[[str], None],
        on_copy_text: Callable[[str], None],
        on_retry_message: Callable[[str], None],
        on_open_image: Callable[[str], None],
        on_notify: Callable[[str, str], None],
        on_open_team_config: Callable[[], None] | None = None,
        on_employee_menu: Callable[[str, int, int], str] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(master, **kwargs)
        self.on_mention_employee = on_mention_employee
        self.on_employee_menu = on_employee_menu
        self.on_copy_text = on_copy_text
        self.on_retry_message = on_retry_message
        self.on_open_image = on_open_image
        self.on_notify = on_notify
        self.on_open_team_config = on_open_team_config
        self.scale = self.winfo_fpixels("1i") / 96.0
        self.px = lambda n: max(1, round(n * self.scale))

        self._body_font = tkfont.Font(root=self, family="Microsoft YaHei UI", size=10)
        self._bold_font = tkfont.Font(root=self, family="Microsoft YaHei UI", size=10, weight="bold")
        self._code_font = tkfont.Font(root=self, family="Consolas", size=9)
        self._small_font = tkfont.Font(root=self, family="Microsoft YaHei UI", size=8)
        self._body_linespace = max(14, int(self._body_font.metrics("linespace")))
        self._code_linespace = max(12, int(self._code_font.metrics("linespace")))
        self._em_px = max(10.0, float(self._body_font.measure("汉")))
        self._md_fonts = {
            "italic": tkfont.Font(root=self, family="Microsoft YaHei UI", size=10, slant="italic"),
            "bold_italic": tkfont.Font(root=self, family="Microsoft YaHei UI", size=10, weight="bold", slant="italic"),
            "code_bold": tkfont.Font(root=self, family="Consolas", size=9, weight="bold"),
            "h1": tkfont.Font(root=self, family="Microsoft YaHei UI", size=13, weight="bold"),
            "h2": tkfont.Font(root=self, family="Microsoft YaHei UI", size=12, weight="bold"),
            "h3": tkfont.Font(root=self, family="Microsoft YaHei UI", size=11, weight="bold"),
            "h4": tkfont.Font(root=self, family="Microsoft YaHei UI", size=10, weight="bold"),
            "table": tkfont.Font(root=self, family="Microsoft YaHei UI", size=9),
            "table_bold": tkfont.Font(root=self, family="Microsoft YaHei UI", size=9, weight="bold"),
            "table_code": tkfont.Font(root=self, family="Consolas", size=8),
            "tl_hdr": tkfont.Font(root=self, family="Microsoft YaHei UI", size=8),
            "tl_hdr_bold": tkfont.Font(root=self, family="Microsoft YaHei UI", size=8, weight="bold"),
            "tl_think_body": tkfont.Font(root=self, family="Microsoft YaHei UI", size=9),
            "tl_code": tkfont.Font(root=self, family="Consolas", size=8),
            "emoji": tkfont.Font(root=self, family="Segoe UI Emoji", size=10),
        }
        self._copy_icon = vector_icon(self, "copy", self.px(13), color="#8C939E")
        self._avatar_cache: dict[tuple[str, str, str, str], tk.PhotoImage] = {}

        style = ttk.Style(self)
        style.configure("ChatCanvas.Vertical.TScrollbar", background=CHAT_BG, troughcolor=CHAT_BG)

        self.canvas = _VirtualChatViewport(
            self,
            background=CHAT_BG,
        )
        self.bar = ttk.Scrollbar(
            self,
            orient="vertical",
            command=self._on_scrollbar,
            style="ChatCanvas.Vertical.TScrollbar",
        )
        # Managed explicitly by ChatMessageArea's virtualized viewport layout.
        self.bar._tkwebui_auto_hide = False
        self.canvas.configure(yscrollcommand=self._on_yscroll)
        self.canvas.pack(side="left", fill="both", expand=True)

        # Pin font handles on an unmapped offscreen Canvas so WinFont/MeasureCache survive conversation switches.
        self._font_pin_canvas = tk.Canvas(self, width=1, height=1, highlightthickness=0, borderwidth=0)
        for fnt in (self._body_font, self._bold_font, self._code_font, self._small_font, *self._md_fonts.values()):
            self._font_pin_canvas.create_text(-9999, -9999, text="A", font=fnt, state="hidden")

        # Floating "jump to latest message" button (shown whenever scrolled above bottom)
        self._jump_btn_wrap = tk.Frame(
            self.canvas,
            bg="#FFFFFF",
            highlightbackground="#D0D7E2",
            highlightthickness=1,
            bd=0,
        )
        self.canvas.set_overlay_widget(self._jump_btn_wrap)
        self._jump_btn_lbl = tk.Label(
            self._jump_btn_wrap,
            text="↓ 最新消息",
            bg="#FFFFFF",
            fg="#374151",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=self.px(10),
            pady=self.px(5),
            cursor="hand2",
        )
        self._jump_btn_lbl.pack()
        self._jump_btn_lbl.bind("<Button-1>", lambda _e: self._on_jump_bottom_click())
        self._jump_btn_wrap.bind("<Button-1>", lambda _e: self._on_jump_bottom_click())
        self._jump_btn_lbl.bind("<Enter>", lambda _e: self._jump_btn_lbl.configure(bg="#F3F6FA", fg="#07C160"))
        self._jump_btn_lbl.bind("<Leave>", lambda _e: self._jump_btn_lbl.configure(bg="#FFFFFF", fg="#374151"))
        self._jump_btn_visible = False

        self._rows: dict[str, _MessageRow] = {}
        self._row_order: list[_MessageRow] = []
        self._row_bottoms: list[int] = []
        self._mounted_rows: set[_MessageRow] = set()
        self._materialized_rows: list[_MessageRow] = []
        self._expanded_voice_msgs: set[str] = set()
        self._expanded_tool_msgs: set[str] = set()
        self._tl_expand_states: dict[str, dict[str, bool]] = {}
        self._touch_seq: int = 0
        self._empty_win_id: int | None = None
        self._empty_widget: tk.Widget | None = None
        self._messages_cache: dict[str, ChatMessage] = {}
        self._employees_map: dict[str, Employee] = {}
        self._workdir = ""
        self._extra_workdirs: list[str] = []
        self._user_avatar_path = ""
        self._width = 0
        self._view_h = 0
        self._total_h = 0
        self._last_yview: tuple[str, str] = ("", "")
        self._layout_job: str | None = None
        self._viewport_job: str | None = None
        self._resize_job: str | None = None
        self._wheel_job: str | None = None
        self._scroll_idle_job: str | None = None
        self._prefetch_job: str | None = None
        self._wheel_accum: float = 0.0
        self._last_wheel_ts: float = 0.0
        self._scrolling: bool = False
        self._pending_scroll = False
        self._pin_bottom = False

        self._wheel_tag = f"ChatWheel{id(self)}"
        self.bind_class(self._wheel_tag, "<MouseWheel>", self._on_wheel)
        self._attach_wheel(self)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.bind("<Destroy>", self._cleanup, add="+")

    def _max_bubble_width(self) -> int:
        w = max(self._width or self.canvas.winfo_width(), self.px(500))
        return max(self.px(240), min(int(w * 0.76), self.px(800)))

    def _get_cached_avatar(self, initials: str, color: str, image_path: str) -> tk.PhotoImage:
        av_size = self.px(38)
        key = (initials, color, image_path, str(av_size))
        photo = self._avatar_cache.get(key)
        if photo is None:
            photo = make_avatar(self, initials, color, size=av_size, image_path=image_path)
            self._avatar_cache[key] = photo
        return photo

    def _estimate_row_height(self, msg: ChatMessage, max_bubble_w: int) -> int:
        """Pure-Python fast height estimator (zero Tk/Tcl calls) for lazy offscreen rows."""
        if msg.sender_type == "system":
            return self.px(38)

        content = msg.content or "…"
        is_voice_reply = False
        if msg.sender_type == "agent":
            v_part, f_part, is_v = _split_voice_sections(content)
            if is_v:
                is_voice_reply = True
                if f_part and msg.id in self._expanded_voice_msgs:
                    content = f"{v_part}\n\n{f_part}" if v_part else f_part
                else:
                    content = v_part or content
        if msg.sender_type == "user" and msg.attachments:
            att_extra = "\n".join(Path(a).name for a in msg.attachments)
            content = f"{content}\n\n{att_extra}" if content else att_extra

        line_h = self._body_linespace + self.px(5)
        avail_w = max(float(self.px(180)), float(max_bubble_w - self.px(16)))
        em = self._em_px
        ascii_w = em * 0.56

        raw_lines = content.splitlines() or ["…"]
        sample_limit = 160
        est_lines = 0
        code_fences = 0
        table_rows = 0
        math_blocks = 0

        for ln in raw_lines[:sample_limit]:
            s = ln.strip()
            if s.startswith("```") or s.startswith("~~~"):
                code_fences += 1
                continue
            if s.startswith("$$") or s.startswith("\\["):
                math_blocks += 1
                est_lines += 2
                continue
            if "|" in s and s.count("|") >= 2:
                table_rows += 1
                est_lines += 1
                continue
            if not s:
                est_lines += 1
                continue
            n = len(ln)
            if n <= 140:
                w_px = sum(em if ord(ch) > 127 else ascii_w for ch in ln)
            else:
                w_px = n * (em * 0.72)
            est_lines += max(1, int((w_px + avail_w - 1.0) // avail_w))

        if len(raw_lines) > sample_limit:
            ratio = len(raw_lines) / float(sample_limit)
            est_lines = int(est_lines * ratio)

        h = self.px(58) + max(1, est_lines) * line_h
        if is_voice_reply:
            h += self.px(54)
        if msg.timeline and msg.sender_type == "agent" and not is_voice_reply:
            exp_map = self._tl_expand_states.get(msg.id) or {}
            proc_segs, fin_segs = _split_timeline_process(
                [s for s in msg.timeline if isinstance(s, dict) and s.get("kind") in ("thinking", "tool", "text")]
            )
            if proc_segs:
                has_fin = any(s.get("kind") == "text" and str(s.get("text") or "").strip() for s in fin_segs)
                is_live_p = (msg.status == "streaming") and not has_fin
                p_key = "_proc_live" if is_live_p else "_proc_done"
                p_open = bool(exp_map.get(p_key, is_live_p))
                tl_extra = self.px(30)
                if p_open:
                    shown = proc_segs[-6:] if (is_live_p and len(proc_segs) > 7 and not exp_map.get("_proc_live_all")) else proc_segs
                    for seg in shown:
                        k = seg.get("kind")
                        sid = str(seg.get("id") or "")
                        if k == "thinking":
                            tl_extra += self.px(24)
                            if exp_map.get(sid, not seg.get("done")):
                                tl_extra += self.px(88)
                        elif k == "tool":
                            tl_extra += self.px(23)
                            if exp_map.get(sid, False):
                                tl_extra += self.px(100)
                        else:
                            tl_extra += self.px(28)
                h += tl_extra
        elif msg.tool_events:
            h += self.px(28)
            if msg.id in self._expanded_tool_msgs:
                h += min(self.px(190), len(msg.tool_events) * self.px(20) + self.px(18))
        if code_fences >= 2:
            h += (code_fences // 2) * self.px(34)
        if table_rows >= 2:
            h += table_rows * self.px(12) + self.px(14)
        if math_blocks > 0:
            h += math_blocks * self.px(26)

        img_cnt = 0
        for att in msg.attachments or ():
            if Path(att).suffix.lower() in IMAGE_EXTS:
                img_cnt += 1
        if "![" in content or ".png" in content.lower() or ".jpg" in content.lower():
            img_cnt = min(4, max(img_cnt, content.lower().count("![")))
        if img_cnt > 0:
            h += min(4, img_cnt) * self.px(220)

        return max(self.px(56), int(h))

    def _clear_all_rows(self) -> None:
        self._cancel_jobs()
        for row in self._row_order:
            if row.win_id is not None:
                try:
                    self.canvas.delete(row.win_id)
                except tk.TclError:
                    pass
                row.win_id = None
            if row.outer is not None:
                try:
                    if row.outer.winfo_exists():
                        row.outer.destroy()
                except Exception:
                    pass
                row.outer = None
                row.bubble = None
        if self._empty_win_id is not None:
            try:
                self.canvas.delete(self._empty_win_id)
            except tk.TclError:
                pass
            self._empty_win_id = None
        if self._empty_widget is not None:
            try:
                if self._empty_widget.winfo_exists():
                    self._empty_widget.destroy()
            except Exception:
                pass
            self._empty_widget = None
        self._rows.clear()
        self._row_order.clear()
        self._row_bottoms.clear()
        self._mounted_rows.clear()
        self._materialized_rows.clear()
        self._expanded_voice_msgs.clear()
        self._expanded_tool_msgs.clear()
        self._tl_expand_states.clear()
        self._messages_cache.clear()
        self._total_h = 0
        self._last_yview = ("", "")
        self._wheel_accum = 0.0
        self._scrolling = False
        self._set_jump_btn_visible(False)

    def _cancel_jobs(self) -> None:
        for attr in (
            "_layout_job",
            "_viewport_job",
            "_resize_job",
            "_wheel_job",
            "_scroll_idle_job",
            "_prefetch_job",
        ):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, attr, None)

    def load_messages(
        self,
        messages: list[ChatMessage],
        employees_map: dict[str, Employee],
        *,
        workdir: str = "",
        extra_workdirs: list[str] | None = None,
        user_avatar_path: str = "",
    ) -> None:
        self._employees_map = dict(employees_map)
        self._workdir = workdir
        self._extra_workdirs = list(extra_workdirs or [])
        self._user_avatar_path = user_avatar_path
        self._clear_all_rows()
        self._pin_bottom = True
        self._pending_scroll = True

        if not messages:
            empty = tk.Label(
                self.canvas,
                text="暂无聊天记录 · 点击头像或键入 @ 呼叫员工，后续不 @ 自动延续上次员工",
                bg=CHAT_BG,
                fg="#9A9FA8",
                font=("Microsoft YaHei UI", 10),
                pady=self.px(48),
            )
            cw = max(self.px(300), self._width or self.canvas.winfo_width() or self.px(560))
            self._empty_widget = empty
            self._empty_win_id = self.canvas.create_window((0, 0), window=empty, anchor="nw", width=cw)
            self._attach_wheel(empty)
            self._pin_bottom = False
            self._pending_scroll = False
            self._refresh_scrollregion()
            return

        max_w = self._max_bubble_width()
        y = 0
        for msg in messages:
            self._messages_cache[msg.id] = msg
            est_h = self._estimate_row_height(msg, max_w)
            row = _MessageRow(msg, est_h)
            row.y = y
            y += est_h
            self._rows[msg.id] = row
            self._row_order.append(row)
            self._row_bottoms.append(y)
        self._total_h = y + self.px(12)

        self._apply_scrollregion_and_bar()
        self.canvas.yview_moveto(1.0)
        self._sync_visible_rows(measure_mapped=True)
        self.canvas.yview_moveto(1.0)
        self._update_jump_btn()
        self._schedule_prefetch()
        # One clean settle pass after Tk finishes first map/geometry pass
        self.after(35, self._settle_initial_bottom)

    def _settle_initial_bottom(self) -> None:
        if not self.winfo_exists() or not self._pin_bottom:
            return
        if any(row.win_id is not None and not row.synced_once for row in self._mounted_rows):
            self._sync_visible_rows(measure_mapped=True)
            self.canvas.yview_moveto(1.0)
            self._update_jump_btn()

    def add_message(
        self,
        msg: ChatMessage,
        employees_map: dict[str, Employee],
        *,
        workdir: str = "",
        extra_workdirs: list[str] | None = None,
        user_avatar_path: str = "",
    ) -> None:
        self._employees_map = dict(employees_map)
        if workdir:
            self._workdir = workdir
        if extra_workdirs is not None:
            self._extra_workdirs = list(extra_workdirs)
        if user_avatar_path:
            self._user_avatar_path = user_avatar_path
        if self._empty_win_id is not None:
            try:
                self.canvas.delete(self._empty_win_id)
            except tk.TclError:
                pass
            self._empty_win_id = None
        if self._empty_widget is not None:
            try:
                self._empty_widget.destroy()
            except Exception:
                pass
            self._empty_widget = None

        should_scroll = msg.sender_type == "user"
        self._pin_bottom = should_scroll
        self._messages_cache[msg.id] = msg
        est_h = self._estimate_row_height(msg, self._max_bubble_width())
        row = _MessageRow(msg, est_h)
        y = self._row_bottoms[-1] if self._row_bottoms else 0
        row.y = y
        self._rows[msg.id] = row
        self._row_order.append(row)
        self._row_bottoms.append(y + est_h)
        self._total_h = self._row_bottoms[-1] + self.px(12)
        if should_scroll:
            self._pending_scroll = True

        # Let sending finish before building and measuring the new bubble.
        self._schedule_layout()

    def _ensure_error_buttons(self, row: _MessageRow, msg: ChatMessage) -> None:
        if row.header is None:
            return
        if msg.status == "error":
            if row.retry_btn is None:
                row.retry_btn = tk.Label(
                    row.header,
                    text="重试",
                    bg=CHAT_BG,
                    fg="#087DFF",
                    font=self._small_font,
                    cursor="hand2",
                )
                row.retry_btn.bind("<Button-1>", lambda _e, mid=msg.id: self.on_retry_message(mid))
                self._attach_wheel(row.retry_btn)
            if not row.retry_btn.winfo_manager():
                row.retry_btn.pack(side="left", padx=(self.px(6), 0))
            need_cfg = self.on_open_team_config is not None and any(
                k in (msg.content or "") for k in ("API Key", "未在系统中检测到", "agy CLI", "DeepSeek Harness", "dsh")
            )
            if need_cfg:
                if row.config_btn is None:
                    row.config_btn = tk.Label(
                        row.header,
                        text="去配置",
                        bg=CHAT_BG,
                        fg="#07C160",
                        font=self._small_font,
                        cursor="hand2",
                    )
                    row.config_btn.bind("<Button-1>", lambda _e: self.on_open_team_config())  # type: ignore[misc]
                    self._attach_wheel(row.config_btn)
                if not row.config_btn.winfo_manager():
                    row.config_btn.pack(side="left", padx=(self.px(6), 0))
            elif row.config_btn is not None and row.config_btn.winfo_manager():
                row.config_btn.pack_forget()
        else:
            if row.retry_btn is not None and row.retry_btn.winfo_manager():
                row.retry_btn.pack_forget()
            if row.config_btn is not None and row.config_btn.winfo_manager():
                row.config_btn.pack_forget()

    def update_message(self, msg: ChatMessage) -> None:
        row = self._rows.get(msg.id)
        if row is None:
            return
        row.msg = msg
        self._messages_cache[msg.id] = msg
        self._pin_bottom = False

        # If this row is currently unmaterialized offscreen, update height estimate only (zero Tk churn!)
        if row.outer is None or row.bubble is None:
            new_est = self._estimate_row_height(msg, self._max_bubble_width())
            if abs(new_est - row.height) > 2:
                idx = self._row_order.index(row)
                row.height = new_est
                self._recompute_offsets_from(idx)
                self._apply_scrollregion_and_bar()
            return

        if msg.status == "error":
            row.bubble.recolor(ERROR_BUBBLE, ERROR_BORDER)
        elif msg.sender_type == "agent":
            row.bubble.recolor(AGENT_BUBBLE, AGENT_BORDER)
        if msg.timeline and msg.sender_type == "agent":
            row.bubble.set_timeline(
                msg.timeline,
                self._max_bubble_width(),
                content=msg.content,
                is_error=(msg.status == "error"),
                is_streaming=(msg.status == "streaming"),
                workdir=self._workdir,
                extra_workdirs=self._extra_workdirs,
                attachments=msg.attachments,
                meta=msg.meta,
                timestamp=msg.timestamp,
            )
        else:
            row.bubble.set_tool_events(msg.tool_events)
            row.bubble.set_content(
                msg.content,
                self._max_bubble_width(),
                is_error=(msg.status == "error"),
                is_streaming=(msg.status == "streaming"),
                workdir=self._workdir,
                extra_workdirs=self._extra_workdirs,
                attachments=msg.attachments,
            )
        if row.status_var is not None:
            if msg.status == "streaming":
                row.status_var.set("● 生成中…")
            elif msg.status == "stopped":
                row.status_var.set("已停止")
            elif msg.status == "error":
                row.status_var.set("调用失败")
            else:
                row.status_var.set("")
        if row.meta_var is not None:
            parts = []
            if msg.simulated and "模拟" not in (msg.meta or ""):
                parts.append("模拟")
            if msg.meta:
                parts.append(msg.meta)
            parts.append(msg.timestamp[11:16] if len(msg.timestamp) >= 16 else msg.timestamp)
            row.meta_var.set(" · ".join(p for p in parts if p))
        self._ensure_error_buttons(row, msg)
        row.synced_once = False
        self._schedule_layout()

    def _materialize_row(self, row: _MessageRow) -> None:
        """Lazily build Tk widgets for one row right before it enters the viewport."""
        if row.outer is not None:
            return
        msg = row.msg
        max_w = self._max_bubble_width()
        outer = tk.Frame(
            self.canvas,
            bg=CHAT_BG,
            borderwidth=0,
            highlightthickness=0,
            padx=self.px(18),
            pady=self.px(7),
        )

        if msg.sender_type == "system":
            pill = tk.Label(
                outer,
                text=msg.content,
                bg="#E7E8EC",
                fg="#707683",
                font=self._small_font,
                padx=self.px(10),
                pady=self.px(3),
            )
            pill.pack(anchor="center", pady=self.px(2))
            row.outer = outer
            row.bubble = None
            row.materialized_w = max_w
            row.synced_once = False
            self._touch_seq += 1
            row.last_used = self._touch_seq
            self._materialized_rows.append(row)
            self._attach_wheel(outer)
            return

        if msg.sender_type == "user":
            row_box = tk.Frame(outer, bg=CHAT_BG)
            row_box.pack(anchor="e")

            user_img = resolve_user_avatar(self._user_avatar_path)
            av = self._get_cached_avatar("我", "#07C160", user_img)
            av_lbl = tk.Label(row_box, image=av, bg=CHAT_BG, borderwidth=0)
            av_lbl.pack(side="right", anchor="n", padx=(self.px(8), 0))

            col = tk.Frame(row_box, bg=CHAT_BG)
            col.pack(side="right", anchor="ne")

            meta_row = tk.Frame(col, bg=CHAT_BG)
            meta_row.pack(anchor="e", pady=(0, self.px(3)))
            t_str = msg.timestamp[11:16] if len(msg.timestamp) >= 16 else msg.timestamp
            tk.Label(meta_row, text=t_str, bg=CHAT_BG, fg="#9A9FA8", font=self._small_font).pack(side="right")

            bubble = SpeechBubble(
                col,
                side="right",
                fill=USER_BUBBLE,
                border=USER_BORDER,
                surround=CHAT_BG,
                body_font=self._body_font,
                code_font=self._code_font,
                bold_font=self._bold_font,
                fonts=self._md_fonts,
                scale=self.scale,
                on_open_image=self.on_open_image,
                on_copy_text=self.on_copy_text,
                on_notify=self.on_notify,
                on_attach_wheel=self._attach_wheel,
                body_linespace=self._body_linespace,
                code_linespace=self._code_linespace,
                em_px=self._em_px,
            )
            bubble.pack(anchor="e")
            display_txt = msg.content
            if msg.attachments:
                att_links = "\n".join(f"[{Path(a).name}]({a})" for a in msg.attachments)
                display_txt = f"{display_txt}\n\n{att_links}" if display_txt else att_links
            bubble.set_content(
                display_txt,
                max_w,
                workdir=self._workdir,
                extra_workdirs=self._extra_workdirs,
                attachments=msg.attachments,
            )
            row.outer = outer
            row.bubble = bubble
        else:
            emp = self._employees_map.get(msg.sender_id)
            eng = msg.engine or (emp.engine if emp else "custom")
            eng_meta = ENGINE_META.get(eng, ENGINE_META["custom"])
            av_col = emp.color if emp else eng_meta["color"]
            av_ini = emp.initials if emp else eng_meta["short"]
            av_img = resolve_engine_avatar(eng, emp.avatar_path if emp else "")

            row_box = tk.Frame(outer, bg=CHAT_BG)
            row_box.pack(anchor="w")

            av = self._get_cached_avatar(av_ini, av_col, av_img)
            av_lbl = tk.Label(row_box, image=av, bg=CHAT_BG, borderwidth=0, cursor="hand2")
            av_lbl.pack(side="left", anchor="n", padx=(0, self.px(8)))
            av_lbl.bind("<Button-1>", lambda _e, name=msg.sender_name: self.on_mention_employee(name))
            Tooltip(av_lbl, f"点击 @提及 {msg.sender_name}")

            col = tk.Frame(row_box, bg=CHAT_BG)
            col.pack(side="left", anchor="nw")

            header = tk.Frame(col, bg=CHAT_BG)
            header.pack(anchor="w", pady=(0, self.px(3)))

            name_lbl = tk.Label(
                header,
                text=msg.sender_name,
                bg=CHAT_BG,
                fg="#5E6470",
                font=self._small_font,
                cursor="hand2",
            )
            name_lbl.pack(side="left")
            name_lbl.bind("<Button-1>", lambda _e, name=msg.sender_name: self.on_mention_employee(name))
            if self.on_employee_menu and emp and eng != "custom":
                for widget in (av_lbl, name_lbl):
                    widget.bind("<Button-3>", lambda ev, eid=emp.id:
                                self.on_employee_menu(eid, ev.x_root, ev.y_root))

            badge = tk.Label(
                header,
                text=eng_meta["short"],
                bg=eng_meta["tint"],
                fg=eng_meta["color"],
                font=("Microsoft YaHei UI", 7, "bold"),
                padx=self.px(5),
                pady=0,
            )
            badge.pack(side="left", padx=(self.px(6), 0))

            status_var = tk.StringVar(
                value="● 生成中…" if msg.status == "streaming" else ("调用失败" if msg.status == "error" else ("已停止" if msg.status == "stopped" else ""))
            )
            status_lbl = tk.Label(
                header,
                textvariable=status_var,
                bg=CHAT_BG,
                fg="#07C160" if msg.status != "error" else "#D54B58",
                font=self._small_font,
            )
            status_lbl.pack(side="left", padx=(self.px(6), 0))

            meta_parts = []
            if msg.simulated and "模拟" not in (msg.meta or ""):
                meta_parts.append("模拟")
            if msg.meta:
                meta_parts.append(msg.meta)
            meta_parts.append(msg.timestamp[11:16] if len(msg.timestamp) >= 16 else msg.timestamp)
            meta_var = tk.StringVar(value=" · ".join(p for p in meta_parts if p))
            tk.Label(header, textvariable=meta_var, bg=CHAT_BG, fg="#9A9FA8", font=self._small_font).pack(
                side="left", padx=(self.px(6), 0)
            )

            copy_btn = tk.Label(header, image=self._copy_icon, bg=CHAT_BG, cursor="hand2")
            copy_btn.pack(side="left", padx=(self.px(6), 0))
            copy_btn.bind("<Button-1>", lambda _e, mid=msg.id: self._copy_msg(mid))
            Tooltip(copy_btn, "复制回复")

            def _on_toggle_voice(expanded: bool, r: _MessageRow = row) -> None:
                if expanded:
                    self._expanded_voice_msgs.add(r.msg_id)
                else:
                    self._expanded_voice_msgs.discard(r.msg_id)

            def _on_toggle_tool(expanded: bool, r: _MessageRow = row) -> None:
                if expanded:
                    self._expanded_tool_msgs.add(r.msg_id)
                else:
                    self._expanded_tool_msgs.discard(r.msg_id)

            def _on_tl_layout(r: _MessageRow = row) -> None:
                self.reconcile_row_now(r)

            def _on_atomic_row(mutate_fn: Callable[[], None], r: _MessageRow = row) -> None:
                self.reconcile_row_now(r, mutate_fn)

            tl_state = self._tl_expand_states.setdefault(msg.id, {})
            is_err = msg.status == "error"
            bubble = SpeechBubble(
                col,
                side="left",
                fill=ERROR_BUBBLE if is_err else AGENT_BUBBLE,
                border=ERROR_BORDER if is_err else AGENT_BORDER,
                surround=CHAT_BG,
                body_font=self._body_font,
                code_font=self._code_font,
                bold_font=self._bold_font,
                fonts=self._md_fonts,
                scale=self.scale,
                on_open_image=self.on_open_image,
                on_copy_text=self.on_copy_text,
                on_notify=self.on_notify,
                on_attach_wheel=self._attach_wheel,
                voice_expanded=(msg.id in self._expanded_voice_msgs),
                on_toggle_voice_expand=_on_toggle_voice,
                tool_expanded=(msg.id in self._expanded_tool_msgs),
                on_toggle_tool_expand=_on_toggle_tool,
                timeline_expand_state=tl_state,
                on_timeline_layout_changed=_on_tl_layout,
                on_atomic_update=_on_atomic_row,
                body_linespace=self._body_linespace,
                code_linespace=self._code_linespace,
                em_px=self._em_px,
            )
            bubble.pack(anchor="w")
            if msg.timeline:
                bubble.set_timeline(
                    msg.timeline,
                    max_w,
                    content=msg.content,
                    is_error=is_err,
                    is_streaming=(msg.status == "streaming"),
                    workdir=self._workdir,
                    extra_workdirs=self._extra_workdirs,
                    attachments=msg.attachments,
                    meta=msg.meta,
                    timestamp=msg.timestamp,
                )
            else:
                bubble.set_tool_events(msg.tool_events)
                bubble.set_content(
                    msg.content,
                    max_w,
                    is_error=is_err,
                    is_streaming=(msg.status == "streaming"),
                    workdir=self._workdir,
                    extra_workdirs=self._extra_workdirs,
                    attachments=msg.attachments,
                )

            row.outer = outer
            row.bubble = bubble
            row.header = header
            row.status_var = status_var
            row.meta_var = meta_var
            self._ensure_error_buttons(row, msg)

        row.materialized_w = max_w
        row.synced_once = False
        self._touch_seq += 1
        row.last_used = self._touch_seq
        self._materialized_rows.append(row)
        self._attach_wheel(outer)

    def _evict_far_rows(self) -> None:
        """Keep total Win32 child HWND count bounded by destroying oldest unmounted offscreen rows."""
        if len(self._materialized_rows) <= self._MAX_MATERIALIZED:
            return
        candidates = [
            r for r in self._materialized_rows
            if r.win_id is None and r.outer is not None and r.msg.status != "streaming"
        ]
        if not candidates:
            return
        candidates.sort(key=lambda r: r.last_used)
        to_drop = len(self._materialized_rows) - self._MAX_MATERIALIZED
        for row in candidates[:to_drop]:
            try:
                if row.outer is not None and row.outer.winfo_exists():
                    row.outer.destroy()
            except Exception:
                pass
            row.outer = None
            row.bubble = None
            row.header = None
            row.status_var = None
            row.meta_var = None
            row.retry_btn = None
            row.config_btn = None
            try:
                self._materialized_rows.remove(row)
            except ValueError:
                pass

    def _recompute_offsets_from(self, start_idx: int) -> None:
        if start_idx < 0:
            start_idx = 0
        y = self._row_bottoms[start_idx - 1] if start_idx > 0 else 0
        order = self._row_order
        bottoms = self._row_bottoms
        for i in range(start_idx, len(order)):
            row = order[i]
            row.y = y
            y += row.height
            bottoms[i] = y
            if row.win_id is not None and row.mounted_y != row.y:
                self.canvas.coords(row.win_id, 0, row.y)
                row.mounted_y = row.y
        self._total_h = (y + self.px(12)) if order else 0

    def _apply_scrollregion_and_bar(self) -> None:
        cw = max(1, self._width or self.canvas.winfo_width() or self.px(560))
        ch = max(1, self._view_h or self.canvas.winfo_height() or self.px(400))
        self.canvas.configure(scrollregion=(0, 0, cw, max(self._total_h, ch)))
        need = self._total_h > ch
        if need and not self.bar.winfo_manager():
            self.bar.pack(side="right", fill="y")
        elif not need and self.bar.winfo_manager():
            self.bar.pack_forget()

    def _copy_msg(self, msg_id: str) -> None:
        msg = self._messages_cache.get(msg_id)
        if msg:
            self.on_copy_text(msg.content)

    def _is_near_bottom(self) -> bool:
        try:
            _, last = self.canvas.yview()
            return last >= 0.94
        except Exception:
            return True

    def _set_jump_btn_visible(self, show: bool) -> None:
        if show == self._jump_btn_visible:
            return
        self._jump_btn_visible = show
        if show:
            self._jump_btn_wrap.place(
                relx=1.0,
                rely=1.0,
                x=-self.px(18),
                y=-self.px(14),
                anchor="se",
            )
            self._jump_btn_wrap.lift()
        else:
            self._jump_btn_wrap.place_forget()

    def _update_jump_btn(self, last_frac: float | None = None) -> None:
        if not self.winfo_exists():
            return
        ch = max(1, self._view_h or self.canvas.winfo_height())
        if self._total_h <= ch + self.px(80):
            self._set_jump_btn_visible(False)
            return
        if last_frac is None:
            try:
                _, last_frac = self.canvas.yview()
            except Exception:
                last_frac = 1.0
        remaining_px = (1.0 - float(last_frac)) * self._total_h
        self._set_jump_btn_visible(remaining_px > self.px(120))

    def _on_jump_bottom_click(self) -> None:
        self._pin_bottom = True
        self.scroll_to_bottom()
        self.after(30, self._settle_initial_bottom)

    def _mark_scrolling(self) -> None:
        self._scrolling = True
        if self._prefetch_job is not None:
            try:
                self.after_cancel(self._prefetch_job)
            except tk.TclError:
                pass
            self._prefetch_job = None
        if self._scroll_idle_job is not None:
            try:
                self.after_cancel(self._scroll_idle_job)
            except tk.TclError:
                pass
        self._scroll_idle_job = self.after(140, self._on_scroll_idle)

    def _on_scroll_idle(self) -> None:
        self._scroll_idle_job = None
        self._scrolling = False
        if not self.winfo_exists():
            return
        self._sync_visible_rows(measure_mapped=True)
        self._schedule_prefetch()

    def _on_scrollbar(self, *args) -> None:
        self._pin_bottom = False
        self._mark_scrolling()
        self.canvas.yview(*args)
        if self._viewport_job is not None:
            try:
                self.after_cancel(self._viewport_job)
            except tk.TclError:
                pass
            self._viewport_job = None
        self._sync_visible_rows(measure_mapped=False)

    def _on_yscroll(self, first: str, last: str) -> None:
        self.bar.set(first, last)
        pair = (first, last)
        if pair != self._last_yview:
            self._last_yview = pair
            if self._resize_job is None:
                self._schedule_viewport_sync()
        try:
            self._update_jump_btn(float(last))
        except ValueError:
            pass

    def scroll_to_bottom(self) -> None:
        if not self.winfo_exists():
            return
        self._apply_scrollregion_and_bar()
        self.canvas.yview_moveto(1.0)
        self._sync_visible_rows(measure_mapped=True)
        self.canvas.yview_moveto(1.0)
        self._update_jump_btn()

    def _on_canvas_configure(self, event=None) -> None:
        w = event.width if event is not None else self.canvas.winfo_width()
        h = event.height if event is not None else self.canvas.winfo_height()
        width_changed = False
        height_changed = False
        if h > 20 and h != self._view_h:
            self._view_h = h
            height_changed = True
        if w != self._width and w > 40:
            self._width = w
            width_changed = True
            if self._empty_win_id is not None:
                self.canvas.itemconfigure(self._empty_win_id, width=w)
            for row in self._mounted_rows:
                if row.win_id is not None and row.mounted_w != w:
                    self.canvas.itemconfigure(row.win_id, width=w)
                    row.mounted_w = w
            if self._resize_job is not None:
                self.after_cancel(self._resize_job)
            self._resize_job = self.after(120, self._reflow_bubbles)
        # During live horizontal drag-resize, defer layout/reconcile until _reflow_bubbles settles.
        if height_changed and not width_changed and self._resize_job is None:
            self._schedule_layout()

    def _reflow_bubbles(self) -> None:
        self._resize_job = None
        if not self.winfo_exists() or not self._row_order:
            return
        max_w = self._max_bubble_width()
        for row in self._row_order:
            msg = row.msg
            if row.outer is None:
                row.height = self._estimate_row_height(msg, max_w)
                row.materialized_w = 0
                row.synced_once = False
                continue
            if row.bubble is not None and row.materialized_w != max_w:
                changed = row.bubble.resize_width(max_w)
                row.materialized_w = max_w
                if changed:
                    row.synced_once = False
        self._recompute_offsets_from(0)
        self._apply_scrollregion_and_bar()
        self._sync_visible_rows(measure_mapped=True)

    def reconcile_row_now(self, row: _MessageRow, mutate_fn: Callable[[], None] | None = None) -> None:
        """Synchronously apply a row toggle/mutation + exact height sync + offset reflow in ONE atomic Win32 paint."""
        if not self.winfo_exists():
            return
        self._pin_bottom = False
        lock_child_redraw(self.canvas, True)
        try:
            if mutate_fn is not None:
                mutate_fn()
            if row.outer is None or not row.outer.winfo_exists():
                return
            if row.bubble is not None:
                row.outer.update_idletasks()
                resized = row.bubble._sync_exact_height()
                row.synced_once = (resized is not None)
                if resized:
                    row.outer.update_idletasks()
            new_h = max(self.px(34), row.outer.winfo_reqheight())
            try:
                idx = self._row_order.index(row)
            except ValueError:
                return
            if abs(new_h - row.height) > 1:
                row.height = new_h
                self._recompute_offsets_from(idx)
                self._apply_scrollregion_and_bar()
            # Keep the clicked row stationary (zero delta_above jump for row itself!)
            self._sync_visible_rows(measure_mapped=False)
            self.canvas.update_idletasks()
            self._update_jump_btn()
        finally:
            lock_child_redraw(self.canvas, False)

    def sync_viewport_now(self) -> None:
        """Synchronously reconcile viewport height & visible rows (used by atomic composer height commit)."""
        if not self.winfo_exists():
            return
        if self._layout_job is not None:
            try:
                self.after_cancel(self._layout_job)
            except tk.TclError:
                pass
            self._layout_job = None
        h = self.canvas.winfo_height()
        if h > 20:
            self._view_h = h
        if self._row_order:
            self._apply_scrollregion_and_bar()
            self._sync_visible_rows(measure_mapped=False)
            self._update_jump_btn()

    def _schedule_layout(self, _event=None) -> None:
        if self._layout_job is None:
            # Geometry measurement flushes Tk idle work. Keep chat layout
            # outside that flush so another layout pass cannot reenter it.
            self._layout_job = self.after(1, self._refresh_scrollregion)

    def _schedule_viewport_sync(self) -> None:
        if self._viewport_job is None:
            self._viewport_job = self.after(1, self._run_viewport_sync)

    def _run_viewport_sync(self) -> None:
        self._viewport_job = None
        if not self.winfo_exists():
            return
        self._sync_visible_rows(measure_mapped=not self._scrolling)

    def _schedule_prefetch(self) -> None:
        if self._scrolling or self._prefetch_job is not None or not self._row_order:
            return
        self._prefetch_job = self.after(24, self._run_prefetch_step)

    def _run_prefetch_step(self) -> None:
        self._prefetch_job = None
        if not self.winfo_exists() or self._scrolling or not self._row_order:
            return
        ch = max(1, self._view_h or self.canvas.winfo_height() or self.px(500))
        v_top = self.canvas.canvasy(0)
        v_bot = v_top + ch
        pre_pad = max(int(ch * 0.9), self.px(560))
        pre_top = max(0.0, v_top - pre_pad)
        pre_bot = v_bot + pre_pad

        # Pre-materialize nearby offscreen rows in memory WITHOUT mounting them to Canvas yet
        # (keeps active Win32 Canvas child HWNDs minimal, and pre-settles height via winfo_reqheight!)
        lo = bisect_right(self._row_bottoms, pre_top)
        budget = 2
        built_rows: list[tuple[int, _MessageRow]] = []
        order = self._row_order
        n = len(order)
        for i in range(lo, n):
            row = order[i]
            if row.y > pre_bot:
                break
            if row.outer is None:
                self._materialize_row(row)
                built_rows.append((i, row))
                budget -= 1
                if budget <= 0:
                    break

        if built_rows:
            self.canvas.update_idletasks()
            delta_above = 0
            first_changed = n
            for idx, row in built_rows:
                if row.outer is None:
                    continue
                req_h = row.outer.winfo_reqheight()
                if req_h <= self.px(20):
                    continue
                req_h = max(self.px(34), req_h)
                if abs(req_h - row.height) > 1:
                    diff = req_h - row.height
                    if not self._pin_bottom and row.y < v_top:
                        delta_above += diff
                    row.height = req_h
                    if idx < first_changed:
                        first_changed = idx
            if first_changed < n:
                self._recompute_offsets_from(first_changed)
                self._apply_scrollregion_and_bar()
                if self._pin_bottom:
                    self.canvas.yview_moveto(1.0)
                elif delta_above != 0 and self._total_h > ch:
                    target_y = max(0.0, v_top + delta_above)
                    self.canvas.yview_moveto(min(1.0, target_y / max(1, self._total_h, ch)))
            self._schedule_prefetch()
        else:
            self._evict_far_rows()

    def _measure_and_reconcile(self, rows_with_idx: list[tuple[int, _MessageRow]], v_top: float, ch: int) -> bool:
        if not rows_with_idx:
            return False
        self.canvas.update_idletasks()
        resized_bubbles = False
        for _, row in rows_with_idx:
            if row.outer is None or row.synced_once or not row.outer.winfo_ismapped():
                continue
            resized = row.bubble._sync_exact_height() if row.bubble is not None else False
            row.synced_once = resized is not None
            if resized:
                resized_bubbles = True
        if resized_bubbles:
            self.canvas.update_idletasks()

        delta_above = 0
        first_changed = len(self._row_order)
        for idx, row in rows_with_idx:
            if row.win_id is None or row.outer is None:
                continue
            # Always reconcile row.height with outer.winfo_reqheight() immediately (even before mapping)
            # so row.y + row.height NEVER diverges from actual widget height and NEVER leaves blank gaps!
            new_h = max(self.px(34), row.outer.winfo_reqheight())
            if abs(new_h - row.height) > 1:
                diff = new_h - row.height
                if not self._pin_bottom and row.y < v_top:
                    delta_above += diff
                row.height = new_h
                if idx < first_changed:
                    first_changed = idx

        if first_changed < len(self._row_order):
            self._recompute_offsets_from(first_changed)
            self._apply_scrollregion_and_bar()
            if self._pin_bottom:
                self.canvas.yview_moveto(1.0)
            elif delta_above != 0 and self._total_h > ch:
                target_y = max(0.0, v_top + delta_above)
                self.canvas.yview_moveto(min(1.0, target_y / max(1, self._total_h, ch)))
            self._update_jump_btn()
            return True
        return False

    def _sync_visible_rows(self, *, measure_mapped: bool = False) -> bool:
        """O(log N + K) viewport sync: mount only visible rows, unmount far rows, zero redundant Tk calls."""
        if not self._row_order:
            return False
        cw = max(1, self._width or self.canvas.winfo_width() or self.px(560))
        ch = max(1, self._view_h or self.canvas.winfo_height() or self.px(500))
        v_top = self.canvas.canvasy(0)
        v_bot = v_top + ch
        vis_pad = self.px(180)
        vis_top = max(0.0, v_top - vis_pad)
        vis_bot = v_bot + vis_pad
        unmount_pad = max(int(ch * 0.45), self.px(360))
        unmount_top = v_top - unmount_pad
        unmount_bot = v_bot + unmount_pad

        # 1. Unmount rows that scrolled out of the hysteresis band (keeps active Win32 HWNDs minimal)
        if self._mounted_rows:
            to_unmount: list[_MessageRow] = []
            for row in self._mounted_rows:
                r_top = row.y
                r_bot = r_top + row.height
                if r_bot < unmount_top or r_top > unmount_bot:
                    to_unmount.append(row)
            for row in to_unmount:
                if row.win_id is not None:
                    try:
                        self.canvas.delete(row.win_id)
                    except tk.TclError:
                        pass
                    row.win_id = None
                    row.mounted_y = -1
                    row.mounted_w = -1
                self._mounted_rows.discard(row)

        # 2. Binary-search rows intersecting visible window [vis_top, vis_bot]
        lo = bisect_right(self._row_bottoms, vis_top)
        order = self._row_order
        n = len(order)
        max_w = self._max_bubble_width()
        need_measure: list[tuple[int, _MessageRow]] = []

        for i in range(lo, n):
            row = order[i]
            if row.y > vis_bot:
                break
            self._touch_seq += 1
            row.last_used = self._touch_seq
            if row.outer is None:
                self._materialize_row(row)
            elif row.bubble is not None and row.materialized_w != max_w:
                changed = row.bubble.resize_width(max_w)
                row.materialized_w = max_w
                if changed:
                    row.synced_once = False

            if row.win_id is None:
                row.win_id = self.canvas.create_window(
                    (0, row.y),
                    window=row.outer,
                    anchor="nw",
                    width=cw,
                )
                row.mounted_y = row.y
                row.mounted_w = cw
                self._mounted_rows.add(row)
                if not row.synced_once:
                    need_measure.append((i, row))
            else:
                if row.mounted_y != row.y:
                    self.canvas.coords(row.win_id, 0, row.y)
                    row.mounted_y = row.y
                if row.mounted_w != cw:
                    self.canvas.itemconfigure(row.win_id, width=cw)
                    row.mounted_w = cw
                if measure_mapped and not row.synced_once:
                    need_measure.append((i, row))

        # 3. Only run update_idletasks() + exact height measurement when newly mounted or explicitly requested!
        if measure_mapped and not need_measure:
            for i in range(lo, n):
                row = order[i]
                if row.y > vis_bot:
                    break
                if row.win_id is not None and not row.synced_once and row.outer is not None and row.outer.winfo_ismapped():
                    need_measure.append((i, row))
        changed = self._measure_and_reconcile(need_measure, v_top, ch) if need_measure else False

        # If height reconciliation shifted the viewport, immediately mount any rows now entering [vis_top, vis_bot]
        if changed:
            v_top2 = self.canvas.canvasy(0)
            vis_top2 = max(0.0, v_top2 - vis_pad)
            vis_bot2 = v_top2 + ch + vis_pad
            lo2 = bisect_right(self._row_bottoms, vis_top2)
            extra_measure: list[tuple[int, _MessageRow]] = []
            for i in range(lo2, n):
                row = order[i]
                if row.y > vis_bot2:
                    break
                if row.outer is None:
                    self._materialize_row(row)
                if row.win_id is None:
                    row.win_id = self.canvas.create_window(
                        (0, row.y),
                        window=row.outer,
                        anchor="nw",
                        width=cw,
                    )
                    row.mounted_y = row.y
                    row.mounted_w = cw
                    self._mounted_rows.add(row)
                    if not row.synced_once:
                        extra_measure.append((i, row))
            if extra_measure:
                self._measure_and_reconcile(extra_measure, v_top2, ch)

        if not self._scrolling:
            self._evict_far_rows()
        return changed

    def _refresh_scrollregion(self) -> None:
        self._layout_job = None
        if not self.winfo_exists():
            return
        cw = max(1, self._width or self.canvas.winfo_width() or self.px(560))
        ch = max(1, self._view_h or self.canvas.winfo_height() or self.px(400))

        if not self._row_order:
            self._total_h = ch
            self.canvas.configure(scrollregion=(0, 0, cw, ch))
            if self.bar.winfo_manager():
                self.bar.pack_forget()
            self._set_jump_btn_visible(False)
            return

        # Re-measure only currently mounted dirty rows (avoids scanning every offscreen message)
        dirty_mounted: list[tuple[int, _MessageRow]] = []
        if self._mounted_rows:
            for idx, row in enumerate(self._row_order):
                if row.win_id is not None and not row.synced_once:
                    dirty_mounted.append((idx, row))

        v_top = self.canvas.canvasy(0)
        if dirty_mounted:
            self._measure_and_reconcile(dirty_mounted, v_top, ch)
        else:
            self._apply_scrollregion_and_bar()

        scroll_to_bottom = self._pending_scroll or self._pin_bottom
        if scroll_to_bottom:
            self._pending_scroll = False
            self.canvas.yview_moveto(1.0)

        self._sync_visible_rows(measure_mapped=False)
        if scroll_to_bottom:
            self.canvas.yview_moveto(1.0)
        self._update_jump_btn()

    def _attach_wheel(self, widget: tk.Misc) -> None:
        tags = widget.bindtags()
        if self._wheel_tag not in tags:
            widget.bindtags((tags[0], self._wheel_tag, *tags[1:]))
        for child in widget.winfo_children():
            self._attach_wheel(child)

    def _on_wheel(self, event) -> str | None:
        # Quick reconcile if any mounted row has pending unmeasured height so scroll limits are never stale
        if self._mounted_rows and any(r.win_id is not None and not r.synced_once for r in self._mounted_rows):
            ch_now = max(1, self.canvas.winfo_height() or self._view_h or self.px(400))
            dirty = [(idx, r) for idx, r in enumerate(self._row_order) if r.win_id is not None and not r.synced_once]
            if dirty:
                self._measure_and_reconcile(dirty, self.canvas.canvasy(0), ch_now)
        ch = self.canvas.winfo_height() or self._view_h
        if max(self._total_h, self.canvas._scroll_h) <= ch:
            return None
        self._pin_bottom = False
        self._mark_scrolling()
        # Scale wheel/precision-touchpad delta smoothly into exact pixels (yscrollincrement=1)
        self._wheel_accum += -float(event.delta) * (self.px(88) / 120.0)
        if self._wheel_job is None:
            if (time.monotonic() - self._last_wheel_ts) >= 0.012:
                self._flush_wheel()
            else:
                self._wheel_job = self.after(10, self._flush_wheel)
        return "break"

    def _flush_wheel(self) -> None:
        self._wheel_job = None
        if not self.winfo_exists():
            return
        step = int(self._wheel_accum)
        if step == 0:
            if abs(self._wheel_accum) >= 0.5:
                step = 1 if self._wheel_accum > 0 else -1
            else:
                return
        self._wheel_accum -= step
        self._last_wheel_ts = time.monotonic()
        self.canvas.yview_scroll(step, "units")
        if self._viewport_job is not None:
            try:
                self.after_cancel(self._viewport_job)
            except tk.TclError:
                pass
            self._viewport_job = None
        self._sync_visible_rows(measure_mapped=False)

    def _cleanup(self, event) -> None:
        if event.widget is self:
            self._cancel_jobs()
            self.unbind_class(self._wheel_tag, "<MouseWheel>")
