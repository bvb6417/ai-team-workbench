"""Main WeChat-style AI Team Workbench with Project -> Conversation tree, unified AI Team config, and Software Settings."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from concurrent.futures import Future
import ctypes
from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
from typing import Any, Callable
import uuid
from tkwebui import (
    PALETTE,
    Badge,
    Card,
    Dialogs,
    Dropdown,
    Modal,
    PlaceholderEntry,
    ScrollArea,
    SectionCard,
    SettingRow,
    SquareSwitch,
    ThemedMenu,
    Tooltip,
    WindowChrome,
    apply_theme,
    initial_window_bounds,
    notify,
)
import tkinter as tk
from tkinter import filedialog, ttk

from .engines import (
    CancelToken,
    EFFORT_LABELS,
    DetectionResult,
    InteractionRequest,
    InteractionResponse,
    LocalEngineProfile,
    apply_timeline_event,
    detect_all_engines,
    detect_all_local_profiles,
    detect_engine,
    format_effort_label,
)
from .external_history import (
    detect_project_bindings,
    group_external_by_project,
    list_external_conversations,
    load_external_messages,
)
from .models import (
    ENGINE_META,
    ChatMessage,
    Conversation,
    Employee,
    Project,
    TrustedDevice,
    new_id,
    now_iso,
    short_time,
    read_image_path,
)
from .orchestrator import GroupOrchestrator, UIEvent
from .quota import QuotaReport, QuotaWindow, query_quota
from .paths import (
    get_app_dir,
    get_app_icon_ico,
    get_app_icon_png,
    get_data_dir,
    get_db_file,
    get_workspaces_root,
    resolve_engine_avatar,
    resolve_user_avatar,
)
from .remote_server import MobileRemoteBridge, PendingPairRequest
from .remote_tunnel import find_cloudflared, normalize_custom_remote_origin, parse_ssh_target
from .storage import WorkspaceStore
from .tray_icon import (
    SingleInstanceGuard,
    WindowsTrayIcon,
    bring_window_to_front,
    is_window_foreground,
    is_window_maximized,
)
from .ui_chat_area import ChatMessageArea, lock_child_redraw, open_path_default
from .ui_dialogs import (
    EmployeeEditorDialog,
    ExternalSessionsDialog,
    ImagePreviewDialog,
    MentionPopup,
    NewProjectDialog,
    ToolApprovalDialog,
    UserQuestionDialog,
)
from .ui_icons import make_avatar, make_qr_photo, vector_icon
from .ui_project_tree import TREE_BG, ConversationNode, ProjectNode, ProjectTreeCanvas


RAIL_BG = PALETTE["sidebar"]  # #F5F5F7 — blends seamlessly with WindowChrome
DIVIDER = "#E1E2E8"
WECHAT_GREEN = "#07C160"
WECHAT_GREEN_HOVER = "#06AD56"
SIDEBAR_W = 268
REMOTE_MODE_LABELS = {
    "public": "免费公共隧道（零配置）",
    "external": "已有固定入口（Tailscale / 反代）",
    "ssh": "自建 VPS（域名 + SSH 转发）",
}
REMOTE_MODE_REV = {v: k for k, v in REMOTE_MODE_LABELS.items()}


@dataclass
class _PendingInteraction:
    interaction_id: str
    conv_id: str
    req: InteractionRequest
    cancel_token: CancelToken
    done_ev: threading.Event
    result_box: list[InteractionResponse | None]
    created_at: float = field(default_factory=time.time)
    serialized: dict[str, Any] = field(default_factory=dict)
    dlg: tk.Misc | None = None
    resolved: bool = False

PERM_LABELS = {
    "default": "默认确认",
    "accept_edit": "自动应用编辑",
    "plan": "仅规划 (Plan)",
    "full_auto": "全自动免确认",
}
PERM_REV = {v: k for k, v in PERM_LABELS.items()}
CODEX_SPEEDS = {"": "跟随设置", "default": "标准", "fast": "加速 Fast"}


class AITeamChatApp:
    """Three-column desktop workbench: Project->Conversation tree + WeChat chat canvas + Team drawer."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        instance_guard: SingleInstanceGuard | None = None,
    ) -> None:
        self._instance_guard = instance_guard
        if self._instance_guard is None:
            guard = SingleInstanceGuard()
            if not guard.acquire():
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                sys.exit(0)
            self._instance_guard = guard

        self.root = root
        self._hidden_to_tray = False
        self._tray_restore_zoomed = False
        self._quitting = False
        self.tray: WindowsTrayIcon | None = None
        self.root.title("AI 员工工作台 · Antigravity / Codex / Claude / DeepSeek")
        self._window_icon_photos: list[tk.PhotoImage] = []
        self._apply_window_icon()
        apply_theme(
            self.root,
            font_family="Microsoft YaHei UI",
            font_size=10,
            accent=WECHAT_GREEN,
            accent_hover=WECHAT_GREEN_HOVER,
        )
        self.scale = self.root.winfo_fpixels("1i") / 96.0
        self.px = lambda n: max(1, round(n * self.scale))

        st = ttk.Style(self.root)
        st.configure("DrawerRow.TCheckbutton", background="#F8F9FB", padding=(0, self.px(2)))
        st.map("DrawerRow.TCheckbutton", background=[("active", "#F8F9FB")])

        w, h, x, y = initial_window_bounds(self.root, self.px(1240), self.px(780))
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.minsize(self.px(920), self.px(560))

        self.store = WorkspaceStore()
        self.events: "queue.Queue[UIEvent]" = queue.Queue()
        self._ui_calls: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self._quota_jobs: dict[str, tuple[CancelToken, Future[QuotaReport]]] = {}
        self._quota_view: tuple[str, ttk.Frame] | None = None
        self._quota_labels = {k: tk.StringVar(root) for k in ("codex", "antigravity")}
        self._quota_actions = {k: tk.StringVar(root, "查询额度") for k in self._quota_labels}
        self.orchestrator = GroupOrchestrator(self.events)
        self._interactions_lock = threading.Lock()
        self._pending_interactions: OrderedDict[str, _PendingInteraction] = OrderedDict()
        self._resolved_interactions: OrderedDict[str, str] = OrderedDict()
        self._interaction_queue: list[_PendingInteraction] = []
        self._active_interaction: _PendingInteraction | None = None
        self.orchestrator.set_interaction_handler(self._handle_engine_interaction)
        self._remote_tunnel_busy = False
        self._remote_ui_mode: str = ""
        self._remote_cfg_expanded: bool = False
        self._remote_draft: dict[str, str] | None = None
        self._remote_qr_photo: tk.PhotoImage | None = None
        self._mobile_avatar_cache: dict[tuple[str, int], str] = {}
        self.remote_bridge = MobileRemoteBridge(
            get_bootstrap=self._remote_get_bootstrap,
            get_messages=self._remote_get_messages,
            get_trusted_device=lambda did: self._call_on_ui(lambda: self.store.get_trusted_device(did)),
            on_save_trusted_device=lambda dev: self._call_on_ui(lambda: self._remote_save_device(dev)),
            on_touch_device=lambda did, ip: self._call_on_ui(lambda: self._remote_touch_device(did, ip)),
            on_pending_pair=self._remote_on_pending_pair,
            on_send_message=self._remote_send_message,
            on_stop_conversation=self._remote_stop_conversation,
            on_retry_message=self._remote_retry_message,
            on_create_conversation=self._remote_create_conversation,
            get_allowed_dirs=self._remote_get_allowed_dirs,
            on_mark_read=self._remote_mark_read,
            on_queue_action=self._remote_queue_action,
            get_external_list=self._remote_get_external_list,
            on_open_external=self._remote_open_external,
            on_update_employee=self._remote_update_employee,
            on_query_quota=self._remote_query_quota,
            get_pending_interactions=self._remote_get_pending_interactions,
            on_respond_interaction=self._remote_respond_interaction,
            get_proxy_url=lambda: self.store.settings.proxy_url,
            prefix=self.store.settings.remote_prefix,
            port=self.store.settings.remote_port or 18765,
            custom_remote_url=self.store.settings.remote_custom_url,
            ssh_target=self.store.settings.remote_ssh_target,
            ssh_key=self.store.settings.remote_ssh_key,
            ssh_remote_port=self.store.settings.remote_ssh_remote_port or 18765,
        )
        self.remote_bridge.sync_trusted_devices_cache(self.store.trusted_devices)
        self.remote_bridge.tunnel.set_on_state_change(self._on_remote_tunnel_state_change)
        if self.store.settings.remote_prefix != self.remote_bridge.prefix:
            self.store.settings.remote_prefix = self.remote_bridge.prefix
            self.store.save_settings()
        if self.store.settings.remote_enabled:
            try:
                self.remote_bridge.start()
                if self.remote_bridge.uses_custom_ssh:
                    self.root.after(250, lambda: self._start_or_restart_remote_tunnel(restart=False, silent=True))
            except Exception:
                pass
        self.detections: dict[str, DetectionResult] = detect_all_engines(self.store.settings, probe=False)
        self.profiles: dict[str, LocalEngineProfile] = {
            k: det.profile for k, det in self.detections.items() if det.profile is not None
        }
        if not self.profiles:
            self.profiles = detect_all_local_profiles(self.store.settings)

        self.active_page = "chats"
        self.active_conv_id = self._pick_initial_conversation_id()
        self.drawer_open = True
        self._drawer_user_pref = True
        self._busy_send_mode = "steer"  # "steer" (立即插话) | "queue" (排队续接)
        self.pending_attachments: list[str] = []
        self._draft_attachments: dict[str, list[str]] = {}
        self.mention_popup: MentionPopup | None = None
        self._emp_quick_popup: tk.Toplevel | None = None
        self._conv_status: dict[str, str] = {}
        self._stream_dirty: set[str] = set()
        self._stream_flush_job: str | None = None
        self._photos: list[tk.PhotoImage] = []
        self._drawer_photos: list[tk.PhotoImage] = []
        self._emp_photos: list[tk.PhotoImage] = []
        self._set_photos: list[tk.PhotoImage] = []
        self._quick_photos: list[tk.PhotoImage] = []
        self._quick_holders: dict[str, tuple[tk.Frame, tk.Label]] = {}
        self._rail_buttons: dict[str, tuple[tk.Frame, tk.Label, str]] = {}
        self._emp_effort_hosts: dict[str, ttk.Frame] = {}
        self._emp_grid_cols: int = 2
        self._drawer_sig: tuple | None = None
        self._quick_sig: tuple | None = None
        self._emp_sig: tuple | None = None
        self._remote_sig: tuple | None = None
        self._settings_sig: tuple | None = None
        self._page_dirty: dict[str, bool] = {"employees": True, "remote": True, "settings": True}
        self._resize_job: str | None = None
        self._poll_job: str | None = None
        self._last_root_size: tuple[int, int] = (0, 0)

        self._build_shell()
        self._refresh_cli_badge()
        self._refresh_project_tree()
        self._refresh_quick_mention_bar()
        self._select_conversation(self.active_conv_id, force=True)
        self._switch_page("chats")

        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.bind("<FocusIn>", self._on_root_focus_in, add="+")
        self.root.bind("<Control-n>", self._shortcut_new_conversation)
        self.root.bind("<Control-N>", self._shortcut_new_conversation)
        self.root.bind("<Control-f>", self._shortcut_focus_search)
        self.root.bind("<Control-F>", self._shortcut_focus_search)

        threading.Thread(target=self._probe_engines_bg, daemon=True).start()
        threading.Thread(target=self._sync_project_bindings_bg, daemon=True).start()
        self.root.after(120, self._flush_initial_chrome_paint)
        self._poll_job = self.root.after(40, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._init_tray()

    def _apply_window_icon(self) -> None:
        """Apply the brand 03-呼唤气泡 icon to title bar, Alt-Tab, and Windows taskbar."""
        try:
            ico = get_app_icon_ico()
            if sys.platform == "win32" and ico.is_file():
                self.root.iconbitmap(default=str(ico))
        except Exception:
            pass
        try:
            png = get_app_icon_png()
            if png.is_file():
                from PIL import Image as _Image, ImageTk as _ImageTk

                with _Image.open(png) as raw:
                    im = raw.convert("RGBA")
                    photos = [
                        _ImageTk.PhotoImage(im.resize((sz, sz), _Image.Resampling.LANCZOS), master=self.root)
                        for sz in (256, 64, 32, 16)
                    ]
                self._window_icon_photos = photos
                self.root.iconphoto(True, *photos)
        except Exception:
            pass

    def _on_root_configure(self, event) -> None:
        if event.widget is not self.root:
            return
        sz = (event.width, event.height)
        if sz == self._last_root_size or sz[0] < 100 or sz[1] < 100:
            return
        self._last_root_size = sz
        if self._resize_job is not None:
            try:
                self.root.after_cancel(self._resize_job)
            except tk.TclError:
                pass
        self._resize_job = self.root.after(160, self._on_root_resize_settled)

    def _use_batch_redraw(self) -> bool:
        """Skip WM_SETREDRAW(0) when tk-native-win synchronous painting is active."""
        chrome = getattr(self, "chrome", None)
        return chrome is not None and not getattr(chrome, "_native_paint", False)

    def _force_clean_redraw(self) -> None:
        """Flush Tk geometry and repaint cleanly on stock Tk; keep native Tk direct."""
        chrome = getattr(self, "chrome", None)
        if chrome is None or not self.root.winfo_exists():
            return
        self.root.update_idletasks()
        if not getattr(chrome, "_native_paint", False) and getattr(chrome, "attached", False) and getattr(chrome, "hwnd", None):
            try:
                chrome.u.RedrawWindow(chrome.hwnd, None, None, 0x0001 | 0x0004 | 0x0080 | 0x0100 | 0x0400)
            except Exception:
                pass
        chrome.schedule_cache()

    def _on_root_resize_settled(self) -> None:
        self._resize_job = None
        if self._hidden_to_tray or self._quitting or not self.root.winfo_exists():
            return
        win_w = self.root.winfo_width()
        if win_w < self.px(1020) and self.drawer_open:
            self._set_drawer_visible(False, from_user=False)
        elif win_w >= self.px(1080) and self._drawer_user_pref and not self.drawer_open:
            self._set_drawer_visible(True, from_user=False)

        if self.active_page == "employees":
            avail_w = max(400, win_w - self.px(64))
            want_cols = 2 if avail_w >= self.px(980) else 1
            if want_cols != self._emp_grid_cols:
                self._render_employees_page(force=True)

        self._clamp_composer_height()
        self._force_clean_redraw()

    def _shortcut_new_conversation(self, _event=None) -> str:
        if self.active_page != "chats":
            self._switch_page("chats")
        self._new_conversation_in_current_project()
        return "break"

    def _shortcut_focus_search(self, _event=None) -> str:
        if self.active_page != "chats":
            self._switch_page("chats")
        if hasattr(self, "search_box"):
            self.search_box.focus_set()
        return "break"

    def _flush_initial_chrome_paint(self) -> None:
        chrome = getattr(self, "chrome", None)
        if chrome is None or not self.root.winfo_exists():
            return
        if not getattr(chrome, "attached", False):
            self.root.after(60, self._flush_initial_chrome_paint)
            return
        if not getattr(chrome, "_native_paint", False):
            chrome.begin_update()
            chrome.end_update()
        chrome.schedule_cache()

    def _pick_initial_conversation_id(self) -> str:
        for proj in self.store.projects:
            convs = self.store.get_project_conversations(proj.id)
            if convs:
                return convs[0].id
        if self.store.conversations:
            return self.store.conversations[0].id
        conv = self.store.create_conversation(self.store.projects[0].id, "日常协作对话")
        return conv.id

    def _active_pair(self) -> tuple[Project | None, Conversation | None]:
        conv = self.store.get_conversation(self.active_conv_id)
        if conv is None:
            return None, None
        proj = self.store.get_project(conv.project_id)
        return proj, conv

    def _effective_model_and_effort(self, emp: Employee) -> tuple[str, str]:
        prof = self.profiles.get(emp.engine)
        model = emp.model or (prof.default_model if prof else "") or (
            self.store.settings.engines.get(emp.engine).default_model
            if emp.engine in self.store.settings.engines
            else ""
        )
        effort = emp.reasoning_effort or (prof.default_effort if prof else "")
        return model or "默认", effort

    # ------------------------------------------------------------------
    # Shell & Persistent WindowChrome
    # ------------------------------------------------------------------
    def _build_shell(self) -> None:
        self.shell = tk.Frame(self.root, bg=PALETTE["bg"], borderwidth=0, highlightthickness=0)
        self.shell.pack(fill="both", expand=True)

        self.rail = tk.Frame(self.shell, bg=RAIL_BG, width=self.px(58), borderwidth=0, highlightthickness=0)
        self.rail.pack(side="left", fill="y")
        self.rail.pack_propagate(False)

        tk.Frame(self.shell, bg=DIVIDER, width=1).pack(side="left", fill="y")

        self.main_area = tk.Frame(self.shell, bg=PALETTE["bg"], borderwidth=0, highlightthickness=0)
        self.main_area.pack(side="left", fill="both", expand=True)

        self._build_rail()
        self._build_top_bar()
        tk.Frame(self.main_area, bg=DIVIDER, height=1).pack(fill="x")

        self.page_host = tk.Frame(self.main_area, bg=PALETTE["bg"], borderwidth=0, highlightthickness=0)
        self.page_host.pack(fill="both", expand=True)

        self.pages: dict[str, tk.Frame] = {
            "chats": self._build_chats_page(),
            "employees": self._build_employees_page(),
            "remote": self._build_remote_page(),
            "settings": self._build_settings_page(),
        }

        self.chrome = WindowChrome(
            self.root,
            self.top_bar,
            drag_widgets=self._drag_widgets,
            on_close=self._on_close,
            sidebar=self.rail,
        )

    def _build_rail(self) -> None:
        user_img = resolve_user_avatar(self.store.settings.user_avatar_path)
        me_av = make_avatar(self.root, "我", WECHAT_GREEN, size=self.px(38), radius=self.px(7), image_path=user_img)
        self._photos.append(me_av)
        self.me_rail_lbl = tk.Label(self.rail, image=me_av, bg=RAIL_BG, borderwidth=0, cursor="hand2")
        self.me_rail_lbl.pack(pady=(self.px(15), self.px(18)))
        self.me_rail_lbl.bind("<Button-1>", lambda _e: self._change_user_avatar())
        Tooltip(self.me_rail_lbl, f"{self.store.settings.user_name} · 点击更换个人头像")

        nav_items = [
            ("chats", "chat", "项目与对话"),
            ("employees", "contacts", "AI 员工与配置"),
            ("remote", "phone", "手机远程与信任设备"),
            ("settings", "settings", "软件设置"),
        ]
        for key, icon_name, tip in nav_items:
            holder = tk.Frame(self.rail, bg=RAIL_BG, width=self.px(42), height=self.px(40), cursor="hand2")
            holder.pack(pady=self.px(4))
            holder.pack_propagate(False)
            lbl = tk.Label(holder, bg=RAIL_BG, borderwidth=0, cursor="hand2")
            lbl.place(relx=0.5, rely=0.5, anchor="center")
            for w in (holder, lbl):
                w.bind("<Button-1>", lambda _e, k=key: self._switch_page(k))
                w.bind("<Enter>", lambda _e, k=key, h=holder, l=lbl: self._rail_hover(k, h, l, True))
                w.bind("<Leave>", lambda _e, k=key, h=holder, l=lbl: self._rail_hover(k, h, l, False))
            Tooltip(holder, tip)
            Tooltip(lbl, tip)
            self._rail_buttons[key] = (holder, lbl, icon_name)

        bottom = tk.Frame(self.rail, bg=RAIL_BG)
        bottom.pack(side="bottom", pady=(0, self.px(14)))
        self.rail_sim_lbl = tk.Label(
            bottom,
            text="模拟",
            bg="#E6F7ED",
            fg=WECHAT_GREEN,
            font=("Microsoft YaHei UI", 7, "bold"),
            padx=self.px(4),
            pady=self.px(1),
            cursor="hand2",
        )
        self.rail_sim_lbl.bind("<Button-1>", lambda _e: self._switch_page("settings"))
        Tooltip(self.rail_sim_lbl, "当前处于模拟演示模式（点击前往软件设置）")

        self.rail_cli_var = tk.StringVar(value="0/4")
        self.rail_cli_btn = tk.Label(
            bottom,
            textvariable=self.rail_cli_var,
            bg="#EAECEF",
            fg="#4B5563",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=self.px(6),
            pady=self.px(3),
            cursor="hand2",
        )
        self.rail_cli_btn.pack(pady=(self.px(6), 0))
        self.rail_cli_btn.bind("<Button-1>", lambda _e: self._switch_page("employees"))
        Tooltip(self.rail_cli_btn, "已就绪的 AI 员工数（点击前往 AI 员工与配置）")

    def _rail_hover(self, key: str, holder: tk.Frame, lbl: tk.Label, entering: bool) -> None:
        if key == self.active_page:
            return
        bg = "#E7E9EE" if entering else RAIL_BG
        holder.configure(bg=bg)
        lbl.configure(bg=bg)

    def _update_rail_visuals(self) -> None:
        sz = self.px(22)
        for key, (holder, lbl, icon_name) in self._rail_buttons.items():
            active = key == self.active_page
            bg = "#E4F6EC" if active else RAIL_BG
            color = WECHAT_GREEN if active else "#666E7A"
            im = vector_icon(self.root, icon_name, sz, color=color, filled=active)
            holder.configure(bg=bg)
            lbl.configure(image=im, bg=bg)
            lbl._img_ref = im  # keep alive

    def _build_top_bar(self) -> None:
        self.top_bar = tk.Frame(self.main_area, bg=PALETTE["bg"], height=self.px(50), borderwidth=0, highlightthickness=0)
        self.top_bar.pack(fill="x")
        self.top_bar.pack_propagate(False)

        self.header_left = tk.Frame(self.top_bar, bg=PALETTE["bg"])
        self.header_left.pack(side="left", fill="both", expand=True)
        self.header_left.pack_propagate(False)

        # Header A: Chats
        self.hdr_chats = tk.Frame(self.header_left, bg=PALETTE["bg"])

        self.hdr_search_pane = tk.Frame(self.hdr_chats, bg=PALETTE["bg"], width=self.px(SIDEBAR_W))
        self.hdr_search_pane.pack(side="left", fill="y")
        self.hdr_search_pane.pack_propagate(False)

        self.search_var = tk.StringVar(value="")
        self.search_var.trace_add("write", lambda *_: self._refresh_project_tree())
        self.search_box = PlaceholderEntry(self.hdr_search_pane, textvariable=self.search_var, placeholder="搜索项目或对话 (Ctrl+F)")
        self.search_box.pack(side="left", fill="x", expand=True, padx=(self.px(12), self.px(6)), pady=self.px(9))

        new_proj_btn = ttk.Button(
            self.hdr_search_pane,
            image=vector_icon(self.root, "plus", self.px(15), color=PALETTE["fg"]),
            style="Quiet.TButton",
            command=self._open_new_project_dialog,
            takefocus=False,
            padding=(self.px(6), self.px(6)),
        )
        new_proj_btn.pack(side="right", padx=(0, self.px(8)), pady=self.px(9))
        Tooltip(new_proj_btn, "新建项目")

        ext_sess_btn = ttk.Button(
            self.hdr_search_pane,
            image=vector_icon(self.root, "history", self.px(15), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._open_external_sessions_dialog,
            takefocus=False,
            padding=(self.px(6), self.px(6)),
        )
        ext_sess_btn.pack(side="right", padx=(0, self.px(2)), pady=self.px(9))
        Tooltip(ext_sess_btn, "导入/继续本机 Codex · Antigravity · Claude 对话")

        tk.Frame(self.hdr_chats, bg=DIVIDER, width=1).pack(side="left", fill="y")

        self.hdr_chat_info = tk.Frame(self.hdr_chats, bg=PALETTE["bg"])
        self.hdr_chat_info.pack(side="left", fill="both", expand=True, padx=(self.px(14), self.px(6)))
        self.hdr_chat_info.pack_propagate(False)

        # Pack right-aligned action icons FIRST so long titles never push buttons off-screen
        self.hdr_actions = tk.Frame(self.hdr_chat_info, bg=PALETTE["bg"])
        self.hdr_actions.pack(side="right", padx=(self.px(6), 0))

        btn_new_conv = ttk.Button(
            self.hdr_actions,
            image=vector_icon(self.root, "plus", self.px(16), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._new_conversation_in_current_project,
            takefocus=False,
        )
        btn_new_conv.pack(side="left", padx=self.px(2))
        Tooltip(btn_new_conv, "在当前项目新建对话 (Ctrl+N)")

        btn_dir = ttk.Button(
            self.hdr_actions,
            image=vector_icon(self.root, "folder", self.px(16), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._open_current_project_dir,
            takefocus=False,
        )
        btn_dir.pack(side="left", padx=self.px(2))
        Tooltip(btn_dir, "打开当前项目文件夹")

        self.btn_drawer = ttk.Button(
            self.hdr_actions,
            image=vector_icon(self.root, "drawer", self.px(16), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._toggle_drawer,
            takefocus=False,
        )
        self.btn_drawer.pack(side="left", padx=self.px(2))
        Tooltip(self.btn_drawer, "展开 / 收起右侧面板")

        self.proj_crumb_var = tk.StringVar(value="")
        self.proj_crumb_lbl = tk.Label(
            self.hdr_chat_info,
            textvariable=self.proj_crumb_var,
            bg=PALETTE["bg"],
            fg=PALETTE["muted"],
            font=("Microsoft YaHei UI", 10),
        )
        self.proj_crumb_lbl.pack(side="left")

        self.crumb_sep = tk.Label(
            self.hdr_chat_info,
            text=" / ",
            bg=PALETTE["bg"],
            fg="#C4C9D4",
            font=("Microsoft YaHei UI", 10),
        )
        self.crumb_sep.pack(side="left")

        self.conv_title_var = tk.StringVar(value="")
        self.conv_title_lbl = tk.Label(
            self.hdr_chat_info,
            textvariable=self.conv_title_var,
            bg=PALETTE["bg"],
            fg=PALETTE["fg"],
            font=("Microsoft YaHei UI", 11, "bold"),
            cursor="hand2",
        )
        self.conv_title_lbl.pack(side="left")
        self.conv_title_lbl.bind("<Double-Button-1>", lambda _e: self._on_conversation_action(self.active_conv_id, "rename"))
        Tooltip(self.conv_title_lbl, lambda: f"{(self._active_pair()[1].title if self._active_pair()[1] else '')}\n双击重命名当前对话")

        self.proj_workdir_var = tk.StringVar(value="")
        self._hdr_folder_ic = vector_icon(self.root, "folder", self.px(13), color="#5A6270")
        self.proj_workdir_lbl = tk.Label(
            self.hdr_chat_info,
            textvariable=self.proj_workdir_var,
            image=self._hdr_folder_ic,
            compound="left",
            bg="#F3F4F6",
            fg="#5A6270",
            font=("Microsoft YaHei UI", 8),
            padx=self.px(8),
            pady=self.px(3),
            cursor="hand2",
        )
        self.proj_workdir_lbl.pack(side="left", padx=(self.px(10), 0))
        self.proj_workdir_lbl.bind("<Button-1>", lambda _e: self._open_current_project_dir())
        Tooltip(self.proj_workdir_lbl, "当前项目文件夹（点击打开主目录）")

        self.conv_status_var = tk.StringVar(value="")
        self.conv_status_lbl = tk.Label(
            self.hdr_chat_info,
            textvariable=self.conv_status_var,
            bg=PALETTE["bg"],
            fg=WECHAT_GREEN,
            font=("Microsoft YaHei UI", 9),
        )
        self.conv_status_lbl.pack(side="left", padx=(self.px(10), 0))

        # Header B: Unified AI Employees & Engine Config Page
        self.hdr_employees = tk.Frame(self.header_left, bg=PALETTE["bg"])
        self.emp_hdr_lbl = tk.Label(
            self.hdr_employees,
            text="AI 员工与引擎配置",
            bg=PALETTE["bg"],
            fg=PALETTE["fg"],
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        self.emp_hdr_lbl.pack(side="left", padx=(self.px(18), self.px(12)))

        ttk.Button(
            self.hdr_employees,
            text="+ 新增自定义员工",
            command=self._add_employee,
            takefocus=False,
        ).pack(side="right", padx=(self.px(6), self.px(8)), pady=self.px(8))
        ttk.Button(
            self.hdr_employees,
            text="重新检测本机配置",
            style="Primary.TButton",
            command=self._trigger_reprobe,
            takefocus=False,
        ).pack(side="right", padx=(0, self.px(2)), pady=self.px(8))

        # Header C: Mobile Remote & Trusted Devices
        self.hdr_remote = tk.Frame(self.header_left, bg=PALETTE["bg"])
        self.remote_hdr_lbl = tk.Label(
            self.hdr_remote,
            text="手机远程与信任设备",
            bg=PALETTE["bg"],
            fg=PALETTE["fg"],
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        self.remote_hdr_lbl.pack(side="left", padx=(self.px(18), self.px(12)))
        ttk.Button(
            self.hdr_remote,
            text="打开 APK 目录",
            command=self._open_apk_dir,
            takefocus=False,
        ).pack(side="right", padx=(self.px(6), self.px(8)), pady=self.px(8))
        ttk.Button(
            self.hdr_remote,
            text="刷新配对二维码",
            style="Primary.TButton",
            command=self._refresh_remote_qr,
            takefocus=False,
        ).pack(side="right", padx=(0, self.px(2)), pady=self.px(8))

        # Header D: Software Settings Only
        self.hdr_settings = tk.Frame(self.header_left, bg=PALETTE["bg"])
        self.set_hdr_lbl = tk.Label(
            self.hdr_settings,
            text="软件设置",
            bg=PALETTE["bg"],
            fg=PALETTE["fg"],
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        self.set_hdr_lbl.pack(side="left", padx=(self.px(18), self.px(14)))

        self._drag_widgets = [
            self.rail,
            self.top_bar,
            self.header_left,
            self.hdr_chats,
            self.hdr_chat_info,
            self.proj_crumb_lbl,
            self.crumb_sep,
            self.hdr_employees,
            self.emp_hdr_lbl,
            self.hdr_remote,
            self.remote_hdr_lbl,
            self.hdr_settings,
            self.set_hdr_lbl,
        ]

    # ------------------------------------------------------------------
    # Page 1: Project -> Conversation Workbench + WeChat Canvas
    # ------------------------------------------------------------------
    def _build_chats_page(self) -> tk.Frame:
        page = tk.Frame(self.page_host, bg=PALETTE["bg"], borderwidth=0, highlightthickness=0)

        list_col = tk.Frame(page, bg=TREE_BG, width=self.px(SIDEBAR_W), borderwidth=0, highlightthickness=0)
        list_col.pack(side="left", fill="y")
        list_col.pack_propagate(False)

        self.project_tree = ProjectTreeCanvas(
            list_col,
            on_select_conversation=self._select_conversation,
            on_toggle_project=self._toggle_project_collapse,
            on_new_conversation=self._create_conversation_in_project,
            on_project_action=self._on_project_action,
            on_conversation_action=self._on_conversation_action,
        )
        self.project_tree.pack(fill="both", expand=True)

        tk.Frame(page, bg=DIVIDER, width=1).pack(side="left", fill="y")

        right_wrap = tk.Frame(page, bg=PALETTE["bg"], borderwidth=0, highlightthickness=0)
        right_wrap.pack(side="left", fill="both", expand=True)

        self.drawer_div = tk.Frame(right_wrap, bg=DIVIDER, width=1)
        self.drawer = tk.Frame(right_wrap, bg=PALETTE["bg"], width=self.px(248), borderwidth=0, highlightthickness=0)
        self.drawer.pack_propagate(False)
        self._build_drawer_contents()

        self.chat_col = tk.Frame(right_wrap, bg=PALETTE["bg"], borderwidth=0, highlightthickness=0)
        self.chat_col.pack(side="left", fill="both", expand=True)

        if self.drawer_open:
            self.drawer_div.pack(side="left", fill="y")
            self.drawer.pack(side="left", fill="y")

        self.chat_area = ChatMessageArea(
            self.chat_col,
            on_mention_employee=self._insert_mention_text,
            on_employee_menu=self._open_employee_quick_switcher,
            on_copy_text=self._copy_to_clipboard,
            on_retry_message=self._retry_message,
            on_open_image=self._open_image_preview,
            on_notify=lambda msg, k: notify(self.root, msg, kind=k),
            on_open_team_config=lambda: self._switch_page("employees"),
        )
        self.chat_area.pack(fill="both", expand=True)

        self.queue_strip = tk.Frame(self.chat_col, bg="#F6FAF7", borderwidth=0, highlightthickness=0)
        self._build_composer_splitter()
        self._build_composer()
        return page

    def _build_composer_splitter(self) -> None:
        """Sleek interactive drag handle above the composer using a crisp ghost-free guide line + atomic commit."""
        self.composer_splitter = tk.Frame(
            self.chat_col,
            bg=PALETTE["bg"],
            height=self.px(7),
            cursor="sb_v_double_arrow",
            borderwidth=0,
            highlightthickness=0,
        )
        self.composer_splitter.pack(fill="x")
        self.composer_splitter.pack_propagate(False)

        self._splitter_line = tk.Frame(self.composer_splitter, bg=DIVIDER, height=1)
        self._splitter_line.pack(fill="x", side="top")

        self._splitter_grip = tk.Frame(
            self.composer_splitter,
            bg="#D6DCE5",
            width=self.px(36),
            height=self.px(3),
            cursor="sb_v_double_arrow",
        )
        self._splitter_grip.place(relx=0.5, rely=0.62, anchor="center")

        self._drag_guide = tk.Frame(
            self.chat_col,
            bg=WECHAT_GREEN,
            height=self.px(2),
            borderwidth=0,
            highlightthickness=0,
        )
        self._composer_drag: tuple[int, int, int, int] | None = None
        self._composer_target_h: int | None = None

        def _hover(on: bool) -> None:
            if self._composer_drag is not None and not on:
                return
            self._splitter_grip.configure(bg=WECHAT_GREEN if on else "#D6DCE5")
            self._splitter_line.configure(bg="#B7DEC8" if on else DIVIDER)

        def _hide_guide() -> None:
            try:
                self._drag_guide.place_forget()
            except tk.TclError:
                pass

        def _commit_height(new_h: int, *, save: bool = True) -> None:
            cur_h = self.composer.winfo_height() or self.composer.winfo_reqheight() or self.px(168)
            if abs(new_h - cur_h) >= 1:
                lock_child_redraw(self.chat_col, True)
                try:
                    self.composer.configure(height=new_h)
                    self.chat_col.update_idletasks()
                    self.chat_area.sync_viewport_now()
                    self.chat_col.update_idletasks()
                finally:
                    lock_child_redraw(self.chat_col, False)
            if save:
                logical_h = max(116, min(520, int(round(new_h / max(0.5, self.scale)))))
                if logical_h != self.store.settings.composer_height:
                    self.store.settings.composer_height = logical_h
                    self.store.save_settings()

        def _cancel_drag(_ev=None) -> str | None:
            if self._composer_drag is None:
                return None
            self._composer_drag = None
            self._composer_target_h = None
            _hide_guide()
            _hover(False)
            return "break"

        def _press(ev) -> str:
            cur_h = self.composer.winfo_height() or self.composer.winfo_reqheight() or self.px(168)
            col_h = self.chat_col.winfo_height() or self.px(620)
            split_h = self.composer_splitter.winfo_height() or self.px(7)
            self._composer_drag = (ev.y_root, cur_h, col_h, split_h)
            self._composer_target_h = cur_h
            _hover(True)
            guide_y = max(self.px(32), col_h - cur_h - split_h)
            self._drag_guide.place(x=0, y=guide_y, relwidth=1.0, height=self.px(2))
            self._drag_guide.lift()
            return "break"

        def _motion(ev) -> str | None:
            if self._composer_drag is None:
                return None
            start_y, start_h, col_h, split_h = self._composer_drag
            min_h = self.px(116)
            max_h = max(self.px(240), int(col_h * 0.62))
            new_h = max(min_h, min(max_h, start_h + (start_y - ev.y_root)))
            if new_h != self._composer_target_h:
                self._composer_target_h = new_h
                guide_y = max(self.px(32), col_h - new_h - split_h)
                self._drag_guide.place_configure(y=guide_y)
            return "break"

        def _release(_ev) -> str | None:
            if self._composer_drag is None:
                return None
            self._composer_drag = None
            _hide_guide()
            _hover(False)
            new_h = self._composer_target_h
            self._composer_target_h = None
            if new_h is not None:
                _commit_height(new_h, save=True)
            return "break"

        def _reset(_ev) -> str:
            self._composer_drag = None
            self._composer_target_h = None
            _hide_guide()
            _hover(False)
            _commit_height(self.px(168), save=True)
            return "break"

        for w in (self.composer_splitter, self._splitter_line, self._splitter_grip):
            w.bind("<Enter>", lambda _e: _hover(True))
            w.bind("<Leave>", lambda _e: _hover(False))
            w.bind("<ButtonPress-1>", _press)
            w.bind("<B1-Motion>", _motion)
            w.bind("<ButtonRelease-1>", _release)
            w.bind("<Double-Button-1>", _reset)
        self.root.bind("<Escape>", _cancel_drag, add="+")
        Tooltip(self.composer_splitter, "上下拖动调节输入框高度（Esc 取消 · 双击恢复默认）")

    def _clamp_composer_height(self) -> None:
        if not hasattr(self, "composer") or not hasattr(self, "chat_col"):
            return
        col_h = self.chat_col.winfo_height()
        if col_h < self.px(240):
            return
        min_h = self.px(116)
        max_h = max(self.px(220), int(col_h * 0.62))
        cur_h = self.composer.winfo_height() or self.composer.winfo_reqheight() or self.px(168)
        clamped = max(min_h, min(max_h, cur_h))
        if abs(clamped - cur_h) > 2:
            self.composer.configure(height=clamped)

    def _build_composer(self) -> None:
        saved_h = max(116, min(520, int(getattr(self.store.settings, "composer_height", 168) or 168)))
        self.composer = tk.Frame(self.chat_col, bg=PALETTE["bg"], height=self.px(saved_h), borderwidth=0, highlightthickness=0)
        self.composer.pack(fill="x")
        self.composer.pack_propagate(False)

        tb = tk.Frame(self.composer, bg=PALETTE["bg"], height=self.px(38))
        tb.pack(fill="x", padx=self.px(12), pady=(self.px(4), 0))
        tb.pack_propagate(False)

        btn_at = ttk.Button(
            tb,
            image=vector_icon(self.root, "at", self.px(16), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._open_mention_from_button,
            takefocus=False,
        )
        btn_at.pack(side="left", padx=(0, self.px(2)))
        Tooltip(btn_at, "@ 点名员工")

        btn_attach = ttk.Button(
            tb,
            image=vector_icon(self.root, "attach", self.px(16), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._attach_files,
            takefocus=False,
        )
        btn_attach.pack(side="left", padx=self.px(2))
        Tooltip(btn_attach, "附加本地文件/图片")

        self.btn_mode = ttk.Button(
            tb,
            image=vector_icon(self.root, "bolt", self.px(16), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._toggle_project_dispatch_mode,
            takefocus=False,
        )
        self.btn_mode.pack(side="left", padx=self.px(2))
        Tooltip(self.btn_mode, "同时 @ 多位员工时：顺序接力 / 并行并发")

        self.btn_relay = ttk.Button(
            tb,
            image=vector_icon(self.root, "relay", self.px(16), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._toggle_project_auto_relay,
            takefocus=False,
        )
        self.btn_relay.pack(side="left", padx=self.px(2))
        Tooltip(self.btn_relay, "开启/关闭员工互相 @ 自动接力")

        tk.Frame(tb, bg=DIVIDER, width=1).pack(side="left", fill="y", padx=self.px(8), pady=self.px(7))

        self.quick_mention_bar = tk.Frame(tb, bg=PALETTE["bg"])
        self.quick_mention_bar.pack(side="left")

        self.attach_strip = tk.Frame(tb, bg=PALETTE["bg"])
        self.attach_strip.pack(side="left", fill="x", expand=True, padx=(self.px(8), self.px(8)))

        self.btn_stop = ttk.Button(
            tb,
            text=" 停止",
            image=vector_icon(self.root, "stop", self.px(12), color="#D54B58"),
            compound="left",
            style="Danger.Outline.TButton",
            command=self._stop_current_conversation,
            takefocus=False,
            padding=(self.px(8), self.px(3)),
        )

        self.btn_busy_mode = ttk.Button(
            tb,
            text="⚡ 插话",
            style="Quiet.TButton",
            command=self._toggle_busy_send_mode,
            takefocus=False,
            padding=(self.px(8), self.px(3)),
        )
        Tooltip(
            self.btn_busy_mode,
            "切换 AI 运行中发消息的方式：同模型支持「⚡ 实时插话 / ⏳ 排队」，其他模型支持「🔀 并行发送 / ⏳ 排队」",
        )

        # Bottom footer packed BEFORE input_wrap so Send button is never clipped
        foot = tk.Frame(self.composer, bg=PALETTE["bg"], height=self.px(44))
        foot.pack(side="bottom", fill="x", padx=self.px(14), pady=(0, self.px(6)))
        foot.pack_propagate(False)

        self.target_hint_var = tk.StringVar(value="")
        tk.Label(
            foot,
            textvariable=self.target_hint_var,
            bg=PALETTE["bg"],
            fg="#8C939E",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", pady=self.px(8))

        self.btn_send = ttk.Button(
            foot,
            text="发送",
            style="Primary.TButton",
            command=self._send_message,
            takefocus=False,
            padding=(self.px(22), self.px(6)),
        )
        self.btn_send.pack(side="right", pady=self.px(5))

        input_wrap = tk.Frame(self.composer, bg=PALETTE["bg"])
        input_wrap.pack(fill="both", expand=True, padx=self.px(14), pady=(self.px(2), self.px(2)))

        self.input_text = tk.Text(
            input_wrap,
            height=3,
            bg=PALETTE["bg"],
            fg=PALETTE["fg"],
            font=("Microsoft YaHei UI", 10),
            wrap="char",
            borderwidth=0,
            highlightthickness=0,
            relief="flat",
            insertbackground=PALETTE["fg"],
            selectbackground="#D7F3E3",
            selectforeground=PALETTE["fg"],
            undo=True,
        )
        self.input_scroll = ttk.Scrollbar(input_wrap, orient="vertical", command=self.input_text.yview)
        self.input_scroll._tkwebui_auto_hide = False
        self.input_text.configure(yscrollcommand=self._on_input_yscroll)
        self.input_text.pack(side="left", fill="both", expand=True)

        self.input_hint = tk.Label(
            input_wrap,
            text="首次对话请键入 @ 或点击上方头像指定员工；后续不 @ 默认延续上次员工（Enter 发送）",
            bg=PALETTE["bg"],
            fg="#A0A6B1",
            font=("Microsoft YaHei UI", 10),
            cursor="xterm",
        )
        self.input_hint.place(x=self.px(2), y=self.px(1))
        self.input_hint.bind("<Button-1>", lambda _e: self.input_text.focus_set())

        self.input_text.bind("<Return>", self._on_input_return)
        self.input_text.bind("<Shift-Return>", lambda _e: None)
        self.input_text.bind("<Tab>", self._on_input_tab)
        self.input_text.bind("<Up>", self._on_input_nav_up)
        self.input_text.bind("<Down>", self._on_input_nav_down)
        self.input_text.bind("<Escape>", self._on_input_escape)
        self.input_text.bind("<Control-v>", self._on_input_paste)
        self.input_text.bind("<Control-V>", self._on_input_paste)
        self.input_text.bind("<KeyRelease>", self._on_input_key_release)
        self.input_text.bind("<FocusOut>", lambda _e: self.root.after(120, self._maybe_close_mention))

    def _refresh_quick_mention_bar(self, force: bool = False) -> None:
        proj, _ = self._active_pair()
        members = self._get_active_members(proj) if proj else [e for e in self.store.employees if e.enabled]
        sig = tuple(
            (e.id, e.name, e.initials, e.color, e.engine, e.avatar_path, e.codex_speed, *self._effective_model_and_effort(e))
            for e in members[:6]
        )
        if not force and sig == self._quick_sig:
            self._sync_quick_mention_highlights()
            return
        self._quick_sig = sig
        for child in self.quick_mention_bar.winfo_children():
            child.destroy()
        self._quick_photos = []
        self._quick_holders = {}
        sz = self.px(22)
        for emp in members[:6]:
            av_img = resolve_engine_avatar(emp.engine, emp.avatar_path)
            photo = make_avatar(self.root, emp.initials, emp.color, size=sz, radius=self.px(5), image_path=av_img)
            self._quick_photos.append(photo)
            holder = tk.Frame(
                self.quick_mention_bar,
                bg=PALETTE["bg"],
                highlightthickness=1,
                highlightbackground=PALETTE["bg"],
                padx=self.px(2),
                pady=self.px(2),
                cursor="hand2",
            )
            holder.pack(side="left", padx=self.px(1))
            lbl = tk.Label(holder, image=photo, bg=PALETTE["bg"], borderwidth=0, cursor="hand2")
            if emp.engine == "codex" and emp.codex_speed == "fast":
                lbl.configure(text=" Fast", compound="left", fg="#067A3D", font=("Microsoft YaHei UI", 8, "bold"))
            lbl.pack()
            self._quick_holders[emp.id] = (holder, lbl)
            for w in (holder, lbl):
                w.bind("<Button-1>", lambda _e, name=emp.name: self._insert_mention_text(name, toggle=True))
                w.bind("<Button-3>", lambda ev, e_id=emp.id: self._open_employee_quick_switcher(e_id, ev.x_root, ev.y_root))
                w.bind("<Enter>", lambda _e, e_id=emp.id: self._hover_quick_mention(e_id, True))
                w.bind("<Leave>", lambda _e, e_id=emp.id: self._hover_quick_mention(e_id, False))
            m_name, eff = self._effective_model_and_effort(emp)
            tip_sub = f"{m_name} · {format_effort_label(eff)}" if eff else m_name
            if emp.engine == "codex":
                tip_sub += f" · {CODEX_SPEEDS[emp.codex_speed]}"
                Tooltip(lbl, f"左键 @{emp.name} · 右键切换模型、思考强度和速度\n{tip_sub}")
            else:
                Tooltip(lbl, f"左键 @{emp.name} · 右键快捷切换模型与思考强度\n当前：{tip_sub}")
        self._sync_quick_mention_highlights()

    def _hover_quick_mention(self, emp_id: str, entering: bool) -> None:
        pair = self._quick_holders.get(emp_id)
        if not pair:
            return
        holder, lbl = pair
        if getattr(holder, "_selected", False):
            return
        bg = "#E6F5EC" if entering else PALETTE["bg"]
        holder.configure(bg=bg, highlightbackground=bg)
        lbl.configure(bg=bg)

    def _sync_quick_mention_highlights(self) -> None:
        if not hasattr(self, "input_text") or not self._quick_holders:
            return
        proj, _ = self._active_pair()
        text = self.input_text.get("1.0", "end").strip()
        active_members = self._get_active_members(proj)
        mentioned, _ = self.orchestrator.parse_mentions(text, active_members) if text else ([], False)
        sel_ids = {e.id for e in mentioned}
        for eid, (holder, lbl) in self._quick_holders.items():
            is_sel = eid in sel_ids
            holder._selected = is_sel  # type: ignore[attr-defined]
            bg = "#E4F6EC" if is_sel else PALETTE["bg"]
            bd = WECHAT_GREEN if is_sel else PALETTE["bg"]
            holder.configure(bg=bg, highlightbackground=bd)
            lbl.configure(bg=bg)

    def _build_drawer_contents(self) -> None:
        self.drawer_scroll = ScrollArea(self.drawer)
        self.drawer_scroll.pack(fill="both", expand=True)
        self.drawer_body = self.drawer_scroll.body

    def _refresh_drawer(self, force: bool = False) -> None:
        proj, conv = self._active_pair()
        if proj is None or conv is None:
            return
        emp_sig = tuple(
            (
                e.id,
                e.name,
                e.initials,
                e.color,
                e.engine,
                e.avatar_path,
                e.enabled,
                e.id in proj.muted_members,
                e.codex_speed,
                *self._effective_model_and_effort(e),
                bool(self.detections.get(e.engine) and self.detections[e.engine].available),
                bool(self.detections.get(e.engine) and self.detections[e.engine].app_detected),
            )
            for e in self.store.employees
        )
        sig = (
            proj.id,
            tuple(proj.all_workdirs),
            tuple(sorted((proj.external_bindings or {}).items())),
            proj.dispatch_mode,
            bool(proj.auto_relay),
            bool(self.store.settings.simulation_mode),
            emp_sig,
        )
        if not force and sig == self._drawer_sig:
            return
        self._drawer_sig = sig
        self._drawer_photos = []
        for child in self.drawer_body.winfo_children():
            child.destroy()

        px = self.px
        pad = ttk.Frame(self.drawer_body, padding=(px(12), px(12)))
        pad.pack(fill="both", expand=True)

        # Multi-folder project directory list
        dir_hdr = ttk.Frame(pad)
        dir_hdr.pack(fill="x", pady=(0, px(6)))
        ttk.Label(dir_hdr, text=f"项目文件夹 ({len(proj.all_workdirs)})", style="Strong.TLabel").pack(side="left")
        btn_add_dir = ttk.Button(
            dir_hdr,
            image=vector_icon(self.root, "plus", px(13), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=self._add_extra_folder_to_current_project,
            padding=(px(4), px(2)),
        )
        btn_add_dir.pack(side="right")
        Tooltip(btn_add_dir, "为此项目添加更多文件夹")

        for idx, folder in enumerate(proj.all_workdirs):
            dir_ok = bool(folder and os.path.isdir(folder))
            row_bg = "#F5F6F8" if dir_ok else "#FFFBEB"
            f_row = tk.Frame(pad, bg=row_bg, padx=px(7), pady=px(5))
            f_row.pack(fill="x", pady=(0, px(4)))
            tag = ("主" if idx == 0 else f"+{idx}") if dir_ok else "缺失"
            tk.Label(
                f_row,
                text=tag,
                bg=("#E4F6EC" if idx == 0 else "#E7EBF0") if dir_ok else "#FEF3C7",
                fg=("#068A45" if idx == 0 else "#4B5563") if dir_ok else "#B45309",
                font=("Microsoft YaHei UI", 7, "bold"),
                padx=px(4),
            ).pack(side="left", padx=(0, px(6)))
            fname = Path(folder).name or folder
            lbl = tk.Label(
                f_row,
                text=fname,
                bg=row_bg,
                fg="#374151" if dir_ok else "#B45309",
                font=("Microsoft YaHei UI", 8),
                anchor="w",
                cursor="hand2",
            )
            lbl.pack(side="left", fill="x", expand=True)
            if dir_ok:
                lbl.bind("<Button-1>", lambda _e, p=folder: open_path_default(p))
                Tooltip(lbl, f"{folder}\n点击打开文件夹")
            elif idx == 0:
                lbl.bind("<Button-1>", lambda _e, p_obj=proj: self._ensure_project_workdir(p_obj))
                Tooltip(lbl, f"{folder}\n目录不存在或不可用，点击重新选择工作目录")
            else:
                Tooltip(lbl, f"{folder}\n附加目录不存在或不可用")
            if idx > 0:
                rm = tk.Label(
                    f_row,
                    text="×",
                    bg=row_bg,
                    fg="#9AA2AE",
                    font=("Microsoft YaHei UI", 9, "bold"),
                    cursor="hand2",
                )
                rm.pack(side="right")
                rm.bind("<Button-1>", lambda _e, p=folder: self._remove_extra_folder_from_current_project(p))
                Tooltip(rm, "从项目移除此附加目录（不删除本地文件）")

        dir_btns = ttk.Frame(pad)
        dir_btns.pack(fill="x", pady=(px(4), px(10)))
        dir_btns.columnconfigure(0, weight=1)
        dir_btns.columnconfigure(1, weight=1)
        ttk.Button(dir_btns, text="打开主目录", command=self._open_current_project_dir, padding=(px(6), px(4))).grid(
            row=0, column=0, sticky="ew", padx=(0, px(4))
        )
        ttk.Button(dir_btns, text="更换主目录", command=self._change_current_project_dir, padding=(px(6), px(4))).grid(
            row=0, column=1, sticky="ew", padx=(px(4), 0)
        )

        # Native CLI / App project binding summary
        bind_hdr = ttk.Frame(pad)
        bind_hdr.pack(fill="x", pady=(0, px(4)))
        ttk.Label(bind_hdr, text="本机项目绑定", style="Strong.TLabel").pack(side="left")
        btn_rebind = ttk.Button(
            bind_hdr,
            image=vector_icon(self.root, "refresh", px(13), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=lambda pid=proj.id: self._refresh_single_project_binding(pid),
            padding=(px(4), px(2)),
        )
        btn_rebind.pack(side="right")
        Tooltip(btn_rebind, "重新匹配本机 Codex / Antigravity / Claude 项目")

        bindings = proj.external_bindings or {}
        bind_rows = [
            ("Antigravity", "antigravity", bindings.get("antigravity", "")),
            ("Codex", "codex", bindings.get("codex", "")),
            ("Claude", "claude", bindings.get("claude", "")),
        ]
        bind_box = tk.Frame(pad, bg="#F5F6F8", padx=px(7), pady=px(5))
        bind_box.pack(fill="x", pady=(0, px(8)))
        for b_lbl, _b_key, b_val in bind_rows:
            br = tk.Frame(bind_box, bg="#F5F6F8")
            br.pack(fill="x", pady=px(1))
            tk.Label(br, text=b_lbl, bg="#F5F6F8", fg="#4B5563", font=("Microsoft YaHei UI", 8), anchor="w").pack(side="left")
            if b_val:
                st_txt = f"已绑定 · {b_val[:10]}"
                st_fg = "#068A45"
            else:
                st_txt = "按工作目录联动"
                st_fg = "#8C939E"
            st_lbl = tk.Label(br, text=st_txt, bg="#F5F6F8", fg=st_fg, font=("Microsoft YaHei UI", 8), anchor="e")
            st_lbl.pack(side="right")
            if b_val:
                Tooltip(st_lbl, f"原生项目标识: {b_val}")

        ttk.Separator(pad).pack(fill="x", pady=(0, px(10)))

        # Always-present AI Team Roster (direct names + detected model/effort, no roles!)
        top_row = ttk.Frame(pad)
        top_row.pack(fill="x", pady=(0, px(6)))
        ttk.Label(top_row, text=f"AI 员工 ({len(self.store.employees)})", style="Strong.TLabel").pack(side="left")
        ttk.Label(top_row, text="点击头像 @", style="Muted.TLabel").pack(side="right")

        for emp in self.store.employees:
            det = self.detections.get(emp.engine)
            online = bool(det and det.available) or self.store.settings.simulation_mode
            muted = emp.id in proj.muted_members

            row = tk.Frame(pad, bg="#F8F9FB", padx=px(8), pady=px(7))
            row.pack(fill="x", pady=px(3))

            av_img = resolve_engine_avatar(emp.engine, emp.avatar_path)
            av = make_avatar(self.root, emp.initials, emp.color, size=px(32), radius=px(6), image_path=av_img)
            self._drawer_photos.append(av)
            av_lbl = tk.Label(row, image=av, bg="#F8F9FB", cursor="hand2")
            av_lbl.pack(side="left")
            av_lbl.bind("<Button-1>", lambda _e, name=emp.name: self._insert_mention_text(name))
            Tooltip(av_lbl, f"点击 @{emp.name}")

            mid = tk.Frame(row, bg="#F8F9FB")
            mid.pack(side="left", fill="x", expand=True, padx=(px(8), px(4)))

            name_line = tk.Frame(mid, bg="#F8F9FB")
            name_line.pack(fill="x")
            nl = tk.Label(
                name_line,
                text=f"{emp.name} · Fast" if emp.engine == "codex" and emp.codex_speed == "fast" else emp.name,
                bg="#F8F9FB",
                fg=PALETTE["disabled"] if muted else PALETTE["fg"],
                font=("Microsoft YaHei UI", 9, "bold"),
                cursor="hand2",
            )
            nl.pack(side="left")
            nl.bind("<Button-1>", lambda _e, name=emp.name: self._insert_mention_text(name))

            dot_col = WECHAT_GREEN if online else ("#2563EB" if (det and det.app_detected) else "#D97706")
            dot = tk.Label(name_line, text="●", bg="#F8F9FB", fg=dot_col, font=("Microsoft YaHei UI", 7))
            dot.pack(side="left", padx=(px(4), 0))
            if self.store.settings.simulation_mode:
                dot_tip = "模拟演示模式可用"
            elif det and det.available:
                dot_tip = f"{det.source_label or '引擎'} 就绪: {det.version or det.path}"
            elif det and det.app_detected:
                dot_tip = "已识别 Antigravity App，需安装 agy CLI 才可自动调用"
            elif emp.engine == "deepseek":
                dot_tip = "未检测到 DeepSeek Harness CLI (dsh)，请前往「AI 员工与配置」查看"
            else:
                dot_tip = "未检测到可执行引擎，请前往「AI 员工与配置」查看"
            Tooltip(dot, dot_tip)

            m_name, eff = self._effective_model_and_effort(emp)
            sub_txt = f"{m_name} · {eff}" if eff else m_name
            if len(sub_txt) > 22:
                sub_txt = sub_txt[:21] + "…"
            sub_lbl = tk.Label(
                mid,
                text=sub_txt,
                bg="#F8F9FB",
                fg=PALETTE["muted"],
                font=("Microsoft YaHei UI", 8),
                anchor="w",
                cursor="hand2" if emp.engine != "custom" else "",
            )
            sub_lbl.pack(anchor="w")
            if emp.engine != "custom":
                sub_lbl.bind("<Button-1>", lambda ev, e_id=emp.id: self._open_employee_quick_switcher(e_id, ev.x_root, ev.y_root))
                sub_lbl.bind("<Enter>", lambda _e, w=sub_lbl: w.configure(fg="#087DFF"))
                sub_lbl.bind("<Leave>", lambda _e, w=sub_lbl: w.configure(fg=PALETTE["muted"]))
                fields = "模型、思考强度和速度" if emp.engine == "codex" else "模型与思考强度"
                Tooltip(sub_lbl, f"点击快捷切换 {emp.name} 的{fields}")
                for rw in (row, av_lbl, nl, mid):
                    rw.bind("<Button-3>", lambda ev, e_id=emp.id: self._open_employee_quick_switcher(e_id, ev.x_root, ev.y_root))

            m_var = tk.BooleanVar(value=not muted)
            cb = ttk.Checkbutton(
                row,
                variable=m_var,
                style="DrawerRow.TCheckbutton",
                command=lambda e_id=emp.id, v=m_var: self._toggle_project_member_mute(e_id, not v.get()),
            )
            cb.pack(side="right")
            Tooltip(cb, "允许在本项目响应 / 暂时静音")

        ttk.Separator(pad).pack(fill="x", pady=px(10))

        # Project dispatch settings (未 @ 默认自动延续上次 @ 员工，首次不触发模型回复)
        ttk.Label(pad, text="同时 @ 多人顺序", style="Muted.TLabel").pack(anchor="w", pady=(0, px(3)))
        d_labels = {"sequential": "顺序接力", "parallel": "并行并发"}
        d_rev = {v: k for k, v in d_labels.items()}
        d_var = tk.StringVar(value=d_labels.get(proj.dispatch_mode, "顺序接力"))
        Dropdown(
            pad,
            ["顺序接力", "并行并发"],
            variable=d_var,
            command=lambda val: self._set_project_field("dispatch_mode", d_rev[val]),
        ).pack(fill="x", pady=(0, px(10)))

        relay_row = ttk.Frame(pad)
        relay_row.pack(fill="x", pady=(0, px(10)))
        ttk.Label(relay_row, text="员工自动互 @ 接力").pack(side="left")
        r_var = tk.BooleanVar(value=proj.auto_relay)
        SquareSwitch(
            relay_row,
            variable=r_var,
            command=lambda: self._set_project_field("auto_relay", bool(r_var.get())),
        ).pack(side="right")

        self.drawer_scroll.schedule()

    # ------------------------------------------------------------------
    # Page 2: Unified AI Employees & Local Engine Auto-Config Page
    # ------------------------------------------------------------------
    def _build_employees_page(self) -> tk.Frame:
        page = tk.Frame(self.page_host, bg=PALETTE["bg"])
        self.emp_scroll = ScrollArea(page)
        self.emp_scroll.pack(fill="both", expand=True)
        return page

    def _render_employees_page(self, force: bool = False) -> None:
        if self.active_page != "employees" and not force:
            self._page_dirty["employees"] = True
            return
        px = self.px
        avail_w = max(400, self.root.winfo_width() - px(64))
        cols = 2 if avail_w >= px(980) else 1
        emp_sig = (
            cols,
            bool(self.store.settings.simulation_mode),
            tuple(
                (
                    e.id, e.name, e.engine, e.initials, e.color, e.avatar_path,
                    e.model, e.reasoning_effort, e.permission_mode, e.extra_args,
                    getattr(self.store.settings.engines.get(e.engine), "cli_path", ""),
                    getattr(self.store.settings.engines.get(e.engine), "backend", ""),
                    getattr(self.detections.get(e.engine), "available", None),
                    getattr(self.detections.get(e.engine), "version", ""),
                    getattr(self.detections.get(e.engine), "source_label", ""),
                )
                for e in self.store.employees
            ),
        )
        if not force and not self._page_dirty.get("employees", True) and emp_sig == self._emp_sig:
            return
        self._emp_sig = emp_sig
        self._page_dirty["employees"] = False
        self._emp_photos = []
        body = self.emp_scroll.body
        for child in body.winfo_children():
            child.destroy()
        self._emp_effort_hosts = {}

        wrap = ttk.Frame(body, padding=(px(18), px(16)))
        wrap.pack(fill="both", expand=True)

        self._emp_grid_cols = cols

        grid = ttk.Frame(wrap)
        grid.pack(fill="both", expand=True)
        for c in range(cols):
            grid.columnconfigure(c, weight=1, uniform="emp")

        for idx, emp in enumerate(self.store.employees):
            r, c = divmod(idx, cols)
            card = Card(grid, padding=px(14))
            card.grid(row=r, column=c, sticky="nsew", padx=px(7), pady=px(7))
            self._build_employee_config_card(card, emp)

        self.emp_scroll.schedule()

    def _build_employee_config_card(self, card: tk.Misc, emp: Employee) -> None:
        px = self.px
        eng = emp.engine
        cfg = self.store.settings.engines.get(eng) or self.store.settings.engines["custom"]
        det = self.detections.get(eng)
        profile = self.profiles.get(eng) or (det.profile if det and det.profile else LocalEngineProfile(engine=eng))

        # 1. Header: Brand Avatar + Action Buttons (packed right first so long text never clips them) + Name/Status
        head = ttk.Frame(card)
        head.pack(fill="x", pady=(0, px(8)))

        av_img = resolve_engine_avatar(eng, emp.avatar_path)
        av = make_avatar(self.root, emp.initials, emp.color, size=px(40), radius=px(8), image_path=av_img)
        self._emp_photos.append(av)
        tk.Label(head, image=av, bg=PALETTE["bg"]).pack(side="left", padx=(0, px(10)))

        btns = ttk.Frame(head)
        btns.pack(side="right", padx=(px(6), 0))
        ttk.Button(
            btns,
            text="@ 呼叫",
            style="Primary.TButton",
            command=lambda e_obj=emp: self._mention_employee_from_directory(e_obj),
            padding=(px(9), px(4)),
        ).pack(side="right")
        btn_more = ttk.Button(
            btns,
            image=vector_icon(self.root, "settings", px(14), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=lambda e_obj=emp: self._edit_employee(e_obj),
            padding=(px(6), px(4)),
        )
        btn_more.pack(side="right", padx=(0, px(4)))
        Tooltip(btn_more, "编辑名称、头像或额外参数")
        if not emp.is_builtin:
            ttk.Button(
                btns,
                text="删除",
                style="Danger.Link.TButton",
                command=lambda e_obj=emp: self._delete_employee(e_obj),
                padding=(px(5), px(4)),
            ).pack(side="right", padx=(0, px(2)))

        title_col = ttk.Frame(head)
        title_col.pack(side="left", fill="x", expand=True)

        top_line = ttk.Frame(title_col)
        top_line.pack(anchor="w")
        ttk.Label(top_line, text=emp.name, style="Strong.TLabel").pack(side="left")

        if self.store.settings.simulation_mode:
            Badge(top_line, text="模拟模式", kind="info").pack(side="left", padx=(px(6), 0))
        elif det and det.available:
            if eng == "deepseek":
                ok_lbl = "dsh CLI 就绪"
            elif det.source_label == "Codex App":
                ok_lbl = "Codex App 就绪"
            elif eng == "claude" and det.backend == "interactive":
                ok_lbl = "交互模式就绪"
            else:
                ok_lbl = "CLI 就绪"
            Badge(top_line, text=ok_lbl, kind="success").pack(side="left", padx=(px(6), 0))
        elif det and det.app_detected:
            Badge(top_line, text="已识别 App · 缺 agy", kind="warning").pack(side="left", padx=(px(6), 0))
        else:
            Badge(top_line, text="未检测到", kind="warning").pack(side="left", padx=(px(6), 0))

        # Local auto-detected summary line
        parts = []
        if profile.default_model:
            eff_s = f" / {profile.default_effort}" if profile.default_effort else ""
            parts.append(f"本机默认: {profile.default_model}{eff_s}")
        if det and det.version:
            parts.append(det.version)
        elif det and det.note:
            parts.append(det.note)
        sub_info = " · ".join(parts) or "自动检测本机 CLI 配置"
        if len(sub_info) > 36:
            sub_info = sub_info[:35] + "…"
        sub_lbl = ttk.Label(title_col, text=sub_info, style="Muted.TLabel")
        sub_lbl.pack(anchor="w", pady=(px(2), 0))
        if det and (det.path or det.note):
            Tooltip(sub_lbl, f"{det.note}\n{det.path}".strip())

        ttk.Separator(card).pack(fill="x", pady=(0, px(10)))

        if eng in self._quota_labels:
            quota_row = ttk.Frame(card)
            quota_row.pack(fill="x", pady=(0, px(10)))
            ttk.Button(quota_row, text="查询额度",
                       command=lambda: self._open_quota_dialog(emp)).pack(side="right")

        # 2. Model & Reasoning Effort Dropdowns (auto-populated from local CLI config!)
        if eng != "custom":
            me_grid = ttk.Frame(card)
            me_grid.pack(fill="x", pady=(0, px(10)))
            me_grid.columnconfigure(0, weight=1)
            me_grid.columnconfigure(1, weight=1)

            auto_m_lbl = f"本机默认 ({profile.default_model})" if profile.default_model else "跟随本机默认"
            m_map: dict[str, str] = {auto_m_lbl: ""}
            m_choices = [auto_m_lbl]
            for m in profile.models:
                m_choices.append(m)
                m_map[m] = m
            if emp.model and emp.model not in m_map:
                m_choices.append(emp.model)
                m_map[emp.model] = emp.model
            m_var = tk.StringVar(value=emp.model if emp.model else auto_m_lbl)

            ttk.Label(me_grid, text="模型", style="Muted.TLabel").grid(row=0, column=0, sticky="w", pady=(0, px(3)))
            Dropdown(
                me_grid,
                m_choices,
                variable=m_var,
                command=lambda val, e_id=emp.id, mp=m_map: self._on_emp_model_change(e_id, mp.get(val, "")),
            ).grid(row=1, column=0, sticky="ew", padx=(0, px(8)))

            ttk.Label(me_grid, text="思考强度", style="Muted.TLabel").grid(row=0, column=1, sticky="w", pady=(0, px(3)))
            eff_host = ttk.Frame(me_grid)
            eff_host.grid(row=1, column=1, sticky="ew")
            self._emp_effort_hosts[emp.id] = eff_host
            self._render_emp_effort_dropdown(emp, eff_host)

        # 3. Engine-specific inline config (Custom template vs Local CLI: AGY / Codex / Claude / DeepSeek Harness)
        if eng == "custom":
            c_row = ttk.Frame(card)
            c_row.pack(fill="x")
            ttk.Label(c_row, text="命令模板", style="Muted.TLabel").pack(side="left", padx=(0, px(8)))
            tpl_var = tk.StringVar(value=emp.extra_args or cfg.custom_template)
            PlaceholderEntry(c_row, textvariable=tpl_var, placeholder='例如: gemini -p "{prompt}"').pack(
                side="left", fill="x", expand=True, padx=(0, px(6))
            )
            ttk.Button(
                c_row,
                text="保存",
                command=lambda v=tpl_var, e_obj=emp: self._save_custom_emp_template(e_obj.id, v.get()),
                padding=(px(10), px(4)),
            ).pack(side="right")
            return

        # CLI engines (Antigravity / Codex / Claude / DeepSeek Harness): Permission + Backend/Mode + Executable Path
        opt_grid = ttk.Frame(card)
        opt_grid.pack(fill="x", pady=(0, px(8)))
        opt_grid.columnconfigure(0, weight=1)
        has_second_col = eng in ("antigravity", "claude")
        if has_second_col:
            opt_grid.columnconfigure(1, weight=1)

        cur_perm = emp.permission_mode or cfg.permission_mode or "default"
        p_var = tk.StringVar(value=PERM_LABELS.get(cur_perm, "默认确认"))
        ttk.Label(opt_grid, text="执行权限", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, px(8) if has_second_col else 0), pady=(0, px(3))
        )
        Dropdown(
            opt_grid,
            list(PERM_LABELS.values()),
            variable=p_var,
            command=lambda val, e_id=emp.id, k=eng: self._on_emp_perm_change(e_id, k, PERM_REV.get(val, "default")),
        ).grid(row=1, column=0, sticky="ew", padx=(0, px(8) if has_second_col else 0))

        if eng == "antigravity":
            b_var = tk.StringVar(value="Python SDK" if cfg.backend == "sdk" else "agy CLI")
            ttk.Label(opt_grid, text="调用后端", style="Muted.TLabel").grid(row=0, column=1, sticky="w", pady=(0, px(3)))
            Dropdown(
                opt_grid,
                ["agy CLI", "Python SDK"],
                variable=b_var,
                command=lambda val: self._on_agy_backend_change("sdk" if val == "Python SDK" else "cli"),
            ).grid(row=1, column=1, sticky="ew")
        elif eng == "claude":
            cm_var = tk.StringVar(value="流式 JSON 模式" if cfg.backend == "cli" else "交互模式 (推荐)")
            ttk.Label(opt_grid, text="运行模式", style="Muted.TLabel").grid(row=0, column=1, sticky="w", pady=(0, px(3)))
            Dropdown(
                opt_grid,
                ["交互模式 (推荐)", "流式 JSON 模式"],
                variable=cm_var,
                command=lambda val: self._on_claude_backend_change("cli" if val == "流式 JSON 模式" else "interactive"),
            ).grid(row=1, column=1, sticky="ew")

        exe_row = ttk.Frame(card)
        exe_row.pack(fill="x")
        exe_var = tk.StringVar(value=cfg.executable)
        auto_hint = det.path if (det and det.path) else (det.app_path if (det and det.app_path) else "自动识别")
        PlaceholderEntry(
            exe_row,
            textvariable=exe_var,
            placeholder=f"CLI 路径（自动: {Path(auto_hint).name if auto_hint else '未找到'}）",
        ).pack(side="left", fill="x", expand=True, padx=(0, px(5)))

        browse_btn = ttk.Button(
            exe_row,
            image=vector_icon(self.root, "folder", px(14), color=PALETTE["muted"]),
            command=lambda k=eng, v=exe_var: self._browse_engine_exe(k, v),
            padding=(px(6), px(4)),
        )
        browse_btn.pack(side="left", padx=(0, px(5)))
        Tooltip(browse_btn, "手动指定可执行文件路径")

        if eng == "antigravity" and det and det.app_detected and not det.available:
            copy_btn = ttk.Button(
                exe_row,
                text="复制安装命令",
                command=lambda: self._copy_to_clipboard(ENGINE_META["antigravity"]["install_cmd"]),
                padding=(px(8), px(4)),
            )
            copy_btn.pack(side="left", padx=(0, px(5)))
            Tooltip(copy_btn, "复制官方 agy CLI 安装命令到剪贴板")

        ttk.Button(
            exe_row,
            text="保存检测",
            command=lambda k=eng, ev=exe_var: self._save_engine_path(k, ev.get()),
            padding=(px(9), px(4)),
        ).pack(side="right")

    def _open_quota_dialog(self, emp: Employee) -> None:
        self._close_emp_quick_switcher()
        dialog = Modal(self.root, f"{emp.name} · 剩余额度", width=460, height=430)
        ttk.Label(dialog.body, textvariable=self._quota_labels[emp.engine], style="Muted.TLabel", justify="left",
                  wraplength=self.px(390)).pack(anchor="w")
        host = ttk.Frame(dialog.body)
        host.pack(fill="x")
        self._quota_view = emp.engine, host
        dialog.primary.configure(text="关闭")
        ttk.Button(dialog.actions, textvariable=self._quota_actions[emp.engine],
                   command=lambda: self._toggle_quota_query(emp.engine)).pack(side="left")
        self._start_quota_query(emp.engine)

    def _render_quota_windows(self, engine: str, windows: list[QuotaWindow]) -> None:
        if not self._quota_view or self._quota_view[0] != engine:
            return
        host = self._quota_view[1]
        if not host.winfo_exists():
            return
        for child in host.winfo_children():
            child.destroy()
        last_group = None
        for row in windows:
            if row.group != last_group:
                ttk.Label(host, text=row.group, style="Strong.TLabel").pack(anchor="w", pady=(self.px(12), 0))
                last_group = row.group
            caption = ttk.Frame(host)
            caption.pack(fill="x", pady=(self.px(5), self.px(2)))
            ttk.Label(caption, text=row.window).pack(side="left")
            if row.reset:
                ttk.Label(caption, text=row.reset, style="Muted.TLabel").pack(side="left", padx=self.px(8))
            ttk.Label(caption, text=row.remaining, style="Strong.TLabel").pack(side="right")
            if row.percent is not None:
                track = tk.Frame(host, bg="#E5E9EE", height=self.px(7))
                track.pack(fill="x")
                color = "#C74036" if row.percent <= 10 else "#BC761D" if row.percent <= 25 else WECHAT_GREEN
                tk.Frame(track, bg=color).place(x=0, y=0, relwidth=row.percent / 100, relheight=1)

    def _toggle_quota_query(self, engine: str) -> None:
        if engine in self._quota_jobs:
            token, _ = self._quota_jobs[engine]
            threading.Thread(target=token.cancel, daemon=True).start()
            return
        self._start_quota_query(engine)

    def _start_quota_query(self, engine: str) -> Future[QuotaReport]:
        if engine in self._quota_jobs:
            return self._quota_jobs[engine][1]
        token = CancelToken()
        result: Future[QuotaReport] = Future()
        self._quota_jobs[engine] = token, result
        self._quota_labels[engine].set("正在查询账号额度…")
        self._render_quota_windows(engine, [])
        self._quota_actions[engine].set("取消查询")

        def fetch():
            windows = []
            try:
                report = query_quota(engine, self.store.settings, token)
                text, windows = report.source, report.windows
                result.set_result(report)
            except Exception as exc:
                text = str(exc)
                result.set_exception(exc)

            def show():
                self._quota_jobs.pop(engine, None)
                self._quota_labels[engine].set(text)
                self._render_quota_windows(engine, windows)
                self._quota_actions[engine].set("刷新额度")

            self._ui_calls.put(show)

        threading.Thread(target=fetch, daemon=True).start()
        return result

    # ------------------------------------------------------------------
    # Page 3: Pure Software Settings Page (Zero Engine/Employee Duplication!)
    # ------------------------------------------------------------------
    def _build_settings_page(self) -> tk.Frame:
        page = tk.Frame(self.page_host, bg=PALETTE["bg"])
        self.set_scroll = ScrollArea(page)
        self.set_scroll.pack(fill="both", expand=True)
        return page

    def _render_settings_page(self, force: bool = False) -> None:
        if self.active_page != "settings" and not force:
            self._page_dirty["settings"] = True
            return
        st = self.store.settings
        sig = (
            st.user_name,
            st.user_avatar_path,
            st.default_workdir,
            st.use_session_resume,
            st.timeout_seconds,
            st.proxy_url,
            st.simulation_mode,
        )
        if not force and not self._page_dirty.get("settings", True) and sig == self._settings_sig:
            return
        self._settings_sig = sig
        self._page_dirty["settings"] = False
        self._set_photos = []
        body = self.set_scroll.body
        for child in body.winfo_children():
            child.destroy()

        px = self.px
        wrap = ttk.Frame(body, padding=(px(20), px(18)))
        wrap.pack(fill="both", expand=True)

        # Section 1: Personal Profile
        sec_me = SectionCard(wrap, text="个人资料")
        sec_me.pack(fill="x", pady=(0, px(16)))

        row_name = SettingRow(sec_me, "我的昵称", "显示在聊天记录与上下文中")
        row_name.pack(fill="x")
        name_box = ttk.Frame(row_name.action)
        name_box.pack()
        u_name_var = tk.StringVar(value=self.store.settings.user_name)
        PlaceholderEntry(name_box, textvariable=u_name_var, placeholder="我", width=16).pack(side="left", padx=(0, px(6)))
        ttk.Button(
            name_box,
            text="保存",
            command=lambda v=u_name_var: self._save_user_name(v.get()),
            padding=(px(10), px(4)),
        ).pack(side="left")

        ttk.Separator(sec_me).pack(fill="x", padx=px(14))

        row_avatar = SettingRow(
            sec_me,
            "我的聊天头像",
            resolve_user_avatar(self.store.settings.user_avatar_path) or "使用默认头像",
        )
        row_avatar.pack(fill="x")
        av_box = ttk.Frame(row_avatar.action)
        av_box.pack()
        cur_u_img = resolve_user_avatar(self.store.settings.user_avatar_path)
        u_thumb = make_avatar(self.root, "我", WECHAT_GREEN, size=px(30), radius=px(6), image_path=cur_u_img)
        self._set_photos.append(u_thumb)
        tk.Label(av_box, image=u_thumb, bg=PALETTE["bg"]).pack(side="left", padx=(0, px(8)))
        ttk.Button(av_box, text="更换头像", command=self._change_user_avatar, padding=(px(10), px(5))).pack(side="left")

        # Section 2: Storage & Isolated Workspaces
        sec_data = SectionCard(wrap, text="数据与工作区存储")
        sec_data.pack(fill="x", pady=(0, px(16)))

        row_db = SettingRow(
            sec_data,
            "SQLite 对话数据库",
            str(get_db_file()),
        )
        row_db.pack(fill="x")
        ttk.Button(row_db.action, text="打开数据目录", command=self._open_data_dir, padding=(px(10), px(5))).pack()

        ttk.Separator(sec_data).pack(fill="x", padx=px(14))

        row_ws = SettingRow(
            sec_data,
            "默认隔离工作区",
            str(get_workspaces_root()),
        )
        row_ws.pack(fill="x")
        ttk.Button(
            row_ws.action,
            text="打开工作区",
            command=lambda: open_path_default(str(get_workspaces_root())),
            padding=(px(10), px(5)),
        ).pack()

        # Section 3: Runtime & Conversation Behavior
        sec_run = SectionCard(wrap, text="对话与运行偏好")
        sec_run.pack(fill="x", pady=(0, px(16)))

        row_resume = SettingRow(
            sec_run,
            "按对话隔离 CLI 续聊会话（Session Resume）",
            "每条对话独立记录各 CLI 的 session_id；续聊时仅增量发送上次回复后的新消息，避免重复喂历史",
        )
        row_resume.pack(fill="x")
        res_var = tk.BooleanVar(value=self.store.settings.use_session_resume)
        SquareSwitch(
            row_resume.action,
            variable=res_var,
            command=lambda: self._update_global_setting("use_session_resume", bool(res_var.get())),
        ).pack()

        ttk.Separator(sec_run).pack(fill="x", padx=px(14))

        row_notify = SettingRow(
            sec_run,
            "回复完成时弹出 Windows 右下角提示",
            "窗口隐藏在托盘、最小化、未聚焦或后台对话回复完成时，在系统右下角弹出原生通知（点击直达对话）",
        )
        row_notify.pack(fill="x")
        notify_var = tk.BooleanVar(value=self.store.settings.desktop_notify)
        SquareSwitch(
            row_notify.action,
            variable=notify_var,
            command=lambda: self._update_global_setting("desktop_notify", bool(notify_var.get())),
        ).pack()

        ttk.Separator(sec_run).pack(fill="x", padx=px(14))

        row_limits = SettingRow(
            sec_run,
            "无输出超时",
            "超时默认 0，由 CLI 管理运行与重试。设为正数可启用工作台的无输出超时。",
        )
        row_limits.pack(fill="x")
        lim_box = ttk.Frame(row_limits.action)
        lim_box.pack()
        ttk.Label(lim_box, text="超时(秒)").pack(side="left", padx=(0, px(4)))
        t_var = tk.StringVar(value=str(self.store.settings.timeout_seconds))
        ttk.Spinbox(lim_box, from_=0, to=1800, increment=30, textvariable=t_var, width=5).pack(side="left", padx=(0, px(10)))
        ttk.Button(
            lim_box,
            text="应用",
            command=lambda: self._apply_timeout(t_var.get()),
            padding=(px(10), px(4)),
        ).pack(side="left")

        ttk.Separator(sec_run).pack(fill="x", padx=px(14))

        row_proxy = SettingRow(
            sec_run,
            "CLI 网络代理",
            "可选，留空使用系统默认网络环境（如 http://127.0.0.1:7890，注入 CLI 子进程）",
        )
        row_proxy.pack(fill="x")
        px_box = ttk.Frame(row_proxy.action)
        px_box.pack()
        px_var = tk.StringVar(value=self.store.settings.proxy_url)
        PlaceholderEntry(
            px_box,
            textvariable=px_var,
            placeholder="http://127.0.0.1:7890",
            width=24,
        ).pack(side="left", padx=(0, px(6)))
        ttk.Button(
            px_box,
            text="保存",
            command=lambda v=px_var: self._save_proxy_url(v.get()),
            padding=(px(10), px(4)),
        ).pack(side="left")

        ttk.Separator(sec_run).pack(fill="x", padx=px(14))

        row_sim = SettingRow(
            sec_run,
            "模拟演示模式",
            "开启后不调用本机真实 CLI / API，仅用于界面流程测试",
        )
        row_sim.pack(fill="x")
        sim_var = tk.BooleanVar(value=self.store.settings.simulation_mode)
        SquareSwitch(row_sim.action, variable=sim_var, command=lambda: self._set_sim_mode(bool(sim_var.get()))).pack()

        self.set_scroll.schedule()

    # ------------------------------------------------------------------
    # Page 4: Mobile Remote Companion & Trusted Hardware Devices
    # ------------------------------------------------------------------
    def _build_remote_page(self) -> tk.Frame:
        page = tk.Frame(self.page_host, bg=PALETTE["bg"])
        self.remote_scroll = ScrollArea(page)
        self.remote_scroll.pack(fill="both", expand=True)
        return page

    def _render_remote_page(self, force: bool = False) -> None:
        if self.active_page != "remote" and not force:
            self._page_dirty["remote"] = True
            return
        pending = self.remote_bridge.get_pending_requests()
        online_ids = tuple(sorted(self.remote_bridge.online_device_ids()))
        st_cfg = self.store.settings
        saved_mode = self._saved_remote_mode()
        ui_mode = self._effective_remote_mode()
        show_form = ui_mode != "public" and (self._remote_cfg_expanded or saved_mode != ui_mode)
        sig = (
            bool(self.remote_bridge.running),
            self.remote_bridge.actual_port,
            self.remote_bridge.lan_base_url(),
            bool(self.remote_bridge.tunnel.active),
            self.remote_bridge.tunnel.tunnel_kind,
            self.remote_bridge.wan_base_url(),
            self.remote_bridge.tunnel.last_error,
            bool(self._remote_tunnel_busy),
            st_cfg.remote_custom_url,
            st_cfg.remote_ssh_target,
            st_cfg.remote_ssh_key,
            int(st_cfg.remote_ssh_remote_port or 18765),
            ui_mode,
            bool(show_form),
            self.remote_bridge.get_pair_code() if self.remote_bridge.running else "",
            online_ids,
            tuple(r.req_id for r in pending),
            tuple((d.device_id, d.device_name, d.status, d.last_seen, d.last_ip) for d in self.store.trusted_devices),
        )
        if not force and not self._page_dirty.get("remote", True) and sig == self._remote_sig:
            return
        self._remote_sig = sig
        self._page_dirty["remote"] = False
        body = self.remote_scroll.body
        for child in body.winfo_children():
            child.destroy()

        px = self.px
        wrap = ttk.Frame(body, padding=(px(20), px(16)))
        wrap.pack(fill="both", expand=True)

        # 1. Pending Pairing Approval Banner (when a phone scanned the QR code)
        for req in pending:
            dev = req.device
            pcard = Card(wrap, padding=px(14), border_color="#F59E0B")
            pcard.pack(fill="x", pady=(0, px(14)))

            ptop = ttk.Frame(pcard)
            ptop.pack(fill="x", pady=(0, px(6)))
            Badge(ptop, text="待确认配对", kind="warning").pack(side="left", padx=(0, px(8)))
            ttk.Label(ptop, text=f"{dev.device_name} 请求接入并成为信任设备", style="Strong.TLabel").pack(side="left")

            pbtns = ttk.Frame(ptop)
            pbtns.pack(side="right")
            ttk.Button(
                pbtns,
                text="允许信任",
                style="Primary.TButton",
                command=lambda rid=req.req_id: self._decide_pair_request(rid, True),
                padding=(px(10), px(4)),
            ).pack(side="right")
            ttk.Button(
                pbtns,
                text="拒绝",
                style="Danger.Link.TButton",
                command=lambda rid=req.req_id: self._decide_pair_request(rid, False),
                padding=(px(8), px(4)),
            ).pack(side="right", padx=(0, px(6)))

            info_txt = (
                f"硬件型号：{dev.hardware_summary}  ·  来源 IP：{req.ip}\n"
                f"Android ID：{dev.android_id}  ·  Keystore 公钥指纹：{dev.key_fingerprint}"
            )
            ttk.Label(pcard, text=info_txt, style="Muted.TLabel", justify="left").pack(anchor="w")

        # 2. Remote Service Control + QR Pairing Card
        sec_conn = SectionCard(wrap, text="手机 App 远程接入与扫码配对")
        sec_conn.pack(fill="x", pady=(0, px(16)))

        running = self.remote_bridge.running
        tunnel_on = self.remote_bridge.tunnel.active
        lan_url = self.remote_bridge.lan_base_url()
        wan_url = self.remote_bridge.wan_base_url()
        cf_bin = find_cloudflared()

        row_srv = SettingRow(
            sec_conn,
            "开启手机 App 远程服务",
            f"已监听端口 {self.remote_bridge.actual_port}（仅允许已信任手机凭 Android Keystore 密钥签名访问）"
            if running
            else "开启后可通过 Android 客户端扫码配对并远程调用本机 AI 员工",
        )
        row_srv.pack(fill="x")
        srv_var = tk.BooleanVar(value=running)
        SquareSwitch(
            row_srv.action,
            variable=srv_var,
            command=lambda: self._toggle_remote_server(bool(srv_var.get())),
        ).pack()

        ttk.Separator(sec_conn).pack(fill="x", padx=px(14))

        # Remote access mode selector (zero-config public tunnel vs external fixed URL vs self-hosted VPS SSH)
        if ui_mode == "public":
            mode_sub = "无需 VPS 或域名，开启即用（重启后临时地址变更）"
        elif ui_mode == "external":
            mode_sub = (
                f"已固定入口：{st_cfg.remote_custom_url}（重启免重扫）"
                if saved_mode == "external"
                else "填写已有固定地址（Tailscale / FRP / 反代），重启免重扫"
            )
        else:
            mode_sub = (
                f"{st_cfg.remote_custom_url} · {st_cfg.remote_ssh_target}"
                if saved_mode == "ssh"
                else "经自有 VPS 的 SSH 反向隧道提供固定 HTTPS，重启免重扫"
            )

        row_mode = SettingRow(sec_conn, "外网接入方式", mode_sub)
        row_mode.pack(fill="x")
        mode_box = ttk.Frame(row_mode.action)
        mode_box.pack()
        mode_var = tk.StringVar(value=REMOTE_MODE_LABELS[ui_mode])
        Dropdown(
            mode_box,
            list(REMOTE_MODE_LABELS.values()),
            variable=mode_var,
            command=self._on_remote_mode_change,
            width=26,
        ).pack(side="left")
        if ui_mode in ("external", "ssh") and saved_mode == ui_mode:
            ttk.Button(
                mode_box,
                text="收起配置" if show_form else "编辑配置",
                command=self._toggle_remote_cfg_editor,
                padding=(px(10), px(4)),
            ).pack(side="left", padx=(px(6), 0))

        if show_form:
            draft = self._remote_draft if self._remote_draft is not None else {
                "url": st_cfg.remote_custom_url,
                "ssh": st_cfg.remote_ssh_target,
                "port": str(st_cfg.remote_ssh_remote_port or 18765),
                "key": st_cfg.remote_ssh_key,
            }
            self._remote_draft = dict(draft)
            form_wrap = ttk.Frame(sec_conn, padding=(px(16), px(6), px(16), px(12)))
            form_wrap.pack(fill="x")

            url_var = tk.StringVar(value=draft.get("url", ""))
            url_var.trace_add("write", lambda *_a, v=url_var: self._set_remote_draft("url", v.get()))

            if ui_mode == "external":
                ext_row = ttk.Frame(form_wrap)
                ext_row.pack(fill="x")
                ttk.Label(ext_row, text="固定访问地址", style="Muted.TLabel").pack(side="left", padx=(0, px(8)))
                PlaceholderEntry(
                    ext_row,
                    textvariable=url_var,
                    placeholder="https://ai.example.com 或 http://100.x.x.x:18765",
                    width=34,
                ).pack(side="left", fill="x", expand=True, padx=(0, px(8)))
                ttk.Button(
                    ext_row,
                    text="保存并应用",
                    style="Primary.TButton",
                    command=lambda v=url_var: self._save_remote_external(v.get()),
                    padding=(px(10), px(4)),
                ).pack(side="left", padx=(0, px(6)))
                ttk.Button(
                    ext_row,
                    text="取消",
                    command=self._cancel_remote_cfg_editor,
                    padding=(px(10), px(4)),
                ).pack(side="left")
            else:
                ssh_var = tk.StringVar(value=draft.get("ssh", ""))
                port_var = tk.StringVar(value=draft.get("port", "18765"))
                key_var = tk.StringVar(value=draft.get("key", ""))
                ssh_var.trace_add("write", lambda *_a, v=ssh_var: self._set_remote_draft("ssh", v.get()))
                port_var.trace_add("write", lambda *_a, v=port_var: self._set_remote_draft("port", v.get()))
                key_var.trace_add("write", lambda *_a, v=key_var: self._set_remote_draft("key", v.get()))

                r1 = ttk.Frame(form_wrap)
                r1.pack(fill="x", pady=(0, px(8)))
                ttk.Entry(r1, textvariable=port_var, width=8).pack(side="right")
                ttk.Label(r1, text="远端端口", style="Muted.TLabel").pack(side="right", padx=(px(10), px(6)))
                ttk.Label(r1, text="固定域名", style="Muted.TLabel", width=8).pack(side="left", padx=(0, px(6)))
                PlaceholderEntry(
                    r1,
                    textvariable=url_var,
                    placeholder="https://ai.example.com",
                    width=18,
                ).pack(side="left", fill="x", expand=True, padx=(0, px(12)))
                ttk.Label(r1, text="VPS SSH", style="Muted.TLabel").pack(side="left", padx=(0, px(6)))
                PlaceholderEntry(
                    r1,
                    textvariable=ssh_var,
                    placeholder="ubuntu@your-vps[:22]",
                    width=16,
                ).pack(side="left", fill="x", expand=True)

                r2 = ttk.Frame(form_wrap)
                r2.pack(fill="x")
                ttk.Label(r2, text="SSH 私钥", style="Muted.TLabel", width=8).pack(side="left", padx=(0, px(6)))
                PlaceholderEntry(
                    r2,
                    textvariable=key_var,
                    placeholder="私钥文件路径（留空使用系统默认密钥）",
                    width=30,
                ).pack(side="left", fill="x", expand=True, padx=(0, px(8)))
                ttk.Button(
                    r2,
                    text="选择私钥",
                    command=lambda v=key_var: self._pick_custom_ssh_key(v),
                    padding=(px(8), px(4)),
                ).pack(side="left", padx=(0, px(6)))
                ttk.Button(
                    r2,
                    text="保存并应用",
                    style="Primary.TButton",
                    command=lambda u=url_var, s=ssh_var, k=key_var, p=port_var: self._save_remote_ssh_mode(u.get(), s.get(), k.get(), p.get()),
                    padding=(px(10), px(4)),
                ).pack(side="left", padx=(0, px(6)))
                ttk.Button(
                    r2,
                    text="取消",
                    command=self._cancel_remote_cfg_editor,
                    padding=(px(10), px(4)),
                ).pack(side="left")

        ttk.Separator(sec_conn).pack(fill="x", padx=px(14))

        tun_kind = self.remote_bridge.tunnel.tunnel_kind
        tun_warn = self.remote_bridge.tunnel.last_error
        if saved_mode == "external":
            row_tun = SettingRow(
                sec_conn,
                "外网固定入口",
                f"当前入口：{wan_url or st_cfg.remote_custom_url}",
            )
            row_tun.pack(fill="x")
            tun_box = ttk.Frame(row_tun.action)
            tun_box.pack()
            ttk.Button(
                tun_box,
                text="测试连通",
                style="Primary.TButton",
                command=self._test_custom_remote_async,
                padding=(px(10), px(4)),
            ).pack(side="left")
        elif saved_mode == "ssh":
            if tunnel_on:
                tun_sub = (
                    f"已开启（{tun_warn}）：{wan_url}"
                    if tun_warn
                    else f"已开启（自动保活重连）：{wan_url}"
                )
            elif tun_warn:
                tun_sub = f"未就绪（{tun_warn}）"
            else:
                tun_sub = f"待开启（经 {st_cfg.remote_ssh_target} 自动转发至远端 {st_cfg.remote_ssh_remote_port} 端口）"
            row_tun = SettingRow(sec_conn, "自建固定 HTTPS 隧道", tun_sub)
            row_tun.pack(fill="x")
            tun_box = ttk.Frame(row_tun.action)
            tun_box.pack()
            if self._remote_tunnel_busy:
                Badge(tun_box, text="隧道连接中…", kind="info").pack(side="left")
            else:
                if tunnel_on:
                    ttk.Button(
                        tun_box,
                        text="测试连通",
                        command=self._test_custom_remote_async,
                        padding=(px(10), px(4)),
                    ).pack(side="left", padx=(0, px(6)))
                    ttk.Button(
                        tun_box,
                        text="重连",
                        style="TButton",
                        command=self._restart_remote_tunnel,
                        padding=(px(10), px(4)),
                    ).pack(side="left", padx=(0, px(6)))
                ttk.Button(
                    tun_box,
                    text="关闭" if tunnel_on else "开启固定隧道",
                    style="Primary.TButton" if not tunnel_on else "TButton",
                    command=self._toggle_remote_tunnel,
                    padding=(px(10), px(4)),
                ).pack(side="left")
        else:
            if tunnel_on:
                if tun_kind != "Cloudflare" and tun_warn:
                    tun_sub = f"已开启（{tun_kind}，延迟偏高；Cloudflare 回退原因：{tun_warn[:60]}）：{wan_url}"
                else:
                    tun_sub = f"已开启（{tun_kind}）：{wan_url}"
            else:
                tun_sub = (
                    f"出门 4G/5G 远程连接电脑（已识别 cloudflared：{Path(cf_bin).name}）"
                    if cf_bin
                    else "出门 4G/5G 远程连接电脑（自动使用内置 OpenSSH 隧道）"
                )
            row_tun = SettingRow(sec_conn, "外网公网 HTTPS 隧道", tun_sub)
            row_tun.pack(fill="x")
            tun_box = ttk.Frame(row_tun.action)
            tun_box.pack()
            if self._remote_tunnel_busy:
                Badge(tun_box, text="隧道建立中…", kind="info").pack(side="left")
            else:
                if tunnel_on:
                    ttk.Button(
                        tun_box,
                        text="重建隧道",
                        style="TButton",
                        command=self._restart_remote_tunnel,
                        padding=(px(10), px(4)),
                    ).pack(side="left", padx=(0, px(6)))
                tun_btn_txt = "关闭外网隧道" if tunnel_on else "开启外网隧道"
                ttk.Button(
                    tun_box,
                    text=tun_btn_txt,
                    style="Primary.TButton" if not tunnel_on else "TButton",
                    command=self._toggle_remote_tunnel,
                    padding=(px(10), px(4)),
                ).pack(side="left")

        ttk.Separator(sec_conn).pack(fill="x", padx=px(14))

        qr_body = ttk.Frame(sec_conn, padding=(px(16), px(14)))
        qr_body.pack(fill="x")

        qr_frame = tk.Frame(qr_body, bg="#FFFFFF", highlightbackground="#DCE2EA", highlightthickness=1, padx=px(8), pady=px(8))
        qr_frame.pack(side="left", padx=(0, px(18)))

        qr_sz = px(180)
        if running:
            payload = self.remote_bridge.build_qr_payload()
            qr_img = make_qr_photo(self.root, payload, size=qr_sz)
            self._remote_qr_photo = qr_img
            if qr_img is not None:
                tk.Label(qr_frame, image=qr_img, bg="#FFFFFF", borderwidth=0).pack()
            else:
                tk.Label(qr_frame, text="二维码模块未就绪", bg="#FFFFFF", fg=PALETTE["muted"], width=22, height=10).pack()
        else:
            holder = tk.Frame(qr_frame, bg="#F8FAFC", width=qr_sz, height=qr_sz)
            holder.pack_propagate(False)
            holder.pack()
            tk.Label(
                holder,
                text="请先开启上方\n「手机 App 远程服务」\n生成配对二维码",
                bg="#F8FAFC",
                fg=PALETTE["muted"],
                font=("Microsoft YaHei UI", 9),
                justify="center",
            ).place(relx=0.5, rely=0.5, anchor="center")

        right_col = ttk.Frame(qr_body)
        right_col.pack(side="left", fill="both", expand=True)

        status_row = ttk.Frame(right_col)
        status_row.pack(fill="x", pady=(0, px(8)))
        if running and (tunnel_on or (has_custom and not uses_custom_ssh)):
            Badge(status_row, text="局域网 + 外网就绪", kind="success").pack(side="left")
        elif running:
            Badge(status_row, text="局域网就绪", kind="success").pack(side="left")
        else:
            Badge(status_row, text="未启动", kind="warning").pack(side="left")

        if running:
            code_txt = self.remote_bridge.get_pair_code()
            tk.Label(
                status_row,
                text=f"一次性配对码：{code_txt}",
                bg="#EEF4FF",
                fg="#1D4ED8",
                font=("Consolas", 10, "bold"),
                padx=px(8),
                pady=px(2),
            ).pack(side="left", padx=(px(10), 0))

        apk_path = get_app_dir() / "AI员工群手机端.apk"
        apk_hint = f"手机安装包：{apk_path.name}（已就绪）" if apk_path.is_file() else "手机安装包：请先构建 AI员工群手机端.apk"
        ttk.Label(
            right_col,
            text=f"1. 在 Android/鸿蒙手机安装「AI员工群手机端.apk」\n"
                 f"2. 打开 App 点击「扫码连接电脑」，扫描左侧二维码\n"
                 f"3. App 自动上报设备型号、Android ID 与 Keystore 公钥指纹，在电脑端确认后永久信任\n"
                 f"{apk_hint}",
            style="Muted.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(0, px(10)))

        if running:
            addr_lines = [f"局域网地址：{lan_url}"]
            if wan_url:
                addr_lines.append(f"外网地址：{wan_url}")
            ttk.Label(right_col, text="\n".join(addr_lines), font=("Consolas", 8), foreground="#475569").pack(
                anchor="w", pady=(0, px(10))
            )
            btn_row = ttk.Frame(right_col)
            btn_row.pack(anchor="w")
            ttk.Button(
                btn_row,
                text="复制配对配置 (供手动粘贴)",
                command=self._copy_remote_payload,
                padding=(px(10), px(4)),
            ).pack(side="left", padx=(0, px(8)))
            ttk.Button(
                btn_row,
                text="刷新配对码",
                command=self._refresh_remote_qr,
                padding=(px(10), px(4)),
            ).pack(side="left")

        # 3. Trusted Devices Card
        trusted_cnt = sum(1 for d in self.store.trusted_devices if d.status == "trusted")
        sec_dev = SectionCard(wrap, text=f"已保存的信任手机设备（{trusted_cnt} 台已信任）")
        sec_dev.pack(fill="x", pady=(0, px(16)))

        if not self.store.trusted_devices:
            ttk.Label(
                sec_dev,
                text="暂无已配对手机设备。开启远程服务后用手机 App 扫码即可绑定并记录设备硬件信息。",
                style="Muted.TLabel",
                padding=(px(16), px(16)),
            ).pack(anchor="w")
        else:
            online_ids = self.remote_bridge.online_device_ids()
            for idx, dev in enumerate(self.store.trusted_devices):
                if idx > 0:
                    ttk.Separator(sec_dev).pack(fill="x", padx=px(14))
                row = ttk.Frame(sec_dev, padding=(px(16), px(12)))
                row.pack(fill="x")

                btns = ttk.Frame(row)
                btns.pack(side="right", padx=(px(10), 0))
                ttk.Button(
                    btns,
                    text="重命名",
                    command=lambda d=dev: self._rename_trusted_device(d),
                    padding=(px(8), px(3)),
                ).pack(side="left", padx=(0, px(6)))
                if dev.status == "trusted":
                    ttk.Button(
                        btns,
                        text="吊销信任",
                        style="Danger.Link.TButton",
                        command=lambda d=dev: self._toggle_device_trust(d, False),
                        padding=(px(6), px(3)),
                    ).pack(side="left", padx=(0, px(4)))
                else:
                    ttk.Button(
                        btns,
                        text="恢复信任",
                        style="Primary.TButton",
                        command=lambda d=dev: self._toggle_device_trust(d, True),
                        padding=(px(8), px(3)),
                    ).pack(side="left", padx=(0, px(4)))
                ttk.Button(
                    btns,
                    text="删除",
                    style="Danger.Link.TButton",
                    command=lambda d=dev: self._delete_trusted_device(d),
                    padding=(px(6), px(3)),
                ).pack(side="left")

                info_col = ttk.Frame(row)
                info_col.pack(side="left", fill="x", expand=True)

                line1 = ttk.Frame(info_col)
                line1.pack(anchor="w")
                is_online = dev.device_id in online_ids and dev.status == "trusted"
                dot_col = WECHAT_GREEN if is_online else "#9CA3AF"
                tk.Label(line1, text="●", bg=PALETTE["bg"], fg=dot_col, font=("Microsoft YaHei UI", 8)).pack(
                    side="left", padx=(0, px(5))
                )
                ttk.Label(line1, text=dev.device_name or dev.model or "Android 设备", style="Strong.TLabel").pack(side="left")
                if dev.status == "trusted":
                    Badge(line1, text="在线" if is_online else "已信任", kind="success" if is_online else "info").pack(
                        side="left", padx=(px(8), 0)
                    )
                else:
                    Badge(line1, text="已吊销", kind="danger").pack(side="left", padx=(px(8), 0))

                ttk.Label(
                    info_col,
                    text=f"硬件：{dev.hardware_summary}  ·  App v{dev.app_version or '1.0'}",
                    style="Muted.TLabel",
                ).pack(anchor="w", pady=(px(3), 0))
                ttk.Label(
                    info_col,
                    text=(
                        f"Android ID：{dev.android_id}  ·  公钥指纹：{dev.key_fingerprint}\n"
                        f"配对时间：{dev.paired_at}  ·  最近连接：{dev.last_seen}"
                        + (f" ({dev.last_ip})" if dev.last_ip else "")
                    ),
                    font=("Consolas", 8),
                    foreground="#64748B",
                    justify="left",
                ).pack(anchor="w", pady=(px(2), 0))

        self.remote_scroll.schedule()

    # ------------------------------------------------------------------
    # Navigation & Project Tree Refresh
    # ------------------------------------------------------------------
    def _switch_page(self, key: str) -> None:
        self._close_mention_popup()
        self._close_emp_quick_switcher()
        self.active_page = key
        self._update_rail_visuals()

        chrome = getattr(self, "chrome", None)
        use_batch = self._use_batch_redraw()
        if use_batch:
            chrome.begin_update()
        try:
            for hdr in (self.hdr_chats, self.hdr_employees, self.hdr_remote, self.hdr_settings):
                hdr.pack_forget()
            {
                "chats": self.hdr_chats,
                "employees": self.hdr_employees,
                "remote": self.hdr_remote,
                "settings": self.hdr_settings,
            }[key].pack(fill="both", expand=True)
            for pkey, frame in self.pages.items():
                if pkey != key:
                    frame.pack_forget()
            self.pages[key].pack(fill="both", expand=True)

            if key == "employees":
                self._render_employees_page()
            elif key == "remote":
                self._render_remote_page()
            elif key == "settings":
                self._render_settings_page()
            else:
                self._refresh_drawer()
                if self.active_conv_id:
                    self._mark_conversation_read(self.active_conv_id, broadcast=True)
        finally:
            if use_batch:
                chrome.end_update()
            if chrome is not None:
                if getattr(chrome, "_native_paint", False):
                    chrome.schedule_cache()
                else:
                    self._force_clean_redraw()

    def _refresh_project_tree(self) -> None:
        kw = self.search_var.get().strip().lower()
        projects = sorted(
            self.store.projects,
            key=lambda p: (not p.pinned, "".join(chr(122 - ord(c)) if c.isdigit() else c for c in p.updated_at)),
        )
        nodes: list[ProjectNode] = []
        for proj in projects:
            convs = self.store.get_project_conversations(proj.id)
            proj_match = not kw or kw in proj.name.lower() or any(kw in d.lower() for d in proj.all_workdirs)
            conv_nodes: list[ConversationNode] = []
            for conv in convs:
                preview, last_ts = self.store.get_last_message_preview(conv.id)
                if self._conv_status.get(conv.id):
                    preview = self._conv_status[conv.id]
                if not proj_match and kw not in conv.title.lower() and kw not in preview.lower():
                    continue
                last_emp = self.store.get_employee(conv.last_employee_id) if conv.last_employee_id else None
                emp_av = resolve_engine_avatar(last_emp.engine, last_emp.avatar_path) if last_emp else ""
                conv_nodes.append(
                    ConversationNode(
                        conv_id=conv.id,
                        project_id=proj.id,
                        title=conv.title,
                        preview=preview,
                        time_text=short_time(last_ts or conv.updated_at),
                        pinned=conv.pinned,
                        unread=conv.unread,
                        busy=self.orchestrator.is_conversation_busy(conv.id),
                        last_emp_initials=last_emp.initials if last_emp else "",
                        last_emp_color=last_emp.color if last_emp else WECHAT_GREEN,
                        last_emp_avatar=emp_av,
                    )
                )
            if kw and not proj_match and not conv_nodes:
                continue
            base_name = Path(proj.workdir).name or proj.workdir
            folder_lbl = f"{base_name} +{len(proj.extra_workdirs)}" if proj.extra_workdirs else base_name
            nodes.append(
                ProjectNode(
                    project_id=proj.id,
                    name=proj.name,
                    folder_name=folder_lbl,
                    workdir=proj.workdir,
                    pinned=proj.pinned,
                    collapsed=(False if kw else proj.collapsed),
                    conversations=conv_nodes,
                )
            )
        self.project_tree.set_data(nodes, self.active_conv_id)

    def _select_conversation(self, conv_id: str, force: bool = False) -> None:
        if not force and conv_id == self.active_conv_id:
            return
        conv = self.store.get_conversation(conv_id)
        if conv is None:
            return
        proj = self.store.get_project(conv.project_id)
        if proj is None:
            return

        self._close_mention_popup()
        prev_conv_id = self.active_conv_id
        if prev_conv_id and prev_conv_id != conv_id:
            if self.pending_attachments:
                self._draft_attachments[prev_conv_id] = list(self.pending_attachments)
            else:
                self._draft_attachments.pop(prev_conv_id, None)
            self.pending_attachments = list(self._draft_attachments.get(conv_id, []))
        self.active_conv_id = conv_id
        self._mark_conversation_read(conv.id, broadcast=True, refresh_tree=False)

        chrome = getattr(self, "chrome", None)
        use_batch = self._use_batch_redraw()
        if use_batch:
            chrome.begin_update()
        try:
            self._update_header()
            self._refresh_project_tree()
            emp_map = {e.id: e for e in self.store.employees}
            self.chat_area.load_messages(
                self.store.get_messages(conv.id),
                emp_map,
                workdir=proj.workdir,
                extra_workdirs=proj.extra_workdirs,
                user_avatar_path=self.store.settings.user_avatar_path,
            )
            self._refresh_drawer()
            self._refresh_quick_mention_bar()
            self._update_composer_controls()
        finally:
            if use_batch:
                chrome.end_update()

    def _update_header(self) -> None:
        proj, conv = self._active_pair()
        if proj is None or conv is None:
            return
        pname = proj.name if len(proj.name) <= 14 else proj.name[:13] + "…"
        ctitle = conv.title if len(conv.title) <= 20 else conv.title[:19] + "…"
        self.proj_crumb_var.set(pname)
        self.conv_title_var.set(ctitle)
        wd_ok = bool(proj.workdir and os.path.isdir(proj.workdir))
        wd_name = (Path(proj.workdir).name or proj.workdir) if proj.workdir else "未设置目录"
        if len(wd_name) > 14:
            wd_name = wd_name[:13] + "…"
        suffix = f" +{len(proj.extra_workdirs)}" if proj.extra_workdirs else ""
        if wd_ok:
            self.proj_workdir_var.set(f" {wd_name}{suffix}")
            self.proj_workdir_lbl.configure(bg="#F3F4F6", fg="#5A6270")
        else:
            self.proj_workdir_var.set(f" 目录缺失 · {wd_name}")
            self.proj_workdir_lbl.configure(bg="#FEF3C7", fg="#B45309")
        self.conv_status_var.set(self._conv_status.get(conv.id, ""))

    def _get_active_members(self, proj: Project | None) -> list[Employee]:
        muted = set(proj.muted_members) if proj is not None else set()
        return [e for e in self.store.employees if e.enabled and e.id not in muted]

    def _toggle_busy_send_mode(self) -> None:
        self._busy_send_mode = "queue" if self._busy_send_mode == "steer" else "steer"
        self._update_composer_controls()

    def _render_queue_strip(self) -> None:
        if not hasattr(self, "queue_strip"):
            return
        for child in self.queue_strip.winfo_children():
            child.destroy()
        items = self.orchestrator.get_queued_turns(self.active_conv_id) if self.active_conv_id else []
        if not items:
            if self.queue_strip.winfo_manager():
                self.queue_strip.pack_forget()
            return
        if not self.queue_strip.winfo_manager():
            anchor_w = getattr(self, "composer_splitter", self.composer)
            self.queue_strip.pack(before=anchor_w, fill="x")
        px = self.px
        running_ids = set(self.orchestrator.get_running_employee_ids(self.active_conv_id))
        for q in items[:3]:
            row = tk.Frame(self.queue_strip, bg="#EEF8F2", padx=px(12), pady=px(4))
            row.pack(fill="x", pady=(0, 1))
            tgts = " / ".join(q.get("targets") or [])
            q_tids = set(q.get("target_ids") or [])
            is_other_model = bool(running_ids and q_tids and not (q_tids & running_ids))
            preview = " ".join(str(q.get("text") or "").splitlines()).strip()
            if len(preview) > 54:
                preview = preview[:54] + "…"
            if not preview and q.get("attachments"):
                preview = f"[附件 {len(q['attachments'])} 个]"
            tk.Label(
                row,
                text=f"⏳ 排队({tgts}): {preview}",
                bg="#EEF8F2",
                fg="#166534",
                font=("Microsoft YaHei UI", 8),
                anchor="w",
            ).pack(side="left", fill="x", expand=True)
            qid = q["id"]
            b_cancel = tk.Label(
                row,
                text="取消",
                bg="#EEF8F2",
                fg="#DC2626",
                font=("Microsoft YaHei UI", 8),
                padx=px(6),
                cursor="hand2",
            )
            b_cancel.pack(side="right")
            b_cancel.bind("<Button-1>", lambda _e, qid_=qid: self._cancel_queued_turn(qid_))
            b_now = tk.Label(
                row,
                text="🔀 立即并行" if is_other_model else "⚡ 立即插话",
                bg="#E0F2FE" if is_other_model else "#DCFCE7",
                fg="#0369A1" if is_other_model else "#065F46",
                font=("Microsoft YaHei UI", 8, "bold"),
                padx=px(7),
                pady=px(1),
                cursor="hand2",
            )
            b_now.pack(side="right", padx=(px(6), px(4)))
            b_now.bind("<Button-1>", lambda _e, qid_=qid: self._promote_queued_turn(qid_))

    def _cancel_queued_turn(self, queue_id: str) -> None:
        if self.active_conv_id:
            self.orchestrator.cancel_queued(self.active_conv_id, queue_id)

    def _promote_queued_turn(self, queue_id: str) -> None:
        if self.active_conv_id:
            self._execute_queued_turn(self.active_conv_id, queue_id=queue_id, steer=True)

    def _update_composer_controls(self) -> None:
        proj, conv = self._active_pair()
        if proj is None or conv is None:
            return
        busy = self.orchestrator.is_conversation_busy(conv.id)
        if busy:
            if not self.btn_stop.winfo_manager():
                self.btn_stop.pack(side="right")
            if not self.btn_busy_mode.winfo_manager():
                self.btn_busy_mode.pack(side="right", padx=(0, self.px(4)))
        else:
            if self.btn_stop.winfo_manager():
                self.btn_stop.pack_forget()
            if self.btn_busy_mode.winfo_manager():
                self.btn_busy_mode.pack_forget()
            self.btn_send.configure(text="发送")

        mode_col = "#087DFF" if proj.dispatch_mode == "parallel" else WECHAT_GREEN
        self.btn_mode.configure(image=vector_icon(self.root, "bolt", self.px(16), color=mode_col))
        relay_col = WECHAT_GREEN if proj.auto_relay else PALETTE["muted"]
        self.btn_relay.configure(image=vector_icon(self.root, "relay", self.px(16), color=relay_col))
        self._update_target_hint()
        self._render_attachment_chips()
        self._render_queue_strip()

    def _update_target_hint(self) -> None:
        proj, conv = self._active_pair()
        if proj is None or conv is None:
            self.target_hint_var.set("")
            return
        text = self.input_text.get("1.0", "end").strip()
        active_members = self._get_active_members(proj)
        busy = self.orchestrator.is_conversation_busy(conv.id)
        running_ids = set(self.orchestrator.get_running_employee_ids(conv.id)) if busy else set()
        live_ids = set(self.orchestrator.get_live_steerable_employee_ids(conv.id)) if busy else set()
        targets, reason = self.orchestrator.resolve_targets(
            text, proj, conv, active_members, prefer_running=busy
        )
        mode_txt = "并行" if proj.dispatch_mode == "parallel" else "顺序"
        relay_txt = " · 自动互@" if proj.auto_relay else ""
        sim_txt = " · [模拟]" if self.store.settings.simulation_mode else ""

        if busy and running_ids and targets:
            target_ids = {t.id for t in targets}
            overlap = target_ids & running_ids
            names = " / ".join(t.name for t in targets)
            running_names = " / ".join(e.name for e in active_members if e.id in running_ids) or "当前员工"
            if overlap:
                can_live = bool(overlap & live_ids) or all(
                    t.engine in ("codex", "claude", "antigravity") for t in targets if t.id in overlap
                )
                if self._busy_send_mode == "queue":
                    self.btn_busy_mode.configure(text="⏳ 排到本轮后")
                    self.btn_send.configure(text="⏳ 排队")
                    self.target_hint_var.set(f"{running_names} 运行中 · 将排队待本轮完成后发给 {names}{sim_txt}")
                elif can_live:
                    self.btn_busy_mode.configure(text="⚡ 实时插话")
                    self.btn_send.configure(text="⚡ 插话")
                    self.target_hint_var.set(f"{running_names} 运行中 · 发送将实时插话 {names}（@其他员工可并行）{sim_txt}")
                else:
                    self.btn_busy_mode.configure(text="⚡ 打断重发")
                    self.btn_send.configure(text="⚡ 重发")
                    self.target_hint_var.set(f"{running_names} 运行中 · 发送将中断并重新回复 → {names}{sim_txt}")
            else:
                if self._busy_send_mode == "queue":
                    self.btn_busy_mode.configure(text="⏳ 排队等待")
                    self.btn_send.configure(text="⏳ 排队")
                    self.target_hint_var.set(f"{running_names} 运行中 · 将排队等待完成后发给 {names}{sim_txt}")
                else:
                    self.btn_busy_mode.configure(text="🔀 并行发送")
                    self.btn_send.configure(text="🔀 并行")
                    self.target_hint_var.set(f"{running_names} 运行中 · 将并行发给 {names}（不打断当前）{sim_txt}")
            return

        if not busy or not running_ids:
            self.btn_send.configure(text="发送")

        if not targets:
            self.target_hint_var.set(f"首次未 @ 员工将仅记录消息，不触发回复 · 点击头像或键入 @ 可呼叫员工{sim_txt}")
        elif reason == "bound" and len(targets) == 1:
            t = targets[0]
            self.target_hint_var.set(f"原生续聊 → {t.name} · 随时可 @ 其他员工{sim_txt}")
        elif reason == "sticky" and len(targets) == 1:
            t = targets[0]
            self.target_hint_var.set(f"延续上次 → {t.name} · 随时可 @ 其他员工{sim_txt}")
        elif len(targets) == 1:
            t = targets[0]
            m_name, eff = self._effective_model_and_effort(t)
            tail = f" ({m_name} · {eff})" if eff else f" ({m_name})"
            self.target_hint_var.set(f"发给: {t.name}{tail}{sim_txt}")
        else:
            sep = " / " if proj.dispatch_mode == "parallel" else " → "
            names = sep.join(t.name for t in targets)
            self.target_hint_var.set(f"{mode_txt}: {names}{relay_txt}{sim_txt}")

    # ------------------------------------------------------------------
    # Composer Input, @Mentions, Attachments, Sending
    # ------------------------------------------------------------------
    def _on_input_yscroll(self, first: str, last: str) -> None:
        if not hasattr(self, "input_scroll"):
            return
        self.input_scroll.set(first, last)
        try:
            overflow = (float(last) - float(first)) < 0.995
        except ValueError:
            overflow = False
        if overflow and not self.input_scroll.winfo_manager():
            self.input_scroll.pack(side="right", fill="y")
        elif not overflow and self.input_scroll.winfo_manager():
            self.input_scroll.pack_forget()

    def _sync_input_hint(self) -> None:
        has_text = bool(self.input_text.get("1.0", "end-1c"))
        if has_text and self.input_hint.winfo_manager():
            self.input_hint.place_forget()
        elif not has_text and not self.input_hint.winfo_manager():
            self.input_hint.place(x=self.px(2), y=self.px(1))

    def _on_input_return(self, event) -> str | None:
        if self.mention_popup is not None and not self.mention_popup._closed:
            self.mention_popup.pick_current()
            return "break"
        if event.state & 0x0001:
            return None
        self._send_message()
        return "break"

    def _on_input_tab(self, _event) -> str | None:
        if self.mention_popup is not None and not self.mention_popup._closed:
            self.mention_popup.pick_current()
            return "break"
        return None

    def _on_input_nav_up(self, _event) -> str | None:
        if self.mention_popup is not None and not self.mention_popup._closed:
            self.mention_popup.move(-1)
            return "break"
        if not self.input_text.get("1.0", "end").strip():
            msgs = self.store.get_messages(self.active_conv_id)
            last_u = next((m for m in reversed(msgs) if m.sender_type == "user" and m.content.strip()), None)
            if last_u is not None:
                self.input_text.insert("1.0", last_u.content)
                self.input_text.mark_set("insert", "end")
                self._sync_input_hint()
                self._update_target_hint()
                return "break"
        return None

    def _on_input_nav_down(self, _event) -> str | None:
        if self.mention_popup is not None and not self.mention_popup._closed:
            self.mention_popup.move(1)
            return "break"
        return None

    def _on_input_escape(self, _event) -> str | None:
        if self.mention_popup is not None and not self.mention_popup._closed:
            self._close_mention_popup()
            return "break"
        return None

    def _on_input_paste(self, _event=None) -> str | None:
        """If clipboard holds an image, save it into project _attachments and attach automatically."""
        try:
            from PIL import Image, ImageGrab

            clip = ImageGrab.grabclipboard()
        except Exception:
            return None
        if clip is None:
            return None
        if isinstance(clip, list):
            added = 0
            for item in clip:
                p = Path(str(item))
                if p.exists() and str(p) not in self.pending_attachments:
                    self.pending_attachments.append(str(p))
                    added += 1
            if added:
                self._render_attachment_chips()
                notify(self.root, f"已附加 {added} 个剪贴板文件。", kind="success", duration=1600)
                return "break"
            return None
        if isinstance(clip, Image.Image):
            proj, _ = self._active_pair()
            if proj is not None and not self._ensure_project_workdir(proj):
                return "break"
            base_dir = Path(proj.workdir) if (proj and proj.workdir and os.path.isdir(proj.workdir)) else Path(self.store.settings.default_workdir)
            if not base_dir.is_dir():
                notify(self.root, "当前工作目录不可用，请先重新选择项目目录。", kind="warning")
                return "break"
            att_dir = base_dir / "_attachments"
            att_dir.mkdir(parents=True, exist_ok=True)
            fname = f"paste_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            out_path = att_dir / fname
            clip.save(out_path, format="PNG")
            self.pending_attachments.append(str(out_path))
            self._render_attachment_chips()
            notify(self.root, f"已粘贴剪贴板图片：{fname}", kind="success", duration=1800)
            return "break"
        return None

    def _on_input_key_release(self, event) -> None:
        self._sync_input_hint()
        self._update_target_hint()
        self._sync_quick_mention_highlights()
        if event.keysym in ("Up", "Down", "Return", "Tab", "Escape", "Shift_L", "Shift_R"):
            return
        self._check_at_trigger()

    def _check_at_trigger(self) -> None:
        before = self.input_text.get("1.0", "insert")
        idx = before.rfind("@")
        if idx == -1:
            self._close_mention_popup()
            return
        query = before[idx + 1:]
        if " " in query or "\n" in query or len(query) > 20:
            self._close_mention_popup()
            return
        self._show_mention_popup(query)

    def _open_mention_from_button(self) -> None:
        self.input_text.focus_set()
        self.input_text.insert("insert", "@")
        self._sync_input_hint()
        self._show_mention_popup("")

    def _show_mention_popup(self, query: str) -> None:
        proj, _ = self._active_pair()
        members = self._get_active_members(proj)
        q = query.lower().strip()
        items: list[tuple[str, str, str, str, str]] = []
        for emp in members:
            em = ENGINE_META.get(emp.engine, ENGINE_META["custom"])
            aliases = [emp.name.lower(), em["short"].lower(), emp.engine.lower()]
            if emp.engine == "deepseek":
                aliases.extend(["小助手", "assistant"])
            if not q or any(q in a for a in aliases):
                av_img = resolve_engine_avatar(emp.engine, emp.avatar_path)
                m_name, eff = self._effective_model_and_effort(emp)
                sub = f"{m_name} · {eff}" if eff else m_name
                items.append((emp.name, emp.name, sub, emp.color, av_img))
        if not q or q in "全体成员all":
            items.append(("全体成员", "全体成员", f"{len(members)} 位 AI 员工", WECHAT_GREEN, ""))
        if not items:
            self._close_mention_popup()
            return

        self._close_mention_popup()
        bbox = self.input_text.bbox("insert")
        if bbox:
            px = self.input_text.winfo_rootx() + bbox[0]
            py = self.input_text.winfo_rooty() + bbox[1]
        else:
            px = self.input_text.winfo_rootx() + self.px(12)
            py = self.input_text.winfo_rooty()
        self.mention_popup = MentionPopup(self.root, items, px, py, self._complete_mention)

    def _complete_mention(self, name: str) -> None:
        before = self.input_text.get("1.0", "insert")
        idx = before.rfind("@")
        if idx != -1:
            tail_len = len(before) - idx
            self.input_text.delete(f"insert-{tail_len}c", "insert")
        self.input_text.insert("insert", f"@{name} ")
        self.input_text.focus_set()
        self._sync_input_hint()
        self._update_target_hint()
        self._sync_quick_mention_highlights()

    def _insert_mention_text(self, name: str, toggle: bool = False) -> None:
        if self.active_page != "chats":
            self._switch_page("chats")
        cur = self.input_text.get("1.0", "end-1c")
        pat = re.compile(r"@" + re.escape(name) + r"(?![A-Za-z0-9_])\s*", flags=re.IGNORECASE)
        if pat.search(cur):
            if toggle:
                new_txt = pat.sub("", cur, count=1).lstrip()
                self.input_text.delete("1.0", "end")
                if new_txt:
                    self.input_text.insert("1.0", new_txt)
        else:
            prefix = "" if (not cur or cur.endswith((" ", "\n"))) else " "
            self.input_text.insert("insert", f"{prefix}@{name} ")
        self.input_text.focus_set()
        self._sync_input_hint()
        self._update_target_hint()
        self._sync_quick_mention_highlights()

    def _maybe_close_mention(self) -> None:
        if self.mention_popup is None or self.mention_popup._closed:
            return
        focused = self.root.focus_get()
        if focused is not self.input_text:
            self._close_mention_popup()

    def _close_mention_popup(self) -> None:
        if self.mention_popup is not None and not self.mention_popup._closed:
            self.mention_popup.close()
        self.mention_popup = None

    def _attach_files(self) -> None:
        proj, _ = self._active_pair()
        init = proj.workdir if proj else self.store.settings.default_workdir
        paths = filedialog.askopenfilenames(title="选择要附带给 AI 员工的文件", initialdir=init)
        for p in paths:
            if p not in self.pending_attachments:
                self.pending_attachments.append(p)
        self._render_attachment_chips()

    def _render_attachment_chips(self) -> None:
        for child in self.attach_strip.winfo_children():
            child.destroy()
        for path in self.pending_attachments[:2]:
            chip = tk.Frame(self.attach_strip, bg="#EEF2F6", padx=self.px(6), pady=self.px(2))
            chip.pack(side="left", padx=(0, self.px(4)))
            name = Path(path).name
            if len(name) > 14:
                name = name[:12] + "…"
            lbl = tk.Label(chip, text=name, bg="#EEF2F6", fg="#374151", font=("Microsoft YaHei UI", 8))
            lbl.pack(side="left")
            Tooltip(lbl, path)
            rm = tk.Label(chip, text=" ×", bg="#EEF2F6", fg="#6B7280", font=("Microsoft YaHei UI", 8, "bold"), cursor="hand2")
            rm.pack(side="left")
            rm.bind("<Button-1>", lambda _e, p=path: self._remove_attachment(p))
        if len(self.pending_attachments) > 2:
            more = tk.Label(
                self.attach_strip,
                text=f"+{len(self.pending_attachments) - 2} ▾",
                bg="#E6F5EC",
                fg="#068A45",
                font=("Microsoft YaHei UI", 8, "bold"),
                padx=self.px(5),
                pady=self.px(2),
                cursor="hand2",
            )
            more.pack(side="left")
            more.bind("<Button-1>", self._show_attachments_menu)
            Tooltip(more, "点击查看或移除全部附加文件")

    def _show_attachments_menu(self, event) -> None:
        menu = ThemedMenu(self.root, tearoff=False)
        for p in list(self.pending_attachments):
            menu.add_command(label=f"× 移除 {Path(p).name}", command=lambda path=p: self._remove_attachment(path))
        menu.add_separator()
        menu.add_command(label="清空全部附件", command=self._clear_all_attachments)
        menu.tk_popup(event.x_root, event.y_root)

    def _clear_all_attachments(self) -> None:
        self.pending_attachments.clear()
        self._render_attachment_chips()

    def _remove_attachment(self, path: str) -> None:
        if path in self.pending_attachments:
            self.pending_attachments.remove(path)
        self._render_attachment_chips()

    def _auto_title_conversation(self, conv: Conversation, user_text: str) -> None:
        if conv.title not in ("新对话", "日常协作对话"):
            return
        cleaned = re.sub(r"@[\w\u4e00-\u9fff\-]+", "", user_text).strip()
        cleaned = " ".join(cleaned.splitlines()).strip()
        if not cleaned:
            return
        conv.title = cleaned[:18] + ("…" if len(cleaned) > 18 else "")
        self.store.update_conversation(conv)
        self._update_header()

    def _record_user_message_only(
        self,
        proj: Project,
        conv: Conversation,
        text: str,
        attachments: list[str],
        *,
        meta: str = "",
    ) -> dict:
        """Persist and display a user message without invoking any AI model (e.g. first turn without @)."""
        self._auto_title_conversation(conv, text)
        self.store.update_conversation(conv, touch=True)
        user_msg = ChatMessage(
            id=new_id("msg"),
            conversation_id=conv.id,
            sender_type="user",
            sender_id="user",
            sender_name=self.store.settings.user_name,
            content=text,
            timestamp=now_iso(),
            status="done",
            attachments=attachments,
            meta=meta,
        )
        self.store.append_message(user_msg)
        msg_dict = self._serialize_message_for_mobile(user_msg, proj)
        self.remote_bridge.broadcast_event(
            "message_start",
            {
                "conversation_id": conv.id,
                "message": msg_dict,
                "running_employee_ids": self.orchestrator.get_running_employee_ids(conv.id),
            },
        )
        if conv.id == self.active_conv_id and self.active_page == "chats":
            emp_map = {e.id: e for e in self.store.employees}
            self.chat_area.add_message(
                user_msg,
                emp_map,
                workdir=proj.workdir,
                extra_workdirs=proj.extra_workdirs,
                user_avatar_path=self.store.settings.user_avatar_path,
            )
        self._refresh_project_tree()
        if conv.id == self.active_conv_id:
            self._update_composer_controls()
        return msg_dict

    def _commit_and_dispatch_user_message(
        self,
        proj: Project,
        conv: Conversation,
        text: str,
        attachments: list[str],
        targets: list[Employee],
        *,
        meta: str = "",
        steer: bool = False,
        sender_meta: str = "",
        voice_mode: bool = False,
    ) -> tuple[dict, str]:
        """Save user message and route smartly: live-steer same running CLI, parallel-launch other models, or restart fallback.

        Returns `(msg_dict, action)` where `action` is `'live_steer' | 'restart_steer' | 'parallel' | 'normal'`.
        """
        running_ids = set(self.orchestrator.get_running_employee_ids(conv.id))
        steerable_ids = set(self.orchestrator.get_live_steerable_employee_ids(conv.id))
        target_ids = {t.id for t in targets}
        overlap = target_ids & running_ids

        # Pre-classify tag so user_msg is persisted & broadcast BEFORE live steer splits the agent bubble
        if steer and overlap:
            action = "live_steer" if (overlap & steerable_ids) else "restart_steer"
        elif running_ids and not overlap:
            action = "parallel"
        else:
            action = "normal"

        auto_tag = {
            "live_steer": "实时插话",
            "restart_steer": "中途插入",
            "parallel": "并行发送",
            "normal": "",
        }[action]
        meta_parts: list[str] = []
        if meta:
            meta_parts.append(meta)
        elif auto_tag:
            meta_parts.append(auto_tag)
        if voice_mode and "朗读" not in " ".join(meta_parts):
            meta_parts.append("🎧 朗读")
        if sender_meta and sender_meta not in meta_parts:
            meta_parts.append(sender_meta)
        final_meta = " · ".join(meta_parts)

        self._auto_title_conversation(conv, text)
        conv.last_employee_id = targets[-1].id
        self.store.update_conversation(conv, touch=True)

        user_msg = ChatMessage(
            id=new_id("msg"),
            conversation_id=conv.id,
            sender_type="user",
            sender_id="user",
            sender_name=self.store.settings.user_name,
            content=text,
            timestamp=now_iso(),
            status="done",
            attachments=attachments,
            meta=final_meta,
        )
        self.store.append_message(user_msg)
        msg_dict = self._serialize_message_for_mobile(user_msg, proj)
        self.remote_bridge.broadcast_event(
            "message_start",
            {
                "conversation_id": conv.id,
                "message": msg_dict,
                "running_employee_ids": self.orchestrator.get_running_employee_ids(conv.id),
            },
        )
        if conv.id == self.active_conv_id and self.active_page == "chats":
            emp_map = {e.id: e for e in self.store.employees}
            self.chat_area.add_message(
                user_msg,
                emp_map,
                workdir=proj.workdir,
                extra_workdirs=proj.extra_workdirs,
                user_avatar_path=self.store.settings.user_avatar_path,
            )

        live_steered: list[Employee] = []
        remaining: list[Employee] = list(targets)
        if steer and overlap:
            # Prefer true in-flight live steering (Codex turn/steer, Claude/Agy stream-json) without stopping!
            live_steered, remaining = self.orchestrator.try_live_steer(
                conv.id, targets, text, attachments, proj.all_workdirs,
                voice_mode=voice_mode, steer_msg_id=user_msg.id,
            )
            action = "live_steer" if live_steered else "restart_steer"

        if remaining:
            rem_overlaps = bool({e.id for e in remaining} & running_ids)
            self.orchestrator.dispatch(
                project=proj,
                conversation=conv,
                user_text=text,
                attachments=attachments,
                active_members=self._get_active_members(proj),
                history_snapshot=self.store.get_messages(conv.id),
                settings=self.store.settings,
                explicit_targets=remaining,
                steer=steer and rem_overlaps,
                voice_mode=voice_mode,
            )

        self._refresh_project_tree()
        if conv.id == self.active_conv_id:
            self._update_composer_controls()
        return msg_dict, action

    def _ensure_project_workdir(self, proj: Project) -> bool:
        """Verify `proj.workdir` exists; if missing/moved/unavailable, prompt user to re-select (never silently fall back)."""
        if proj.workdir and os.path.isdir(proj.workdir):
            return True
        missing_str = proj.workdir or "（未设置）"
        ok = Dialogs.confirm(
            self.root,
            f"当前项目「{proj.name}」的工作目录不存在或暂不可访问：\n{missing_str}\n\n是否立即重新选择工作目录？",
            title="工作目录不可用",
        )
        if not ok:
            return False

        init_dir = str(get_workspaces_root())
        if proj.workdir:
            cand = Path(proj.workdir)
            for parent in cand.parents:
                try:
                    if parent.is_dir():
                        init_dir = str(parent)
                        break
                except OSError:
                    continue

        while True:
            chosen = filedialog.askdirectory(title=f"为项目「{proj.name}」重新选择工作目录", initialdir=init_dir)
            if not chosen:
                return False
            resolved = str(Path(chosen).resolve())
            if Path(resolved) == get_app_dir().resolve():
                notify(self.root, "不能将项目工作目录设为工作台程序自身目录，请重新选择。", kind="warning")
                continue
            if not os.path.isdir(resolved):
                notify(self.root, "所选目录不可访问，请重新选择。", kind="warning")
                continue
            if resolved in proj.extra_workdirs:
                proj.extra_workdirs.remove(resolved)
            proj.workdir = resolved
            proj.external_bindings = detect_project_bindings(resolved)
            self.store.update_project(proj, touch=True)
            for c in self.store.get_project_conversations(proj.id):
                self.orchestrator.bump_session_epoch(c.id)
                self.orchestrator.stop_conversation(c.id)
            self.chat_area._workdir = resolved
            self._update_header()
            self._refresh_drawer(force=True)
            self._refresh_project_tree()
            notify(self.root, f"已更新项目「{proj.name}」的工作目录至 {resolved}", kind="success")
            return True

    def _execute_queued_turn(self, conv_id: str, *, queue_id: str = "", steer: bool = False) -> bool:
        conv = self.store.get_conversation(conv_id)
        if conv is None:
            return False
        proj = self.store.get_project(conv.project_id)
        if proj is None:
            return False
        if not self._ensure_project_workdir(proj):
            return False
        item = (
            self.orchestrator.pop_queued_by_id(conv_id, queue_id)
            if queue_id
            else self.orchestrator.pop_next_queued(conv_id)
        )
        if item is None:
            return False
        active_members = self._get_active_members(proj)
        targets = [e for e in active_members if e.id in item.target_ids]
        if not targets:
            targets, _ = self.orchestrator.resolve_targets(
                item.text, proj, conv, active_members, prefer_running=steer
            )
        if not targets:
            return False
        self._commit_and_dispatch_user_message(
            proj, conv, item.text, item.attachments, targets,
            meta="" if steer else "排队续接",
            steer=steer,
            sender_meta=item.sender_meta,
            voice_mode=bool(getattr(item, "voice_mode", False)),
        )
        return True

    def _send_message(self) -> None:
        self._close_mention_popup()
        proj, conv = self._active_pair()
        if proj is None or conv is None:
            return
        text = self.input_text.get("1.0", "end").strip()
        attachments = list(self.pending_attachments)
        if not text and not attachments:
            return

        busy = self.orchestrator.is_conversation_busy(conv.id)
        active_members = self._get_active_members(proj)
        targets, _reason = self.orchestrator.resolve_targets(
            text, proj, conv, active_members, prefer_running=busy
        )

        # Validate project workdir BEFORE clearing user input when invoking AI employees!
        if targets and not self._ensure_project_workdir(proj):
            return

        self.input_text.delete("1.0", "end")
        self.pending_attachments.clear()
        self._sync_input_hint()
        self._sync_quick_mention_highlights()
        self._render_attachment_chips()

        if not targets:
            # First turn without @: save & display user message cleanly without invoking any model
            self._record_user_message_only(proj, conv, text, attachments)
            notify(self.root, "已记录消息（未 @ 员工不触发回复；随时可 @ 指定员工）。", kind="info", duration=2200)
            return

        if busy and self._busy_send_mode == "queue":
            self.orchestrator.enqueue_turn(conv.id, text, attachments, targets)
            notify(self.root, f"已加入排队，当前完成后将自动发给 {' / '.join(t.name for t in targets)}。", kind="info")
            self._update_composer_controls()
            return

        _msg_dict, action = self._commit_and_dispatch_user_message(
            proj, conv, text, attachments, targets,
            steer=busy,
        )
        if action == "live_steer":
            notify(self.root, f"已实时插入指令给 {' / '.join(t.name for t in targets)}（未中断会话）。", kind="success", duration=2000)
        elif action == "parallel":
            notify(self.root, f"已并行发送给 {' / '.join(t.name for t in targets)}（不影响当前运行）。", kind="info", duration=2000)

    def _retry_message(self, msg_id: str) -> None:
        proj, conv = self._active_pair()
        if proj is None or conv is None:
            return
        if not self._ensure_project_workdir(proj):
            return
        msgs = self.store.get_messages(conv.id)
        target_msg = next((m for m in msgs if m.id == msg_id), None)
        if target_msg is None:
            return
        emp = self.store.get_employee(target_msg.sender_id)
        if emp is None:
            return
        last_user = next((m for m in reversed(msgs) if m.sender_type == "user"), None)
        self.orchestrator.dispatch(
            project=proj,
            conversation=conv,
            user_text=last_user.content if last_user else "",
            attachments=last_user.attachments if last_user else [],
            active_members=self._get_active_members(proj),
            history_snapshot=msgs,
            settings=self.store.settings,
            explicit_targets=[emp],
        )
        self._update_composer_controls()

    def _stop_current_conversation(self) -> None:
        self.orchestrator.stop_conversation(self.active_conv_id)
        notify(self.root, "已请求停止当前对话正在运行的 AI 员工。", kind="info")

    # ------------------------------------------------------------------
    # Interactive Tool Approval & Mid-Turn Question Modal Queue (Desktop + Mobile Sync)
    # ------------------------------------------------------------------
    def _serialize_interaction_for_mobile(
        self,
        entry: _PendingInteraction,
        *,
        enrich_store: bool = True,
    ) -> dict[str, Any]:
        req = entry.req
        conv = None
        proj = None
        emp = None
        if enrich_store and threading.current_thread() is threading.main_thread():
            conv = self.store.get_conversation(entry.conv_id)
            proj = self.store.get_project(conv.project_id) if conv is not None else None
            emp = next((e for e in self.store.employees if e.name == req.employee_name), None)
            if emp is None:
                emp = next((e for e in self.store.employees if e.engine == req.engine), None)
        eng_meta = ENGINE_META.get(req.engine, ENGINE_META["custom"])
        av_uri = ""
        if emp is not None:
            av_uri = self._encode_avatar_data_uri(resolve_engine_avatar(emp.engine, emp.avatar_path))

        opts_out: list[dict[str, str]] = []
        if req.kind != "question":
            raw_opts = req.options or [
                {"id": "allow", "label": "允许本次", "kind": "allow", "description": ""},
                {"id": "allow_session", "label": "本会话允许", "kind": "allow_session", "description": ""},
                {"id": "deny", "label": "拒绝", "kind": "deny", "description": ""},
            ]
            for o in raw_opts:
                if isinstance(o, dict):
                    opts_out.append({
                        "id": str(o.get("id") or ""),
                        "label": str(o.get("label") or ""),
                        "kind": str(o.get("kind") or "deny"),
                        "description": str(o.get("description") or ""),
                    })

        qs_out: list[dict[str, Any]] = []
        if req.kind == "question":
            for q_idx, q in enumerate(req.questions or []):
                if not isinstance(q, dict):
                    continue
                q_id = str(q.get("id") or f"q_{q_idx}")
                header = str(q.get("header") or "").strip()
                q_text = str(q.get("question") or header or "请提供你的回答").strip()
                q_opts = [
                    {
                        "label": str(o.get("label") or "").strip(),
                        "description": str(o.get("description") or "").strip(),
                    }
                    for o in (q.get("options") or [])
                    if isinstance(o, dict) and str(o.get("label") or "").strip()
                ]
                multi = bool(q.get("multi_select") or q.get("multiSelect"))
                allow_other = bool(q.get("allow_other", True)) if q_opts else True
                is_secret = bool(q.get("is_secret") or q.get("isSecret"))
                qs_out.append({
                    "id": q_id,
                    "header": header,
                    "question": q_text,
                    "options": q_opts,
                    "multi_select": multi,
                    "allow_other": allow_other,
                    "is_secret": is_secret,
                })

        return {
            "id": entry.interaction_id,
            "request_id": req.request_id,
            "conversation_id": entry.conv_id,
            "conversation_title": conv.title if conv is not None else "",
            "project_id": proj.id if proj is not None else "",
            "project_name": proj.name if proj is not None else "",
            "kind": "question" if req.kind == "question" else "approval",
            "employee_id": emp.id if emp is not None else "",
            "employee_name": req.employee_name,
            "engine": req.engine,
            "engine_short": eng_meta.get("short", "AI"),
            "engine_color": emp.color if emp is not None else eng_meta.get("color", "#4F46E5"),
            "employee_initials": emp.initials if emp is not None else (req.employee_name[:2] or "AI"),
            "employee_avatar": av_uri,
            "title": req.title or ("需要你的回答" if req.kind == "question" else "请求执行权限"),
            "tool_name": req.tool_name or "",
            "summary": req.summary or "",
            "detail": req.detail or "",
            "options": opts_out,
            "questions": qs_out,
            "created_at": entry.created_at,
        }

    def _handle_engine_interaction(
        self,
        conv_id: str,
        req: InteractionRequest,
        cancel_token: CancelToken,
    ) -> InteractionResponse:
        """Called from engine worker threads; blocks until the user responds (desktop or mobile) or cancels."""
        done_ev = threading.Event()
        result_box: list[InteractionResponse | None] = [None]
        entry = _PendingInteraction(
            interaction_id=f"ix_{uuid.uuid4().hex[:12]}",
            conv_id=conv_id,
            req=req,
            cancel_token=cancel_token,
            done_ev=done_ev,
            result_box=result_box,
        )
        entry.serialized = self._serialize_interaction_for_mobile(entry, enrich_store=False)
        with self._interactions_lock:
            self._pending_interactions[entry.interaction_id] = entry

        def _on_cancel() -> None:
            self._resolve_interaction(
                entry.interaction_id,
                InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="已取消"),
                source="cancel",
            )

        cancel_token.register_closer(_on_cancel)
        try:
            if cancel_token.cancelled:
                _on_cancel()
                return result_box[0] or InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="已取消")
            self._ui_calls.put(lambda e=entry: self._enqueue_interaction(e))
            done_ev.wait()
            return result_box[0] or InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="已取消")
        finally:
            cancel_token.unregister_closer(_on_cancel)
            with self._interactions_lock:
                self._pending_interactions.pop(entry.interaction_id, None)

    def _enqueue_interaction(self, entry: _PendingInteraction) -> None:
        if entry.resolved or entry.cancel_token.cancelled or entry.done_ev.is_set() or not self.root.winfo_exists():
            self._resolve_interaction(
                entry.interaction_id,
                InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="已取消"),
                source="cancel",
            )
            return
        serialized = self._serialize_interaction_for_mobile(entry, enrich_store=True)
        with self._interactions_lock:
            if entry.resolved or entry.interaction_id not in self._pending_interactions:
                return
            entry.serialized = serialized
        self.remote_bridge.broadcast_event(
            "interaction_request",
            {"conversation_id": entry.conv_id, "interaction": serialized},
        )
        conv_ix = self.store.get_conversation(entry.conv_id)
        if conv_ix is not None:
            ix_title = f"{serialized.get('employee_name') or 'AI'} 等待你的确认"
            ix_body = f"{conv_ix.title} · {serialized.get('title') or serialized.get('subtitle') or '点击查看详情'}"
            self._maybe_show_desktop_notification(conv_ix, ix_title, ix_body)
        self._interaction_queue.append(entry)
        self._pump_interaction_queue()

    def _resolve_interaction(
        self,
        interaction_id: str,
        resp: InteractionResponse,
        *,
        source: str,
    ) -> tuple[bool, str]:
        with self._interactions_lock:
            entry = self._pending_interactions.pop(interaction_id, None)
            if entry is None:
                return False, self._resolved_interactions.get(interaction_id, "")
            if entry.resolved:
                return False, self._resolved_interactions.get(interaction_id, "")
            entry.resolved = True
            if entry.result_box[0] is None:
                entry.result_box[0] = resp
            self._resolved_interactions[interaction_id] = source
            while len(self._resolved_interactions) > 128:
                self._resolved_interactions.popitem(last=False)

        entry.done_ev.set()
        self.remote_bridge.broadcast_event(
            "interaction_resolved",
            {
                "interaction_id": interaction_id,
                "conversation_id": entry.conv_id,
                "source": source,
                "cancelled": bool(resp.cancelled),
            },
        )
        if source != "desktop":
            self._ui_calls.put(lambda iid=interaction_id: self._dismiss_desktop_interaction(iid))
        return True, source

    def _dismiss_desktop_interaction(self, interaction_id: str) -> None:
        self._interaction_queue = [
            item for item in self._interaction_queue if item.interaction_id != interaction_id
        ]
        if self._active_interaction is not None and self._active_interaction.interaction_id == interaction_id:
            active = self._active_interaction
            self._active_interaction = None
            dlg = active.dlg
            active.dlg = None
            if dlg is not None:
                try:
                    if hasattr(dlg, "_resolved"):
                        setattr(dlg, "_resolved", True)
                    if dlg.winfo_exists():
                        dlg.close()  # type: ignore[attr-defined]
                except Exception:
                    pass
            if self.root.winfo_exists():
                self.root.after(20, self._pump_interaction_queue)

    def _pump_interaction_queue(self) -> None:
        if not self.root.winfo_exists() or self._active_interaction is not None:
            return
        while self._interaction_queue:
            entry = self._interaction_queue.pop(0)
            if entry.resolved or entry.cancel_token.cancelled or entry.done_ev.is_set():
                if not entry.done_ev.is_set():
                    self._resolve_interaction(
                        entry.interaction_id,
                        InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="已取消"),
                        source="cancel",
                    )
                continue

            req = entry.req
            try:
                if self.root.state() == "iconic":
                    self.root.deiconify()
                if self.root.state() != "withdrawn":
                    self.root.lift()
            except Exception:
                pass

            # If desktop window is hidden/locked/not viewable (e.g. remote phone use while PC is locked),
            # keep the interaction LIVE for mobile without spawning a doomed Tk Modal; retry desktop show later.
            try:
                self.root.update_idletasks()
                host_viewable = self.root.state() != "withdrawn" and bool(self.root.winfo_viewable())
            except Exception:
                host_viewable = False
            if not host_viewable:
                self._interaction_queue.insert(0, entry)
                self.root.after(400, self._pump_interaction_queue)
                return

            def _on_resolve(
                payload: dict,
                ent_ref: _PendingInteraction = entry,
            ) -> None:
                resp = InteractionResponse(
                    cancelled=bool(payload.get("cancelled", False)),
                    option_id=str(payload.get("option_id") or ""),
                    kind=str(payload.get("kind") or ""),
                    label=str(payload.get("label") or ""),
                    answers=dict(payload.get("answers") or {}),
                    by_question=dict(payload.get("by_question") or {}),
                )
                if self._active_interaction is ent_ref:
                    self._active_interaction = None
                ent_ref.dlg = None
                self._resolve_interaction(ent_ref.interaction_id, resp, source="desktop")
                if self.root.winfo_exists():
                    self.root.after(20, self._pump_interaction_queue)

            if req.kind == "question":
                dlg: tk.Misc = UserQuestionDialog(
                    self.root,
                    employee_name=req.employee_name,
                    engine=req.engine,
                    title=req.title or "需要你的回答",
                    questions=req.questions,
                    on_resolve=_on_resolve,
                )
            else:
                dlg = ToolApprovalDialog(
                    self.root,
                    employee_name=req.employee_name,
                    engine=req.engine,
                    title=req.title or "请求执行权限",
                    tool_name=req.tool_name,
                    summary=req.summary,
                    detail=req.detail,
                    options=req.options or None,
                    on_resolve=_on_resolve,
                )
            entry.dlg = dlg
            self._active_interaction = entry
            return

    def _close_all_interactions(self) -> None:
        with self._interactions_lock:
            pending_ids = list(self._pending_interactions.keys())
        for iid in pending_ids:
            self._resolve_interaction(
                iid,
                InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="已取消"),
                source="cancel",
            )
        self._interaction_queue.clear()
        if self._active_interaction is not None:
            active = self._active_interaction
            self._active_interaction = None
            dlg = active.dlg
            active.dlg = None
            if dlg is not None:
                try:
                    if hasattr(dlg, "_resolved"):
                        setattr(dlg, "_resolved", True)
                    if dlg.winfo_exists():
                        dlg.close()  # type: ignore[attr-defined]
                except Exception:
                    pass

    def _remote_get_pending_interactions(self, conv_id: str = "") -> list[dict[str, Any]]:
        cid = (conv_id or "").strip()
        with self._interactions_lock:
            items = [
                dict(e.serialized)
                for e in self._pending_interactions.values()
                if not e.resolved and not e.cancel_token.cancelled and (not cid or e.conv_id == cid)
            ]
        return items

    def _remote_respond_interaction(
        self,
        interaction_id: str,
        payload: dict[str, Any],
        dev: TrustedDevice,
    ) -> dict[str, Any]:
        iid = (interaction_id or "").strip()
        if not iid:
            return {"ok": False, "error": "缺少交互 ID", "code": "BAD_REQUEST"}
        with self._interactions_lock:
            entry = self._pending_interactions.get(iid)
            if entry is None:
                prev_src = self._resolved_interactions.get(iid)
                if prev_src:
                    return {"ok": True, "already_resolved": True, "resolved_by": prev_src}
                return {"ok": False, "error": "该确认弹窗已结束或不存在", "code": "NOT_FOUND"}
            req = entry.req

        cancelled = bool(payload.get("cancelled", False))
        if req.kind == "question":
            if cancelled:
                resp = InteractionResponse(
                    cancelled=True,
                    option_id="deny",
                    kind="deny",
                    label="已取消",
                    answers={},
                    by_question={},
                )
            else:
                raw_answers = payload.get("answers") if isinstance(payload.get("answers"), dict) else {}
                raw_by_q = payload.get("by_question") if isinstance(payload.get("by_question"), dict) else {}
                answers_by_id: dict[str, list[str]] = {}
                answers_by_q: dict[str, str] = {}
                for q_idx, q in enumerate(req.questions or []):
                    if not isinstance(q, dict):
                        continue
                    q_id = str(q.get("id") or f"q_{q_idx}")
                    header = str(q.get("header") or "").strip()
                    q_text = str(q.get("question") or header or "请提供你的回答").strip()
                    val_raw = raw_answers.get(q_id)
                    if isinstance(val_raw, list):
                        vals = [str(v).strip() for v in val_raw if str(v).strip()]
                    elif isinstance(val_raw, str) and val_raw.strip():
                        vals = [val_raw.strip()]
                    else:
                        bq = str(raw_by_q.get(q_text) or "").strip()
                        vals = [bq] if bq else []
                    answers_by_id[q_id] = vals
                    answers_by_q[q_text] = ", ".join(vals)
                if not answers_by_id and raw_answers:
                    for k, v in raw_answers.items():
                        vals = (
                            [str(x).strip() for x in v if str(x).strip()]
                            if isinstance(v, list)
                            else ([str(v).strip()] if str(v).strip() else [])
                        )
                        answers_by_id[str(k)] = vals
                if not answers_by_q and raw_by_q:
                    for k, v in raw_by_q.items():
                        answers_by_q[str(k)] = str(v).strip()
                if all(not v for v in answers_by_id.values()) and all(not v for v in answers_by_q.values()):
                    return {"ok": False, "error": "请至少选择或填写一项回答"}
                resp = InteractionResponse(
                    cancelled=False,
                    answers=answers_by_id,
                    by_question=answers_by_q,
                )
        else:
            raw_opts = list(req.options or [
                {"id": "allow", "label": "允许本次", "kind": "allow", "description": ""},
                {"id": "allow_session", "label": "本会话允许", "kind": "allow_session", "description": ""},
                {"id": "deny", "label": "拒绝", "kind": "deny", "description": ""},
            ])
            if cancelled:
                deny_opt = next((o for o in raw_opts if isinstance(o, dict) and o.get("kind") == "deny"), None)
                resp = InteractionResponse(
                    cancelled=True,
                    option_id=str(deny_opt.get("id") if deny_opt else "deny"),
                    kind="deny",
                    label=str(deny_opt.get("label") if deny_opt else "拒绝"),
                )
            else:
                opt_id = str(payload.get("option_id") or "").strip()
                matched = next((o for o in raw_opts if isinstance(o, dict) and str(o.get("id") or "") == opt_id), None)
                if matched is not None:
                    resp = InteractionResponse(
                        cancelled=False,
                        option_id=str(matched.get("id") or ""),
                        kind=str(matched.get("kind") or "deny"),
                        label=str(matched.get("label") or ""),
                    )
                else:
                    resp = InteractionResponse(
                        cancelled=False,
                        option_id=opt_id or "deny",
                        kind=str(payload.get("kind") or "deny"),
                        label=str(payload.get("label") or ""),
                    )

        did_resolve, resolved_by = self._resolve_interaction(iid, resp, source=f"mobile:{dev.device_id}")
        return {
            "ok": True,
            "already_resolved": not did_resolve,
            "resolved_by": resolved_by,
        }

    # ------------------------------------------------------------------
    # Orchestrator UI Event Loop
    # ------------------------------------------------------------------
    def _poll_events(self) -> None:
        self._poll_job = None
        if self._quitting or not self.root.winfo_exists():
            return
        try:
            for _ in range(40):
                cb = self._ui_calls.get_nowait()
                try:
                    cb()
                except Exception:
                    pass
        except queue.Empty:
            pass
        if self._quitting or not self.root.winfo_exists():
            return
        try:
            for _ in range(60):
                ev = self.events.get_nowait()
                self._handle_ui_event(ev)
        except queue.Empty:
            pass
        if self._quitting or not self.root.winfo_exists():
            return
        if self._stream_dirty and self._stream_flush_job is None:
            self._stream_flush_job = self.root.after(75, self._flush_stream_updates)
        interval = 15 if self.remote_bridge.running else 35
        self._poll_job = self.root.after(interval, self._poll_events)

    def _handle_ui_event(self, ev: UIEvent) -> None:
        conv = self.store.get_conversation(ev.conversation_id)
        if conv is None:
            return
        proj = self.store.get_project(conv.project_id)
        msgs = self.store.get_messages(conv.id)

        if ev.kind == "message_start":
            msg: ChatMessage = ev.payload["message"]
            self.store.append_message(msg)
            running_ids = self.orchestrator.get_running_employee_ids(conv.id)
            running_names = [
                e.name for eid in running_ids
                if (e := self.store.get_employee(eid)) is not None
            ]
            self.remote_bridge.broadcast_event(
                "message_start",
                {
                    "conversation_id": conv.id,
                    "conv_title": conv.title,
                    "project_name": proj.name if proj else "",
                    "message": self._serialize_message_for_mobile(msg, proj),
                    "running_employee_ids": running_ids,
                    "running_employee_names": running_names,
                    "status_text": self._conv_status.get(conv.id, ""),
                },
            )
            if conv.id == self.active_conv_id and self.active_page == "chats":
                emp_map = {e.id: e for e in self.store.employees}
                self.chat_area.add_message(
                    msg,
                    emp_map,
                    workdir=proj.workdir if proj else self.store.settings.default_workdir,
                    extra_workdirs=proj.extra_workdirs if proj else [],
                    user_avatar_path=self.store.settings.user_avatar_path,
                )
            self._refresh_project_tree()
            self._update_composer_controls()

        elif ev.kind == "message_delta":
            mid = ev.payload["message_id"]
            delta = ev.payload["delta"]
            msg = next((m for m in reversed(msgs) if m.id == mid), None)
            if msg is not None:
                msg.content += delta
                self.remote_bridge.broadcast_event(
                    "message_delta",
                    {"conversation_id": conv.id, "message_id": mid, "delta": delta},
                )
                if conv.id == self.active_conv_id:
                    self._stream_dirty.add(mid)

        elif ev.kind == "message_tool":
            mid = ev.payload["message_id"]
            tool = ev.payload["tool"]
            msg = next((m for m in reversed(msgs) if m.id == mid), None)
            if msg is not None:
                if not msg.tool_events or msg.tool_events[-1] != tool:
                    msg.tool_events.append(tool)
                self.remote_bridge.broadcast_event(
                    "message_tool",
                    {"conversation_id": conv.id, "message_id": mid, "tool": tool, "count": len(msg.tool_events)},
                )
                if conv.id == self.active_conv_id:
                    self._stream_dirty.add(mid)

        elif ev.kind == "message_timeline":
            mid = ev.payload["message_id"]
            tl_ev = ev.payload.get("event")
            msg = next((m for m in reversed(msgs) if m.id == mid), None)
            if msg is not None and isinstance(tl_ev, dict):
                if apply_timeline_event(msg.timeline, tl_ev):
                    if tl_ev.get("status") == "done":
                        step = next((s for s in reversed(msg.timeline) if s.get("id") == tl_ev.get("id")), None)
                        if step and read_image_path(step):
                            self.remote_bridge.index_read_image(conv.id, step)
                    self.remote_bridge.broadcast_event(
                        "message_timeline",
                        {"conversation_id": conv.id, "message_id": mid, "event": dict(tl_ev)},
                    )
                    if conv.id == self.active_conv_id:
                        self._stream_dirty.add(mid)

        elif ev.kind == "status":
            status_txt = ev.payload.get("text", "")
            self._conv_status[conv.id] = status_txt
            self.remote_bridge.broadcast_event(
                "conv_status",
                {
                    "conversation_id": conv.id,
                    "status_text": status_txt,
                    "busy": self.orchestrator.is_conversation_busy(conv.id),
                },
            )
            if conv.id == self.active_conv_id:
                self.conv_status_var.set(status_txt)
            self._refresh_project_tree()

        elif ev.kind == "message_done":
            mid = ev.payload["message_id"]
            msg = next((m for m in reversed(msgs) if m.id == mid), None)
            msg_seq = 0
            msg_content = str(ev.payload.get("content") or "").strip()
            msg_status = ev.payload.get("status")
            is_real_agent_done = (
                msg is not None
                and msg.sender_type == "agent"
                and msg_status in ("done", "error")
                and msg_content not in ("", "（无回复内容）", "（已停止生成）", "（已在处理中途接收实时插话）", "No response requested.")
            )
            if msg is not None:
                msg.content = ev.payload["content"]
                msg.status = msg_status
                msg.meta = ev.payload.get("meta", "")
                msg.simulated = bool(ev.payload.get("simulated", False))
                if isinstance(ev.payload.get("timeline"), list):
                    msg.timeline = [dict(x) for x in ev.payload["timeline"] if isinstance(x, dict)]
                self.store.update_message_row(msg)
                msg_seq = self.store.get_message_seq(msg.id)
                if is_real_agent_done and not self._is_pc_viewing_conv(conv.id):
                    conv.unread = int(conv.unread or 0) + 1
                    self.store.update_conversation(conv)
                running_ids = self.orchestrator.get_running_employee_ids(conv.id)
                running_names = [
                    e.name for eid in running_ids
                    if (e := self.store.get_employee(eid)) is not None
                ]
                msg_ser = self._serialize_message_for_mobile(msg, proj)
                if msg_seq > 0:
                    msg_ser["seq"] = msg_seq
                summary_txt = self._clean_notification_preview(msg.content)
                self.remote_bridge.broadcast_event(
                    "message_done",
                    {
                        "conversation_id": conv.id,
                        "conv_title": conv.title,
                        "project_name": proj.name if proj else "",
                        "seq": msg_seq,
                        "unread": int(conv.unread or 0),
                        "summary": summary_txt,
                        "message": msg_ser,
                        "running_employee_ids": running_ids,
                        "running_employee_names": running_names,
                    },
                )
            sess_id = ev.payload.get("session_id")
            ev_epoch = ev.payload.get("session_epoch")
            synced_msg_id = str(ev.payload.get("synced_msg_id") or "")
            emp_id = ev.payload.get("employee_id")
            epoch_valid = ev_epoch is None or ev_epoch == self.orchestrator.get_session_epoch(conv.id)
            if sess_id and emp_id and epoch_valid:
                # Retain CLI session_id even on timeout/stop so next turn resumes seamlessly
                cursor_to_save = (
                    synced_msg_id
                    if (
                        msg_status == "done"
                        and synced_msg_id
                        and msg_content
                        and msg_content not in ("（无回复内容）", "（已在处理中途接收实时插话）", "No response requested.")
                    )
                    else conv.session_cursors.get(emp_id, "")
                )
                self.store.set_session_id(conv.id, emp_id, sess_id, last_seen_msg_id=cursor_to_save)
            if emp_id:
                conv.last_employee_id = emp_id
                self.store.update_conversation(conv, touch=True)
            running_ids = self.orchestrator.get_running_employee_ids(conv.id)
            running_names = [
                e.name for eid in running_ids
                if (e := self.store.get_employee(eid)) is not None
            ]
            if running_names:
                self._conv_status[conv.id] = f"{' / '.join(running_names)} 正在输入…"
                if conv.id == self.active_conv_id:
                    self.conv_status_var.set(self._conv_status[conv.id])
            if conv.id == self.active_conv_id and msg is not None:
                self._stream_dirty.discard(mid)
                self.chat_area.update_message(msg)
            if is_real_agent_done and msg is not None:
                emp_label = msg.sender_name or "AI 员工"
                n_title = f"{emp_label} 回复出错 · {conv.title}" if msg.status == "error" else f"{emp_label} 回复完成 · {conv.title}"
                n_body = self._clean_notification_preview(msg.content) or "点击查看最新回复"
                self._maybe_show_desktop_notification(conv, n_title, n_body)
            self._refresh_project_tree()
            if conv.id == self.active_conv_id:
                self._update_composer_controls()

        elif ev.kind == "queue_updated":
            queued = ev.payload.get("queued") or []
            self.remote_bridge.broadcast_event(
                "queue_updated",
                {"conversation_id": conv.id, "queued": queued},
            )
            if conv.id == self.active_conv_id:
                self._render_queue_strip()

        elif ev.kind == "dequeue_next":
            if not self._execute_queued_turn(conv.id, steer=False):
                self._conv_status.pop(conv.id, None)
                self.remote_bridge.broadcast_event("batch_done", {"conversation_id": conv.id})
                if conv.id == self.active_conv_id:
                    self.conv_status_var.set("")
                    self._update_composer_controls()
                self._refresh_project_tree()

        elif ev.kind == "batch_done":
            self._conv_status.pop(conv.id, None)
            self.remote_bridge.broadcast_event("batch_done", {"conversation_id": conv.id})
            if conv.id == self.active_conv_id:
                self.conv_status_var.set("")
                self._update_composer_controls()
            self._refresh_project_tree()

    def _flush_stream_updates(self) -> None:
        self._stream_flush_job = None
        if not self._stream_dirty:
            return
        dirty = list(self._stream_dirty)
        self._stream_dirty.clear()
        msgs = self.store.get_messages(self.active_conv_id)
        by_id = {m.id: m for m in msgs[-30:]}
        for mid in dirty:
            m = by_id.get(mid)
            if m is not None:
                self.chat_area.update_message(m)

    # ------------------------------------------------------------------
    # Project & Conversation Actions
    # ------------------------------------------------------------------
    def _set_drawer_visible(self, visible: bool, *, from_user: bool = True) -> None:
        if from_user:
            self._drawer_user_pref = visible
        if visible == self.drawer_open:
            return
        self.drawer_open = visible
        if self.drawer_open:
            self.drawer_div.pack(side="left", fill="y")
            self.drawer.pack(side="left", fill="y")
            self._refresh_drawer()
        else:
            self.drawer.pack_forget()
            self.drawer_div.pack_forget()

    def _toggle_drawer(self) -> None:
        self._set_drawer_visible(not self.drawer_open, from_user=True)
        self._force_clean_redraw()

    def _sync_project_bindings_bg(self) -> None:
        """Auto-match existing projects with native Codex / Antigravity / Claude projects in background."""
        pairs = [(p.id, p.workdir) for p in list(self.store.projects) if p.workdir]
        updates: list[tuple[str, dict[str, str]]] = []
        for pid, wd in pairs:
            try:
                found = detect_project_bindings(wd)
                if found:
                    updates.append((pid, found))
            except Exception:
                continue
        if not updates:
            return

        def _apply() -> None:
            changed = False
            for pid, found in updates:
                proj = self.store.get_project(pid)
                if proj is None:
                    continue
                merged = dict(proj.external_bindings or {})
                for k, v in found.items():
                    if v and merged.get(k) != v:
                        merged[k] = v
                        changed = True
                if merged != (proj.external_bindings or {}):
                    proj.external_bindings = merged
                    self.store.update_project(proj)
            if changed and self.drawer_open:
                self._refresh_drawer()

        self._ui_calls.put(_apply)

    def _refresh_single_project_binding(self, project_id: str) -> None:
        proj = self.store.get_project(project_id)
        if proj is None or not proj.workdir:
            return
        wd = proj.workdir

        def _worker() -> None:
            found = detect_project_bindings(wd)

            def _done() -> None:
                p = self.store.get_project(project_id)
                if p is None:
                    return
                p.external_bindings = dict(found)
                self.store.update_project(p)
                if self.drawer_open:
                    self._refresh_drawer()
                cnt = len(found)
                notify(
                    self.root,
                    f"已匹配 {cnt} 个本机原生项目绑定" if cnt else "未在本机记录中找到同目录原生项目（发送时仍按工作目录联动）",
                    kind="success" if cnt else "info",
                )

            self._ui_calls.put(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _open_external_sessions_dialog(self) -> None:
        picked = ExternalSessionsDialog(self.root).show_result()
        if not picked or not isinstance(picked, dict):
            return
        res = self._open_or_import_external_conversation(picked)
        if res.get("ok") and res.get("conversation_id"):
            self._select_conversation(res["conversation_id"], force=True)
            reused = res.get("reused")
            cnt = res.get("imported_count", 0)
            tip = "已跳转到已接入的本机对话。" if reused else f"已接入本机对话（导入 {cnt} 条历史），可直接继续发送消息。"
            notify(self.root, tip, kind="success")
        else:
            notify(self.root, res.get("error") or "接入本机对话失败", kind="error")

    def _open_or_import_external_conversation(self, payload: dict) -> dict:
        """Import (or reopen) a local Codex / Antigravity / Claude App/CLI conversation cleanly on UI thread."""
        source = str(payload.get("source") or "").strip().lower()
        external_id = str(payload.get("external_id") or "").strip()
        engine = str(payload.get("engine") or "").strip().lower()
        if not engine:
            if source.startswith("codex"):
                engine = "codex"
            elif source.startswith("claude"):
                engine = "claude"
            elif source.startswith("antigravity"):
                engine = "antigravity"
        if not external_id or engine not in ("codex", "claude", "antigravity"):
            return {"ok": False, "error": "缺少有效的外部对话标识"}

        emp_map = {"codex": "emp_codex", "claude": "emp_claude", "antigravity": "emp_agy"}
        bound_emp_id = emp_map[engine]
        emp = self.store.get_employee(bound_emp_id)
        emp_name = emp.name if emp else engine.title()
        source_label = str(payload.get("source_label") or source or engine).strip()

        existing = self.store.find_conversation_by_external(external_id, source) or self.store.find_conversation_by_external(external_id)
        if existing is not None:
            changed = False
            if not existing.bound_employee_id:
                existing.bound_employee_id = bound_emp_id
                changed = True
            if not existing.external_id:
                existing.external_id = external_id
                existing.external_source = source
                changed = True
            if changed:
                self.store.update_conversation(existing)
            if bound_emp_id not in existing.sessions:
                msgs = self.store.get_messages(existing.id)
                last_mid = msgs[-1].id if msgs else ""
                self.store.set_session_id(existing.id, bound_emp_id, external_id, last_seen_msg_id=last_mid)
            return {
                "ok": True,
                "conversation_id": existing.id,
                "project_id": existing.project_id,
                "reused": True,
                "imported_count": 0,
            }

        raw_wd = str(payload.get("workdir") or "").strip()
        workdir = raw_wd if (raw_wd and Path(raw_wd).is_dir()) else self.store.settings.default_workdir
        extra_dirs = [str(d) for d in (payload.get("extra_workdirs") or []) if d and Path(str(d)).is_dir()]
        proj = self.store.find_project_by_workdir(workdir)
        native_pid = str(payload.get("project_id") or "").strip()
        if proj is None:
            proj_name = str(payload.get("project_name") or "").strip() or (Path(workdir).name if workdir else "外部项目")
            bindings = detect_project_bindings(workdir)
            if native_pid and engine not in bindings:
                bindings[engine] = native_pid
            proj = self.store.create_project(
                name=proj_name,
                workdir=workdir,
                extra_workdirs=extra_dirs,
                default_target="sticky_last",
                external_bindings=bindings,
            )
        elif native_pid and not (proj.external_bindings or {}).get(engine):
            proj.external_bindings = dict(proj.external_bindings or {})
            proj.external_bindings[engine] = native_pid
            self.store.update_project(proj)

        title = str(payload.get("title") or "").strip() or f"{source_label} 对话"
        conv = self.store.create_conversation(
            proj.id,
            title[:40],
            bound_employee_id=bound_emp_id,
            external_source=source,
            external_id=external_id,
        )

        raw_msgs = load_external_messages(source, external_id, workdir=workdir, limit=60)
        resume_note = "原生续聊已绑定" if payload.get("native_resumable", True) else "已导入历史上下文续聊"
        banner = ChatMessage(
            id=new_id("msg"),
            conversation_id=conv.id,
            sender_type="system",
            sender_id="system",
            sender_name="系统",
            content=f"已接入本机 {source_label} 对话（{resume_note}）· 直接发消息将由 {emp_name} 继续，仍可 @ 其他员工协作",
            timestamp=now_iso(),
        )
        self.store.append_message(banner)

        last_imported_id = ""
        for item in raw_msgs:
            st = item.get("sender_type")
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            ts = item.get("timestamp") or now_iso()
            cm = ChatMessage(
                id=new_id("msg"),
                conversation_id=conv.id,
                sender_type="user" if st == "user" else "agent",
                sender_id="user" if st == "user" else bound_emp_id,
                sender_name=self.store.settings.user_name if st == "user" else emp_name,
                engine="" if st == "user" else engine,
                content=content,
                timestamp=ts,
                status="done",
                meta=source_label if st != "user" else "",
            )
            self.store.append_message(cm)
            last_imported_id = cm.id

        # Pre-bind the native CLI session ID so the next turn resumes natively (with automatic full-history fallback)
        if source != "antigravity_app":
            self.store.set_session_id(conv.id, bound_emp_id, external_id, last_seen_msg_id=last_imported_id)

        self._refresh_project_tree()
        self.remote_bridge.broadcast_event(
            "conversation_created",
            {"project_id": proj.id, "conversation_id": conv.id},
        )
        return {
            "ok": True,
            "conversation_id": conv.id,
            "project_id": proj.id,
            "reused": False,
            "imported_count": len(raw_msgs),
        }

    def _open_new_project_dialog(self) -> None:
        res = NewProjectDialog(self.root).show_result()
        if not res:
            return
        proj = self.store.create_project(
            name=res["name"],
            workdir=res["workdir"],
            extra_workdirs=res.get("extra_workdirs") or [],
            default_target="sticky_last",
            external_bindings=detect_project_bindings(res["workdir"]),
        )
        conv = self.store.create_conversation(proj.id, "新对话")
        dirs_txt = " ; ".join(proj.all_workdirs)
        self.store.append_message(
            ChatMessage(
                id=new_id("msg"),
                conversation_id=conv.id,
                sender_type="system",
                sender_id="system",
                sender_name="系统",
                content=f"已创建项目「{proj.name}」· 文件夹: {dirs_txt}",
                timestamp=now_iso(),
            )
        )
        self._select_conversation(conv.id, force=True)
        self.remote_bridge.broadcast_event(
            "conversation_created",
            {"project_id": proj.id, "conversation_id": conv.id},
        )
        notify(self.root, f"已创建项目「{proj.name}」。", kind="success")

    def _add_extra_folder_to_current_project(self) -> None:
        proj, _ = self._active_pair()
        if proj is None:
            return
        chosen = filedialog.askdirectory(title="为当前项目添加更多文件夹", initialdir=proj.workdir)
        if not chosen:
            return
        resolved = str(Path(chosen).resolve())
        if Path(resolved) == get_app_dir().resolve():
            notify(self.root, "不建议直接选择本软件程序根目录。", kind="warning")
            return
        if resolved in proj.all_workdirs:
            notify(self.root, "该文件夹已在当前项目中。", kind="info")
            return
        proj.extra_workdirs.append(resolved)
        self.store.update_project(proj, touch=True)
        self._update_header()
        self._refresh_drawer()
        self._refresh_project_tree()
        notify(self.root, f"已添加文件夹：{Path(resolved).name}", kind="success")

    def _remove_extra_folder_from_current_project(self, path: str) -> None:
        proj, _ = self._active_pair()
        if proj is None:
            return
        if path in proj.extra_workdirs:
            proj.extra_workdirs.remove(path)
            self.store.update_project(proj, touch=True)
            self._update_header()
            self._refresh_drawer()
            self._refresh_project_tree()

    def _toggle_project_collapse(self, project_id: str) -> None:
        proj = self.store.get_project(project_id)
        if proj is None:
            return
        proj.collapsed = not proj.collapsed
        self.store.update_project(proj)
        self._refresh_project_tree()

    def _create_conversation_in_project(self, project_id: str) -> None:
        proj = self.store.get_project(project_id)
        if proj is None:
            return
        conv = self.store.create_conversation(proj.id, "新对话")
        self.store.append_message(
            ChatMessage(
                id=new_id("msg"),
                conversation_id=conv.id,
                sender_type="system",
                sender_id="system",
                sender_name="系统",
                content=f"已在「{proj.name}」开启新对话 · 首次请 @ 指定员工，后续不 @ 自动延续上次员工",
                timestamp=now_iso(),
            )
        )
        self._select_conversation(conv.id, force=True)
        self.remote_bridge.broadcast_event(
            "conversation_created",
            {"project_id": proj.id, "conversation_id": conv.id},
        )
        self.input_text.focus_set()

    def _new_conversation_in_current_project(self) -> None:
        proj, _ = self._active_pair()
        if proj is not None:
            self._create_conversation_in_project(proj.id)

    def _on_project_action(self, project_id: str, action: str) -> None:
        proj = self.store.get_project(project_id)
        if proj is None:
            return
        if action == "open_dir":
            if not (proj.workdir and os.path.isdir(proj.workdir)):
                self._ensure_project_workdir(proj)
            elif not open_path_default(proj.workdir):
                notify(self.root, f"目录无法打开：{proj.workdir}", kind="warning")
        elif action == "add_dir":
            chosen = filedialog.askdirectory(title="为项目添加更多文件夹", initialdir=proj.workdir)
            if not chosen:
                return
            resolved = str(Path(chosen).resolve())
            if Path(resolved) == get_app_dir().resolve():
                notify(self.root, "不建议直接选择本软件程序根目录。", kind="warning")
                return
            if resolved in proj.all_workdirs:
                notify(self.root, "该文件夹已在当前项目中。", kind="info")
                return
            proj.extra_workdirs.append(resolved)
            self.store.update_project(proj, touch=True)
            self._update_header()
            self._refresh_drawer()
            self._refresh_project_tree()
            notify(self.root, f"已添加文件夹：{Path(resolved).name}", kind="success")
        elif action == "change_dir":
            chosen = filedialog.askdirectory(title="更换项目主文件夹", initialdir=proj.workdir)
            if not chosen:
                return
            if Path(chosen).resolve() == get_app_dir().resolve():
                notify(self.root, "不建议将项目工作目录设为软件自身根目录。", kind="warning")
                return
            resolved = str(Path(chosen).resolve())
            if resolved in proj.extra_workdirs:
                proj.extra_workdirs.remove(resolved)
            proj.workdir = resolved
            proj.external_bindings = detect_project_bindings(resolved)
            self.store.update_project(proj, touch=True)
            for c in self.store.get_project_conversations(proj.id):
                self.orchestrator.bump_session_epoch(c.id)
                self.orchestrator.stop_conversation(c.id)
            self._update_header()
            self._refresh_drawer()
            self._refresh_project_tree()
            notify(self.root, f"已更新项目主目录至 {proj.workdir}", kind="success")
        elif action == "toggle_pin":
            proj.pinned = not proj.pinned
            self.store.update_project(proj)
            self._refresh_project_tree()
        elif action == "rename":
            new_name = Dialogs.ask_string(self.root, "输入新的项目名称", title="重命名项目", initial=proj.name, required=True)
            if new_name:
                proj.name = new_name.strip()
                self.store.update_project(proj)
                self._update_header()
                self._refresh_project_tree()
        elif action == "delete":
            if len(self.store.projects) <= 1:
                notify(self.root, "至少需要保留一个项目。", kind="warning")
                return
            if Dialogs.confirm(
                self.root,
                f"确定从列表移除项目「{proj.name}」及其数据库对话记录吗？\n（本地磁盘中的文件夹与文件不会被删除）",
                title="移除项目",
                danger=True,
            ):
                for c in self.store.get_project_conversations(proj.id):
                    self.orchestrator.stop_conversation(c.id)
                self.store.delete_project(proj.id)
                if self.store.get_conversation(self.active_conv_id) is None:
                    self._select_conversation(self._pick_initial_conversation_id(), force=True)
                else:
                    self._refresh_project_tree()

    def _on_conversation_action(self, conv_id: str, action: str) -> None:
        conv = self.store.get_conversation(conv_id)
        if conv is None:
            return
        if action == "toggle_pin":
            conv.pinned = not conv.pinned
            self.store.update_conversation(conv)
            self._refresh_project_tree()
        elif action == "rename":
            new_title = Dialogs.ask_string(self.root, "输入新的对话标题", title="重命名对话", initial=conv.title, required=True)
            if new_title:
                conv.title = new_title.strip()
                self.store.update_conversation(conv)
                self._update_header()
                self._refresh_project_tree()
        elif action == "delete":
            if len(self.store.conversations) <= 1:
                notify(self.root, "至少需要保留一条对话。", kind="warning")
                return
            if Dialogs.confirm(self.root, f"确定删除对话「{conv.title}」吗？", title="删除对话", danger=True):
                self.orchestrator.bump_session_epoch(conv.id)
                self.orchestrator.stop_conversation(conv.id)
                self._draft_attachments.pop(conv.id, None)
                pid = conv.project_id
                self.store.delete_conversation(conv.id)
                if conv.id == self.active_conv_id:
                    self.pending_attachments.clear()
                    rem = self.store.get_project_conversations(pid)
                    nxt = rem[0].id if rem else self._pick_initial_conversation_id()
                    self._select_conversation(nxt, force=True)
                else:
                    self._refresh_project_tree()

    def _open_current_project_dir(self) -> None:
        proj, _ = self._active_pair()
        if proj is not None:
            self._on_project_action(proj.id, "open_dir")

    def _change_current_project_dir(self) -> None:
        proj, _ = self._active_pair()
        if proj is not None:
            self._on_project_action(proj.id, "change_dir")

    def _toggle_project_dispatch_mode(self) -> None:
        proj, _ = self._active_pair()
        if proj is None:
            return
        proj.dispatch_mode = "parallel" if proj.dispatch_mode == "sequential" else "sequential"
        self.store.update_project(proj)
        self._update_composer_controls()
        self._refresh_drawer()
        label = "并行并发" if proj.dispatch_mode == "parallel" else "顺序接力"
        notify(self.root, f"本项目已切换为「{label}」模式。", kind="info", duration=1800)

    def _toggle_project_auto_relay(self) -> None:
        proj, _ = self._active_pair()
        if proj is None:
            return
        proj.auto_relay = not proj.auto_relay
        self.store.update_project(proj)
        self._update_composer_controls()
        self._refresh_drawer()
        state = f"已开启（最多 {proj.max_relay_rounds} 轮）" if proj.auto_relay else "已关闭"
        notify(self.root, f"本项目 AI 员工自动互 @ 接力{state}。", kind="info", duration=1800)

    def _set_project_field(self, field_name: str, value) -> None:
        proj, _ = self._active_pair()
        if proj is None:
            return
        setattr(proj, field_name, value)
        self.store.update_project(proj)
        self._update_composer_controls()

    def _toggle_project_member_mute(self, emp_id: str, mute: bool) -> None:
        proj, _ = self._active_pair()
        if proj is None:
            return
        if mute and emp_id not in proj.muted_members:
            proj.muted_members.append(emp_id)
        elif not mute and emp_id in proj.muted_members:
            proj.muted_members.remove(emp_id)
        self.store.update_project(proj)
        self._refresh_quick_mention_bar()
        self._update_composer_controls()
        self._refresh_drawer()

    # ------------------------------------------------------------------
    # Employees & Engine Inline Config Actions
    # ------------------------------------------------------------------
    def _render_emp_effort_dropdown(self, emp: Employee, host: ttk.Frame) -> None:
        if not host.winfo_exists():
            return
        for child in host.winfo_children():
            child.destroy()
        eng = emp.engine
        det = self.detections.get(eng)
        profile = self.profiles.get(eng) or (det.profile if det and det.profile else LocalEngineProfile(engine=eng))
        eff_levels = profile.efforts_for_model(emp.model)
        def_e_txt = format_effort_label(profile.default_effort) if profile.default_effort else ""
        auto_e_lbl = f"本机默认 ({def_e_txt})" if def_e_txt else "跟随本机默认"
        e_map: dict[str, str] = {auto_e_lbl: ""}
        e_choices = [auto_e_lbl]
        cur_e_lbl = auto_e_lbl
        for lv in eff_levels:
            lbl = format_effort_label(lv)
            e_choices.append(lbl)
            e_map[lbl] = lv
            if lv == emp.reasoning_effort:
                cur_e_lbl = lbl
        e_var = tk.StringVar(value=cur_e_lbl)
        Dropdown(
            host,
            e_choices,
            variable=e_var,
            command=lambda val, e_id=emp.id, ep=e_map: self._on_emp_effort_change(e_id, ep.get(val, "")),
        ).pack(fill="x")

    def _close_emp_quick_switcher(self) -> None:
        pop = getattr(self, "_emp_quick_popup", None)
        self._emp_quick_popup = None
        if pop is not None:
            try:
                if pop.winfo_exists():
                    pop.destroy()
            except Exception:
                pass

    def _open_employee_quick_switcher(self, emp_id: str, x_root: int, y_root: int) -> str:
        """Quick model, effort and Codex speed controls for the chat page."""
        self._close_emp_quick_switcher()
        emp = self.store.get_employee(emp_id)
        if emp is None or emp.engine == "custom":
            return "break"

        det = self.detections.get(emp.engine)
        profile = self.profiles.get(emp.engine) or (det.profile if det and det.profile else LocalEngineProfile(engine=emp.engine))
        px = self.px

        pop = tk.Toplevel(self.root)
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        pop.configure(bg="#D0D7E2")
        self._emp_quick_popup = pop
        pop.employee_id = emp.id

        card = tk.Frame(pop, bg="#FFFFFF", padx=px(12), pady=px(10))
        card.pack(fill="both", expand=True, padx=1, pady=1)

        # Header
        hdr = tk.Frame(card, bg="#FFFFFF")
        hdr.pack(fill="x", pady=(0, px(8)))
        av_img = resolve_engine_avatar(emp.engine, emp.avatar_path)
        av_ph = make_avatar(pop, emp.initials, emp.color, size=px(24), radius=px(5), image_path=av_img)
        pop._av_ref = av_ph  # type: ignore[attr-defined]
        tk.Label(hdr, image=av_ph, bg="#FFFFFF", borderwidth=0).pack(side="left", padx=(0, px(7)))
        tk.Label(
            hdr,
            text=f"{emp.name} · 快捷切换",
            bg="#FFFFFF",
            fg="#111827",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        close_lbl = tk.Label(
            hdr,
            text="✕",
            bg="#FFFFFF",
            fg="#9CA3AF",
            font=("Microsoft YaHei UI", 9),
            cursor="hand2",
            padx=px(3),
        )
        close_lbl.pack(side="right")
        close_lbl.bind("<Button-1>", lambda _e: self._close_emp_quick_switcher())
        if emp.engine in self._quota_labels:
            ttk.Button(hdr, text="额度", takefocus=False, padding=(px(5), px(1)),
                       command=lambda: self._open_quota_dialog(emp)).pack(side="right", padx=px(4))

        cur_model = [emp.model]
        cur_effort = [emp.reasoning_effort]

        # Section 1: Selectable model list
        tk.Label(
            card,
            text="选择模型",
            bg="#FFFFFF",
            fg="#6B7280",
            font=("Microsoft YaHei UI", 8, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, px(4)))

        model_list_box = tk.Frame(card, bg="#FFFFFF")
        model_list_box.pack(fill="x", pady=(0, px(10)))

        auto_m_lbl = f"本机默认 ({profile.default_model})" if profile.default_model else "跟随本机默认"
        model_items: list[tuple[str, str]] = [("", auto_m_lbl)]
        seen_m: set[str] = {""}
        for m in profile.models:
            if m and m not in seen_m:
                model_items.append((m, m))
                seen_m.add(m)
        if emp.model and emp.model not in seen_m:
            model_items.append((emp.model, emp.model))

        model_btns: dict[str, tk.Label] = {}

        # Section 2: Stepped Thinking Effort Slider
        eff_hdr = tk.Frame(card, bg="#FFFFFF")
        eff_hdr.pack(fill="x", pady=(0, px(4)))
        tk.Label(
            eff_hdr,
            text="思考强度",
            bg="#FFFFFF",
            fg="#6B7280",
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(side="left")
        eff_val_var = tk.StringVar(value="")
        tk.Label(
            eff_hdr,
            textvariable=eff_val_var,
            bg="#EAF8F0",
            fg="#067A3D",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=px(6),
            pady=px(1),
        ).pack(side="right")

        slider_host = tk.Frame(card, bg="#FFFFFF")
        slider_host.pack(fill="x")

        if emp.engine == "codex":
            speed_hdr = tk.Frame(card, bg="#FFFFFF")
            speed_hdr.pack(fill="x", pady=(px(8), px(4)))
            tk.Label(speed_hdr, text="响应速度", bg="#FFFFFF", fg="#6B7280",
                     font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
            speed_hint = tk.Label(speed_hdr, bg="#FFFFFF", fg="#896122", font=("Microsoft YaHei UI", 8))
            speed_hint.pack(side="right")
            speed_row = tk.Frame(card, bg="#FFFFFF")
            speed_row.pack(fill="x")
            speed_buttons = {}
            for idx, (key, title) in enumerate(CODEX_SPEEDS.items()):
                speed_row.columnconfigure(idx, weight=1, uniform="speed")
                btn = tk.Button(
                    speed_row, text=title, relief="flat", bd=0, highlightthickness=0, takefocus=False,
                    activebackground="#DBF5E7", activeforeground="#067A3D", disabledforeground="#9CA3AF",
                    pady=px(5), command=lambda k=key: self._apply_employee_model_effort(
                        emp.id, codex_speed=k, announce=False),
                )
                btn.grid(row=0, column=idx, sticky="ew", padx=px(1))
                speed_buttons[key] = btn
            local_tier = profile.default_service_tier
            inherited = {"fast": "加速 Fast", "priority": "加速 Fast", "default": "标准"}.get(local_tier, local_tier)
            Tooltip(speed_buttons[""], "沿用已有会话或本机的速度设置" + (f"（本机为{inherited}）" if inherited else ""))
            Tooltip(speed_buttons["default"], "下一轮起使用标准速度，包括原先已加速的会话")
            Tooltip(speed_buttons["fast"], "下一轮起请求优先处理，保留当前模型和思考强度")

            def _refresh_speed() -> None:
                supported = profile.supports_fast(emp.model)
                speed_hint.configure(text="当前模型不支持 Fast" if supported is False else "Fast 会消耗更多额度")
                for key, btn in speed_buttons.items():
                    selected = key == emp.codex_speed
                    disabled = key == "fast" and supported is False
                    btn.configure(
                        state="disabled" if disabled else "normal", cursor="" if disabled else "hand2",
                        bg="#E3F7EC" if selected else "#F5F7FA", fg="#067A3D" if selected else "#374151",
                        font=("Microsoft YaHei UI", 8, "bold" if selected else "normal"),
                    )

            _refresh_speed()

        short_eff_map = {
            "": "默认",
            "off": "关闭",
            "low": "低",
            "medium": "中",
            "high": "高",
            "xhigh": "超高",
            "max": "极限",
            "ultra": "极致",
            "persistent": "持续",
        }

        def _refresh_model_styles() -> None:
            for val, lbl in model_btns.items():
                sel = val == cur_model[0]
                lbl.configure(
                    bg="#EAF8F0" if sel else "#F5F7FA",
                    fg="#067A3D" if sel else "#1F2937",
                    font=("Microsoft YaHei UI", 8, "bold") if sel else ("Microsoft YaHei UI", 8),
                )

        def _render_effort_slider() -> None:
            for ch in slider_host.winfo_children():
                ch.destroy()
            levels = [""] + list(profile.efforts_for_model(cur_model[0]))
            if cur_effort[0] and cur_effort[0] not in levels:
                cur_effort[0] = ""
            sel_idx = levels.index(cur_effort[0]) if cur_effort[0] in levels else 0
            def_e_txt = format_effort_label(profile.default_effort) if profile.default_effort else "默认"
            eff_val_var.set(
                format_effort_label(cur_effort[0]) if cur_effort[0] else f"默认 ({def_e_txt})"
            )

            n = len(levels)
            if n <= 1:
                tk.Label(
                    slider_host,
                    text="当前模型无额外思考强度档位",
                    bg="#FFFFFF",
                    fg="#9CA3AF",
                    font=("Microsoft YaHei UI", 8),
                ).pack(anchor="w")
                return

            cw = px(256)
            ch_px = px(44)
            pad_x = px(18)
            track_y = px(14)
            cv = tk.Canvas(
                slider_host,
                width=cw,
                height=ch_px,
                bg="#FFFFFF",
                highlightthickness=0,
                borderwidth=0,
                cursor="hand2",
            )
            cv.pack(fill="x")

            xs = [
                pad_x + (cw - 2 * pad_x) * (i / float(max(1, n - 1)))
                for i in range(n)
            ]

            def _draw_track(idx: int) -> None:
                cv.delete("all")
                cv.create_line(xs[0], track_y, xs[-1], track_y, fill="#E2E8F0", width=px(4), capstyle="round")
                if idx > 0:
                    cv.create_line(xs[0], track_y, xs[idx], track_y, fill=WECHAT_GREEN, width=px(4), capstyle="round")
                r_dot = px(4)
                for i, cx in enumerate(xs):
                    col = WECHAT_GREEN if i <= idx else "#CBD5E1"
                    cv.create_oval(cx - r_dot, track_y - r_dot, cx + r_dot, track_y + r_dot, fill=col, outline="")
                    lbl = short_eff_map.get(levels[i], levels[i][:4])
                    cv.create_text(
                        cx,
                        track_y + px(19),
                        text=lbl,
                        fill="#067A3D" if i == idx else "#6B7280",
                        font=("Microsoft YaHei UI", 8, "bold") if i == idx else ("Microsoft YaHei UI", 8),
                    )
                r_thumb = px(7)
                tx = xs[idx]
                cv.create_oval(
                    tx - r_thumb, track_y - r_thumb, tx + r_thumb, track_y + r_thumb,
                    fill="#FFFFFF", outline=WECHAT_GREEN, width=px(2),
                )

            drag_idx = [sel_idx]
            _draw_track(sel_idx)

            def _pick_nearest(x_pos: float) -> int:
                return min(range(n), key=lambda i: abs(xs[i] - x_pos))

            def _on_drag(ev) -> None:
                ni = _pick_nearest(ev.x)
                if ni != drag_idx[0]:
                    drag_idx[0] = ni
                    _draw_track(ni)
                    lv = levels[ni]
                    eff_val_var.set(format_effort_label(lv) if lv else f"默认 ({def_e_txt})")

            def _on_release(ev) -> None:
                ni = _pick_nearest(ev.x)
                drag_idx[0] = ni
                _draw_track(ni)
                lv = levels[ni]
                cur_effort[0] = lv
                self._apply_employee_model_effort(emp.id, model=cur_model[0], effort=lv, announce=True)

            cv.bind("<Button-1>", _on_drag)
            cv.bind("<B1-Motion>", _on_drag)
            cv.bind("<ButtonRelease-1>", _on_release)

        def _pick_model(val: str) -> None:
            cur_model[0] = val
            valid_eff = profile.efforts_for_model(val)
            if cur_effort[0] and valid_eff and cur_effort[0] not in valid_eff:
                cur_effort[0] = ""
            _refresh_model_styles()
            _render_effort_slider()
            self._apply_employee_model_effort(emp.id, model=val, effort=cur_effort[0], announce=True)

        for val, display_lbl in model_items[:12]:
            row_lbl = tk.Label(
                model_list_box,
                text=f"  {display_lbl}",
                bg="#F5F7FA",
                fg="#1F2937",
                font=("Microsoft YaHei UI", 8),
                anchor="w",
                padx=px(6),
                pady=px(4),
                cursor="hand2",
            )
            row_lbl.pack(fill="x", pady=px(1))
            row_lbl.bind("<Button-1>", lambda _e, v=val: _pick_model(v))
            model_btns[val] = row_lbl

        _refresh_model_styles()
        _render_effort_slider()

        if emp.engine == "codex":
            def _sync_codex_picker(_event) -> None:
                if (cur_model[0], cur_effort[0]) != (emp.model, emp.reasoning_effort):
                    cur_model[0], cur_effort[0] = emp.model, emp.reasoning_effort
                    _refresh_model_styles()
                    _render_effort_slider()
                _refresh_speed()

            pop.bind("<<CodexSettingsChanged>>", _sync_codex_picker)

        pop.update_idletasks()
        pw = max(px(286), pop.winfo_reqwidth())
        ph = pop.winfo_reqheight()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        pos_x = min(max(px(8), x_root - pw // 2), sw - pw - px(8))
        pos_y = y_root - ph - px(8)
        if pos_y < px(8):
            pos_y = min(sh - ph - px(8), y_root + px(14))
        pop.geometry(f"{pw}x{ph}+{pos_x}+{pos_y}")
        pop.bind("<Escape>", lambda _e: self._close_emp_quick_switcher())
        pop.bind("<FocusOut>", lambda _e: self.root.after(120, self._maybe_close_emp_quick_switcher))
        pop.focus_force()
        return "break"

    def _maybe_close_emp_quick_switcher(self) -> None:
        pop = getattr(self, "_emp_quick_popup", None)
        if pop is None or not pop.winfo_exists():
            return
        try:
            focused = self.root.focus_get()
            if focused is not None and focused.winfo_toplevel() is pop:
                return
        except Exception:
            pass
        self._close_emp_quick_switcher()

    def _apply_employee_model_effort(
        self,
        emp_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        codex_speed: str | None = None,
        announce: bool = True,
    ) -> Employee | None:
        emp = self.store.get_employee(emp_id)
        if emp is None:
            return None
        prof = self.profiles.get(emp.engine)
        if codex_speed is not None and (emp.engine != "codex" or codex_speed not in CODEX_SPEEDS):
            raise ValueError("无效的 Codex 速度设置")
        selected_model = model.strip() if model is not None else emp.model
        if emp.engine == "codex" and prof and prof.supports_fast(selected_model) is False:
            if codex_speed == "fast":
                raise ValueError("当前模型不支持 Fast")
            if codex_speed is None and emp.codex_speed == "fast":
                codex_speed = "default"
        if codex_speed is not None:
            emp.codex_speed = codex_speed
        if model is not None:
            emp.model = model.strip()
            if prof and effort is None and emp.reasoning_effort:
                valid_eff = prof.efforts_for_model(emp.model)
                if valid_eff and emp.reasoning_effort not in valid_eff:
                    emp.reasoning_effort = ""
            if emp.engine == "deepseek":
                self.store.settings.engines["deepseek"].default_model = emp.model
                self.store.save_settings()
        if effort is not None:
            eff_clean = effort.strip()
            if eff_clean and prof:
                valid_eff = prof.efforts_for_model(emp.model)
                if valid_eff and eff_clean not in valid_eff:
                    eff_clean = ""
            emp.reasoning_effort = eff_clean

        self.store.upsert_employee(emp)
        pop = self._emp_quick_popup
        if emp.engine == "codex" and pop and pop.winfo_exists() and pop.employee_id == emp.id:
            pop.event_generate("<<CodexSettingsChanged>>")
        host = self._emp_effort_hosts.get(emp.id)
        if host is not None and host.winfo_exists():
            self._render_emp_effort_dropdown(emp, host)
        self._refresh_quick_mention_bar()
        self._update_composer_controls()
        if self.active_page == "chats":
            self._refresh_drawer()
        elif self.active_page == "employees":
            self._render_employees_page()

        self.remote_bridge.broadcast_event(
            "employees_updated",
            {"employee": self._serialize_employee_for_mobile(emp)},
        )
        if announce:
            m_name, eff_now = self._effective_model_and_effort(emp)
            eff_s = f" · {format_effort_label(eff_now)}" if eff_now else ""
            speed_s = f" · {CODEX_SPEEDS[emp.codex_speed]}" if emp.engine == "codex" else ""
            notify(self.root, f"{emp.name} 已切换：{m_name}{eff_s}{speed_s}", kind="success", duration=1600)
        return emp

    def _on_emp_model_change(self, emp_id: str, model: str) -> None:
        self._apply_employee_model_effort(emp_id, model=model, announce=True)

    def _on_emp_effort_change(self, emp_id: str, effort: str) -> None:
        self._apply_employee_model_effort(emp_id, effort=effort, announce=True)

    def _on_emp_perm_change(self, emp_id: str, eng_key: str, perm: str) -> None:
        emp = self.store.get_employee(emp_id)
        if emp is not None:
            emp.permission_mode = perm
            self.store.upsert_employee(emp)
        if eng_key in self.store.settings.engines:
            self.store.settings.engines[eng_key].permission_mode = perm
            self.store.save_settings()
        notify(self.root, f"执行权限已更新为「{PERM_LABELS.get(perm, perm)}」", kind="success", duration=1600)

    def _on_agy_backend_change(self, backend: str) -> None:
        cfg = self.store.settings.engines["antigravity"]
        cfg.backend = backend
        self.store.save_settings()
        self._probe_single_async("antigravity")

    def _on_claude_backend_change(self, backend: str) -> None:
        cfg = self.store.settings.engines["claude"]
        cfg.backend = backend
        self.store.save_settings()
        self.detections["claude"] = detect_engine("claude", cfg, probe=False, settings=self.store.settings)
        self._render_employees_page(force=True)
        lbl = "交互模式（推荐）" if backend != "cli" else "流式 JSON 模式"
        notify(self.root, f"Claude Code 已切换为「{lbl}」", kind="success", duration=1800)

    def _save_engine_path(self, eng_key: str, exe: str) -> None:
        cfg = self.store.settings.engines[eng_key]
        cfg.executable = exe.strip()
        self.store.save_settings()
        self._probe_single_async(eng_key)

    def _save_custom_emp_template(self, emp_id: str, template: str) -> None:
        emp = self.store.get_employee(emp_id)
        if emp is not None:
            emp.extra_args = template.strip()
            self.store.upsert_employee(emp)
        cfg = self.store.settings.engines["custom"]
        cfg.custom_template = template.strip()
        self.store.save_settings()
        self.detections["custom"] = detect_engine("custom", cfg, probe=False)
        self._render_employees_page()
        notify(self.root, "已保存自定义命令模板。", kind="success")

    def _probe_single_async(self, eng_key: str) -> None:
        cfg = self.store.settings.engines[eng_key]

        def _work() -> None:
            det = detect_engine(eng_key, cfg, probe=True, settings=self.store.settings)
            self.root.after(0, lambda: self._on_single_probe_done(eng_key, det))

        threading.Thread(target=_work, daemon=True).start()

    def _on_single_probe_done(self, engine_key: str, det: DetectionResult) -> None:
        self.detections[engine_key] = det
        if det.profile is not None:
            self.profiles[engine_key] = det.profile
        self._refresh_cli_badge()
        if self.active_page == "employees":
            self._render_employees_page()
        elif self.active_page == "chats":
            self._refresh_drawer()
        label = ENGINE_META[engine_key]["label"]
        if det.available:
            notify(self.root, f"{label} 检测通过：{det.version or det.path}", kind="success")
        else:
            notify(self.root, f"{label}：{det.note}", kind="warning", duration=4200)

    def _add_employee(self) -> None:
        emp = EmployeeEditorDialog(self.root, None, self.profiles).show_result()
        if emp is None:
            return
        self.store.upsert_employee(emp)
        self._render_employees_page()
        self._refresh_quick_mention_bar()
        notify(self.root, f"已新增「{emp.name}」，所有项目立即可 @。", kind="success")

    def _edit_employee(self, emp: Employee) -> None:
        updated = EmployeeEditorDialog(self.root, emp, self.profiles).show_result()
        if updated is None:
            return
        profile = self.profiles.get(updated.engine)
        if updated.codex_speed == "fast" and profile and profile.supports_fast(updated.model) is False:
            updated.codex_speed = "default"
        self.store.upsert_employee(updated)
        self._render_employees_page()
        self._refresh_quick_mention_bar()
        self._refresh_project_tree()
        notify(self.root, f"已更新「{updated.name}」。", kind="success")

    def _delete_employee(self, emp: Employee) -> None:
        if emp.is_builtin:
            notify(self.root, "内置四位 AI 员工不可删除。", kind="warning")
            return
        if not Dialogs.confirm(self.root, f"确定删除自定义员工「{emp.name}」吗？", title="删除员工", danger=True):
            return
        self.store.delete_employee(emp.id)
        self._render_employees_page()
        self._refresh_quick_mention_bar()
        self._refresh_project_tree()

    def _mention_employee_from_directory(self, emp: Employee) -> None:
        self._switch_page("chats")
        self._insert_mention_text(emp.name)

    def _browse_engine_exe(self, engine_key: str, var: tk.StringVar) -> None:
        path = filedialog.askopenfilename(
            title=f"选择 {ENGINE_META[engine_key]['label']} 可执行文件",
            filetypes=[("可执行文件", "*.exe *.cmd *.bat *.ps1"), ("所有文件", "*.*")],
        )
        if path:
            var.set(path)

    # ------------------------------------------------------------------
    # Software Settings Actions & Background Probing
    # ------------------------------------------------------------------
    def _save_user_name(self, name: str) -> None:
        cleaned = name.strip() or "我"
        self.store.settings.user_name = cleaned
        self.store.save_settings()
        notify(self.root, f"昵称已更新为「{cleaned}」。", kind="success")

    def _save_proxy_url(self, proxy_url: str) -> None:
        cleaned = proxy_url.strip()
        self.store.settings.proxy_url = cleaned
        self.store.save_settings()
        if cleaned:
            notify(self.root, f"已保存 CLI 代理：{cleaned}", kind="success")
        else:
            notify(self.root, "已清空手动代理，将使用系统默认环境。", kind="info")

    def _set_sim_mode(self, enabled: bool) -> None:
        self.store.settings.simulation_mode = enabled
        self.store.save_settings()
        self._refresh_cli_badge()
        self._update_composer_controls()
        notify(
            self.root,
            "已开启模拟演示模式（不会调用真实 CLI/API）。" if enabled else "已切换为真实引擎执行模式。",
            kind="info",
        )

    def _update_global_setting(self, key: str, value) -> None:
        setattr(self.store.settings, key, value)
        self.store.save_settings()

    def _apply_timeout(self, timeout_s: str) -> None:
        try:
            raw_t = int(timeout_s)
            t = 0 if raw_t <= 0 else max(30, min(1800, raw_t))
        except ValueError:
            notify(self.root, "请输入有效的整数。", kind="warning")
            return
        self.store.settings.timeout_seconds = t
        self.store.save_settings()
        t_desc = "不限超时（仅手动停止）" if t == 0 else f"无输出超时 {t} 秒"
        notify(self.root, f"已保存：{t_desc}。", kind="success")

    def _probe_engines_bg(self) -> None:
        res = detect_all_engines(self.store.settings, probe=True)
        try:
            self.root.after(0, lambda: self._apply_probe_results(res))
        except (tk.TclError, RuntimeError):
            pass

    def _trigger_reprobe(self) -> None:
        notify(self.root, "正在重新检测本机 CLI 配置、模型列表与连接状态…", kind="info", duration=1600)
        threading.Thread(target=self._probe_engines_bg, daemon=True).start()

    def _apply_probe_results(self, res: dict[str, DetectionResult]) -> None:
        self.detections = res
        for k, det in res.items():
            if det.profile is not None:
                self.profiles[k] = det.profile
        chrome = getattr(self, "chrome", None)
        use_batch = self._use_batch_redraw()
        if use_batch:
            chrome.begin_update()
        try:
            self._refresh_cli_badge()
            self._refresh_quick_mention_bar()
            self._update_composer_controls()
            if self.active_page == "employees":
                self._render_employees_page()
            elif self.active_page == "chats":
                self._refresh_drawer()
        finally:
            if use_batch:
                chrome.end_update()
        # Push freshly probed CLI model/effort catalogs to all connected phones
        self.remote_bridge.broadcast_event(
            "employees_updated",
            {"employees": [self._serialize_employee_for_mobile(e) for e in self.store.employees]},
        )

    def _refresh_cli_badge(self) -> None:
        core_keys = ("antigravity", "codex", "claude", "deepseek")
        ready = sum(1 for k in core_keys if self.detections.get(k) and self.detections[k].available)
        self.rail_cli_var.set(f"{ready}/{len(core_keys)}")
        if ready == len(core_keys):
            self.rail_cli_btn.configure(bg="#E3F7EC", fg=WECHAT_GREEN)
        elif ready > 0:
            self.rail_cli_btn.configure(bg="#EEF4FF", fg="#087DFF")
        else:
            self.rail_cli_btn.configure(bg="#FEF3C7", fg="#B77717")

        if self.store.settings.simulation_mode:
            if not self.rail_sim_lbl.winfo_manager():
                self.rail_sim_lbl.pack(before=self.rail_cli_btn)
        else:
            if self.rail_sim_lbl.winfo_manager():
                self.rail_sim_lbl.pack_forget()

    def _open_image_preview(self, image_path: str) -> None:
        if not Path(image_path).is_file():
            notify(self.root, f"找不到图片文件：{image_path}", kind="warning")
            return
        ImagePreviewDialog(self.root, image_path)

    def _change_user_avatar(self) -> None:
        init_dir = self.store.settings.default_workdir or str(Path.home())
        chosen = filedialog.askopenfilename(
            title="选择你的头像图片",
            initialdir=init_dir,
            filetypes=[("图片文件", "*.png *.jpg *.jpeg *.webp *.bmp"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        self.store.settings.user_avatar_path = chosen
        self.store.save_settings()
        me_av = make_avatar(
            self.root,
            "我",
            WECHAT_GREEN,
            size=self.px(38),
            radius=self.px(7),
            image_path=resolve_user_avatar(chosen),
        )
        self._photos.append(me_av)
        self.me_rail_lbl.configure(image=me_av)
        if self.active_page == "settings":
            self._render_settings_page()
        self._select_conversation(self.active_conv_id, force=True)
        notify(self.root, "已更新个人头像。", kind="success")

    def _open_data_dir(self) -> None:
        path = str(get_data_dir())
        try:
            if os.name == "nt":
                os.startfile(path)
        except Exception as exc:
            notify(self.root, f"无法打开目录：{exc}", kind="danger")

    def _copy_to_clipboard(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        notify(self.root, "已复制到剪贴板。", kind="success", duration=1500)

    # ------------------------------------------------------------------
    # Mobile Remote Bridge Actions & Thread-Safe API Handlers
    # ------------------------------------------------------------------
    def _call_on_ui(self, fn):
        if threading.current_thread() is threading.main_thread():
            return fn()
        done = threading.Event()
        box: list = [None, None]

        def _run() -> None:
            try:
                box[0] = fn()
            except Exception as exc:
                box[1] = exc
            finally:
                done.set()

        self._ui_calls.put(_run)
        if not done.wait(timeout=8.0):
            raise TimeoutError("桌面端响应超时")
        if box[1] is not None:
            raise box[1]
        return box[0]

    def _toggle_remote_server(self, enabled: bool) -> None:
        if enabled:
            try:
                port = self.remote_bridge.start()
                self.store.settings.remote_enabled = True
                self.store.settings.remote_port = port
                self.store.settings.remote_prefix = self.remote_bridge.prefix
                self.store.save_settings()
                notify(self.root, f"手机远程服务已启动（端口 {port}），请用手机 App 扫码配对。", kind="success")
                if self.remote_bridge.uses_custom_ssh and not self.remote_bridge.tunnel.active:
                    self._start_or_restart_remote_tunnel(restart=False, silent=True)
            except Exception as exc:
                notify(self.root, f"启动远程服务失败：{exc}", kind="danger")
        else:
            self.remote_bridge.stop()
            self.store.settings.remote_enabled = False
            self.store.save_settings()
            notify(self.root, "手机远程服务已关闭。", kind="info")
        if self.active_page == "remote":
            self._render_remote_page()

    def _saved_remote_mode(self) -> str:
        if self.remote_bridge.uses_custom_ssh:
            return "ssh"
        if self.remote_bridge.has_custom_remote:
            return "external"
        return "public"

    def _effective_remote_mode(self) -> str:
        if self._remote_ui_mode in REMOTE_MODE_LABELS:
            return self._remote_ui_mode
        return self._saved_remote_mode()

    def _set_remote_draft(self, key: str, value: str) -> None:
        if self._remote_draft is None:
            self._remote_draft = {}
        self._remote_draft[key] = value

    def _on_remote_mode_change(self, label: str) -> None:
        mode = REMOTE_MODE_REV.get(label, "public")
        if mode == self._effective_remote_mode():
            return
        if mode == "public":
            self._remote_ui_mode = "public"
            self._remote_cfg_expanded = False
            self._remote_draft = None
            if self.remote_bridge.has_custom_remote:
                self.remote_bridge.stop_tunnel()
                self.store.settings.remote_custom_url = ""
                self.store.save_settings()
                self.remote_bridge.configure_custom_remote(
                    custom_remote_url="",
                    ssh_target=self.store.settings.remote_ssh_target,
                    ssh_key=self.store.settings.remote_ssh_key,
                    ssh_remote_port=self.store.settings.remote_ssh_remote_port,
                )
                notify(self.root, "已切换为免费公共隧道模式。", kind="info")
            self._page_dirty["remote"] = True
            if self.active_page == "remote":
                self._render_remote_page(force=True)
            return

        self._remote_ui_mode = mode
        self._remote_cfg_expanded = True
        st = self.store.settings
        self._remote_draft = {
            "url": st.remote_custom_url,
            "ssh": st.remote_ssh_target,
            "port": str(st.remote_ssh_remote_port or 18765),
            "key": st.remote_ssh_key,
        }
        self._page_dirty["remote"] = True
        if self.active_page == "remote":
            self._render_remote_page(force=True)

    def _toggle_remote_cfg_editor(self) -> None:
        self._remote_cfg_expanded = not self._remote_cfg_expanded
        if self._remote_cfg_expanded:
            st = self.store.settings
            self._remote_draft = {
                "url": st.remote_custom_url,
                "ssh": st.remote_ssh_target,
                "port": str(st.remote_ssh_remote_port or 18765),
                "key": st.remote_ssh_key,
            }
        else:
            self._remote_draft = None
        self._page_dirty["remote"] = True
        if self.active_page == "remote":
            self._render_remote_page(force=True)

    def _cancel_remote_cfg_editor(self) -> None:
        self._remote_ui_mode = ""
        self._remote_cfg_expanded = False
        self._remote_draft = None
        self._page_dirty["remote"] = True
        if self.active_page == "remote":
            self._render_remote_page(force=True)

    def _save_remote_external(self, raw_url: str) -> None:
        cleaned = (raw_url or "").strip()
        if not cleaned:
            notify(self.root, "请先填写固定访问地址（例如 https://ai.example.com）。", kind="warning")
            return
        try:
            normalized = normalize_custom_remote_origin(cleaned)
        except ValueError as exc:
            notify(self.root, str(exc), kind="warning")
            return
        self.remote_bridge.stop_tunnel()
        self.store.settings.remote_custom_url = normalized
        self.store.settings.remote_ssh_target = ""
        self.store.save_settings()
        self.remote_bridge.configure_custom_remote(
            custom_remote_url=normalized,
            ssh_target="",
            ssh_key=self.store.settings.remote_ssh_key,
            ssh_remote_port=self.store.settings.remote_ssh_remote_port,
        )
        self._remote_ui_mode = "external"
        self._remote_cfg_expanded = False
        self._remote_draft = None
        self._page_dirty["remote"] = True
        if self.active_page == "remote":
            self._render_remote_page(force=True)
        notify(self.root, f"已启用固定远程入口：{normalized}", kind="success")

    def _pick_custom_ssh_key(self, target_var: tk.StringVar) -> None:
        cur = target_var.get().strip().strip('"')
        init_dir = str(Path(cur).parent) if cur and Path(cur).parent.is_dir() else str(Path.home() / ".ssh")
        if not Path(init_dir).is_dir():
            init_dir = str(Path.home())
        chosen = filedialog.askopenfilename(
            title="选择 SSH 私钥文件",
            initialdir=init_dir,
            filetypes=[("SSH 私钥", "*.key *.pem *id_*"), ("所有文件", "*.*")],
        )
        if chosen:
            target_var.set(chosen)

    def _save_remote_ssh_mode(self, raw_url: str, target: str, key_path: str, remote_port: str) -> None:
        cleaned_url = (raw_url or "").strip()
        t_clean = (target or "").strip()
        k_clean = (key_path or "").strip().strip('"')
        if not cleaned_url:
            notify(self.root, "请填写固定域名（例如 https://ai.example.com）。", kind="warning")
            return
        try:
            normalized = normalize_custom_remote_origin(cleaned_url)
        except ValueError as exc:
            notify(self.root, str(exc), kind="warning")
            return
        if not t_clean:
            notify(self.root, "请填写 VPS SSH 地址（例如 ubuntu@your-vps 或 root@1.2.3.4:22）。", kind="warning")
            return
        try:
            parse_ssh_target(t_clean)
        except ValueError as exc:
            notify(self.root, str(exc), kind="warning")
            return
        if k_clean and not Path(k_clean).expanduser().is_file():
            notify(self.root, f"找不到 SSH 私钥文件：{k_clean}", kind="warning")
            return
        try:
            r_port = int((remote_port or "18765").strip())
            if not 1 <= r_port <= 65535:
                raise ValueError
        except ValueError:
            notify(self.root, "远端端口须为 1–65535 之间的整数。", kind="warning")
            return

        self.remote_bridge.stop_tunnel()
        self.store.settings.remote_custom_url = normalized
        self.store.settings.remote_ssh_target = t_clean
        self.store.settings.remote_ssh_key = k_clean
        self.store.settings.remote_ssh_remote_port = r_port
        self.store.save_settings()
        self.remote_bridge.configure_custom_remote(
            custom_remote_url=normalized,
            ssh_target=t_clean,
            ssh_key=k_clean,
            ssh_remote_port=r_port,
        )
        self._remote_ui_mode = "ssh"
        self._remote_cfg_expanded = False
        self._remote_draft = None
        self._page_dirty["remote"] = True
        if self.active_page == "remote":
            self._render_remote_page(force=True)
        if self.remote_bridge.running:
            self._start_or_restart_remote_tunnel(restart=True)
        else:
            notify(self.root, "已保存自建 VPS 固定隧道配置。", kind="success")

    def _test_custom_remote_async(self) -> None:
        notify(self.root, "正在探测固定远程地址连通性…", kind="info", duration=1800)

        def _work() -> None:
            ok, msg = self.remote_bridge.test_custom_remote(timeout=6.0)
            try:
                self.root.after(
                    0,
                    lambda: (
                        None
                        if self._hidden_to_tray or self._quitting
                        else notify(self.root, msg, kind="success" if ok else "warning", duration=4200)
                    ),
                )
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _on_remote_tunnel_state_change(self) -> None:
        def _refresh() -> None:
            self._page_dirty["remote"] = True
            if self.active_page == "remote":
                self._render_remote_page()
        self._ui_calls.put(_refresh)

    def _toggle_remote_tunnel(self) -> None:
        if self._remote_tunnel_busy:
            return
        if self.remote_bridge.tunnel.active:
            self.remote_bridge.stop_tunnel()
            notify(self.root, "已关闭外网公网隧道。", kind="info")
            if self.active_page == "remote":
                self._render_remote_page()
            return
        self._start_or_restart_remote_tunnel(restart=False)

    def _restart_remote_tunnel(self) -> None:
        if self._remote_tunnel_busy:
            return
        self._start_or_restart_remote_tunnel(restart=True)

    def _start_or_restart_remote_tunnel(self, *, restart: bool = False, silent: bool = False) -> None:
        if not self.remote_bridge.running:
            self._toggle_remote_server(True)
            if not self.remote_bridge.running:
                return

        self._remote_tunnel_busy = True
        if self.active_page == "remote":
            self._render_remote_page()

        def _work() -> None:
            err = ""
            origin = ""
            kind = ""
            try:
                if restart:
                    origin, kind = self.remote_bridge.restart_tunnel()
                else:
                    origin, kind = self.remote_bridge.start_tunnel()
            except Exception as exc:
                err = str(exc)

            def _done() -> None:
                self._remote_tunnel_busy = False
                if not silent and not self._hidden_to_tray and not self._quitting:
                    if err:
                        notify(self.root, err, kind="danger", duration=4500)
                    else:
                        notify(self.root, f"外网公网隧道已开启（{kind}）：{origin}", kind="success", duration=3500)
                if self.active_page == "remote":
                    self._render_remote_page()

            try:
                self.root.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _refresh_remote_qr(self) -> None:
        if not self.remote_bridge.running:
            self._toggle_remote_server(True)
            return
        code = self.remote_bridge.refresh_pair_code()
        if self.active_page == "remote":
            self._render_remote_page()
        notify(self.root, f"已刷新配对二维码（新配对码：{code}）。", kind="success", duration=2000)

    def _copy_remote_payload(self) -> None:
        if not self.remote_bridge.running:
            notify(self.root, "请先开启手机远程服务。", kind="warning")
            return
        self._copy_to_clipboard(self.remote_bridge.build_qr_payload())

    def _open_apk_dir(self) -> None:
        open_path_default(str(get_app_dir()))

    def _decide_pair_request(self, req_id: str, approve: bool) -> None:
        dev = self.remote_bridge.decide_pair_request(req_id, approve)
        if approve and dev is not None:
            notify(self.root, f"已信任设备「{dev.device_name}」({dev.hardware_summary})。", kind="success")
        elif not approve:
            notify(self.root, "已拒绝该手机配对请求。", kind="info")
        if self.active_page == "remote":
            self._render_remote_page()

    def _remote_on_pending_pair(self, req: PendingPairRequest) -> None:
        def _prompt() -> None:
            if self._hidden_to_tray:
                self._restore_from_tray()
            if self.active_page == "remote":
                self._render_remote_page()
            dev = req.device
            ok = Dialogs.confirm(
                self.root,
                f"手机设备请求接入并保存为信任设备：\n\n"
                f"设备名称：{dev.device_name}\n"
                f"硬件信息：{dev.hardware_summary}\n"
                f"Android ID：{dev.android_id}\n"
                f"Keystore 公钥指纹：{dev.key_fingerprint}\n"
                f"来源 IP：{req.ip}\n\n"
                f"确认信任后，该手机即可远程调用本机 AI 员工。",
                title="新手机配对确认",
            )
            self._decide_pair_request(req.req_id, bool(ok))

        self._ui_calls.put(_prompt)

    def _remote_save_device(self, dev: TrustedDevice) -> None:
        self.store.upsert_trusted_device(dev)
        self.remote_bridge.sync_trusted_devices_cache(self.store.trusted_devices)
        if self.active_page == "remote":
            self._render_remote_page()

    def _remote_touch_device(self, device_id: str, ip: str) -> None:
        self.store.touch_trusted_device(device_id, ip)

    def _rename_trusted_device(self, dev: TrustedDevice) -> None:
        new_name = Dialogs.ask_string(
            self.root,
            "输入该手机设备的备注名称",
            title="重命名信任设备",
            initial=dev.device_name,
            required=True,
        )
        if new_name:
            self.store.rename_trusted_device(dev.device_id, new_name)
            self.remote_bridge.sync_trusted_devices_cache(self.store.trusted_devices)
            self._render_remote_page()

    def _toggle_device_trust(self, dev: TrustedDevice, trust: bool) -> None:
        if not trust:
            self.store.revoke_trusted_device(dev.device_id)
            self.remote_bridge.sync_trusted_devices_cache(self.store.trusted_devices)
            self.remote_bridge.notify_device_revoked(dev.device_id)
            notify(self.root, f"已吊销「{dev.device_name}」的远程访问权限。", kind="warning")
        else:
            dev.status = "trusted"
            self.store.upsert_trusted_device(dev)
            self.remote_bridge.sync_trusted_devices_cache(self.store.trusted_devices)
            notify(self.root, f"已恢复信任「{dev.device_name}」。", kind="success")
        self._render_remote_page()

    def _delete_trusted_device(self, dev: TrustedDevice) -> None:
        if Dialogs.confirm(
            self.root,
            f"确定删除设备「{dev.device_name}」的信任记录吗？\n删除后该手机必须重新扫码并在电脑端确认才可接入。",
            title="删除信任设备",
            danger=True,
        ):
            self.remote_bridge.notify_device_revoked(dev.device_id)
            self.store.delete_trusted_device(dev.device_id)
            self.remote_bridge.sync_trusted_devices_cache(self.store.trusted_devices)
            self._render_remote_page()

    def _encode_avatar_data_uri(self, img_path: str, size: int = 72) -> str:
        """Encode local avatar PNG/JPG as a tiny cached WebP/PNG data URI for the mobile app."""
        if not img_path:
            return ""
        p = Path(img_path)
        if not p.is_file():
            return ""
        try:
            mtime = int(p.stat().st_mtime)
        except OSError:
            return ""
        key = (str(p), mtime)
        cached = self._mobile_avatar_cache.get(key)
        if cached is not None:
            return cached
        try:
            import base64 as _b64
            from io import BytesIO as _BytesIO
            from PIL import Image as _Image, ImageOps as _ImageOps

            with _Image.open(p) as raw:
                im = _ImageOps.exif_transpose(raw).convert("RGBA")
            side = min(im.width, im.height)
            left = (im.width - side) // 2
            top = (im.height - side) // 2
            im = im.crop((left, top, left + side, top + side)).resize((size, size), _Image.Resampling.LANCZOS)
            buf = _BytesIO()
            im.save(buf, format="PNG", optimize=True)
            uri = "data:image/png;base64," + _b64.b64encode(buf.getvalue()).decode("ascii")
            self._mobile_avatar_cache[key] = uri
            return uri
        except Exception:
            return ""

    def _serialize_message_for_mobile(self, msg: ChatMessage, proj: Project | None) -> dict:
        d = msg.to_dict()
        d["time_short"] = short_time(msg.timestamp)
        d["workdir"] = proj.workdir if proj else ""
        return d

    def _serialize_employee_for_mobile(self, e: Employee) -> dict:
        det = self.detections.get(e.engine)
        profile = self.profiles.get(e.engine) or (det.profile if det and det.profile else LocalEngineProfile(engine=e.engine))
        m_name, eff = self._effective_model_and_effort(e)
        av_path = resolve_engine_avatar(e.engine, e.avatar_path)
        models_out = list(profile.models)
        if e.model and e.model not in models_out:
            models_out.append(e.model)
        eff_map = {k: list(v) for k, v in (profile.model_efforts or {}).items()}
        return {
            "id": e.id,
            "name": e.name,
            "engine": e.engine,
            "short": ENGINE_META.get(e.engine, {}).get("short", "AI"),
            "color": e.color,
            "initials": e.initials,
            "avatar": self._encode_avatar_data_uri(av_path),
            "model": m_name,
            "effort": eff,
            "configured_model": e.model or "",
            "configured_effort": e.reasoning_effort or "",
            **({
                "codex_speed": e.codex_speed,
                "model_fast_support": profile.model_fast_support,
            } if e.engine == "codex" else {}),
            "default_model": profile.default_model or "",
            "default_effort": profile.default_effort or "",
            "models": models_out,
            "efforts": list(profile.efforts),
            "model_efforts": eff_map,
            "effort_labels": dict(EFFORT_LABELS),
            "enabled": e.enabled,
            "available": bool(det and det.available) or self.store.settings.simulation_mode,
        }

    def _remote_get_bootstrap(self, dev: TrustedDevice) -> dict:
        def _work() -> dict:
            projects_out = []
            for p in self.store.projects:
                convs = self.store.get_project_conversations(p.id)
                convs_out = []
                for c in convs:
                    summ = self.store.get_conversation_mobile_summary(c.id)
                    last_ts = summ["last_ts"] or c.updated_at
                    running_ids = self.orchestrator.get_running_employee_ids(c.id)
                    running_names = [
                        e.name for eid in running_ids
                        if (e := self.store.get_employee(eid)) is not None
                    ]
                    last_emp_id = c.last_employee_id or c.bound_employee_id or (
                        summ["last_sender_id"] if summ["last_sender_type"] == "agent" else ""
                    )
                    last_emp = self.store.get_employee(last_emp_id) if last_emp_id else None
                    status_txt = self._conv_status.get(c.id) or ""
                    convs_out.append({
                        "id": c.id,
                        "project_id": c.project_id,
                        "project_name": p.name,
                        "title": c.title,
                        "pinned": bool(c.pinned),
                        "unread": int(c.unread or 0),
                        "preview": status_txt or summ["preview"],
                        "last_preview": summ["preview"],
                        "status_text": status_txt,
                        "time_short": short_time(last_ts),
                        "last_ts": last_ts,
                        "last_seq": summ["last_seq"],
                        "last_done_agent_seq": summ["last_done_agent_seq"],
                        "last_done_agent_id": summ["last_done_agent_id"],
                        "done_agent_seqs": summ["done_agent_seqs"],
                        "busy": self.orchestrator.is_conversation_busy(c.id),
                        "running_employee_ids": running_ids,
                        "running_employee_names": running_names,
                        "last_employee_id": last_emp.id if last_emp else "",
                        "last_employee_name": last_emp.name if last_emp else "",
                        "last_employee_color": last_emp.color if last_emp else "",
                        "last_employee_initials": last_emp.initials if last_emp else "",
                        "bound_employee_id": c.bound_employee_id,
                        "external_source": c.external_source,
                        "updated_at": c.updated_at,
                    })
                projects_out.append({
                    "id": p.id,
                    "name": p.name,
                    "workdir": p.workdir,
                    "extra_workdirs": list(p.extra_workdirs),
                    "default_target": p.default_target,
                    "collapsed": bool(p.collapsed),
                    "muted_members": list(p.muted_members),
                    "conversations": convs_out,
                })
            emps_out = [self._serialize_employee_for_mobile(e) for e in self.store.employees]
            user_av = self._encode_avatar_data_uri(resolve_user_avatar(self.store.settings.user_avatar_path))
            return {
                "pc_name": self.remote_bridge.pc_name,
                "user_name": self.store.settings.user_name,
                "user_avatar": user_av,
                "active_conv_id": self.active_conv_id,
                "device": {
                    "device_id": dev.device_id,
                    "device_name": dev.device_name,
                    "key_fingerprint": dev.key_fingerprint,
                    "hardware": dev.hardware_summary,
                },
                "projects": projects_out,
                "employees": emps_out,
                "tts": self.remote_bridge.get_tts_voices_payload(),
                "pending_interactions": self._remote_get_pending_interactions(""),
            }
        return self._call_on_ui(_work)

    def _remote_get_messages(self, conv_id: str) -> dict:
        def _work() -> dict:
            conv = self.store.get_conversation(conv_id)
            if conv is None:
                return {"error": "对话不存在", "messages": []}
            proj = self.store.get_project(conv.project_id)
            msgs = self.store.get_messages(conv.id)
            summ = self.store.get_conversation_mobile_summary(conv.id)
            running_ids = self.orchestrator.get_running_employee_ids(conv.id)
            running_names = [
                e.name for eid in running_ids
                if (e := self.store.get_employee(eid)) is not None
            ]
            return {
                "conversation": {
                    "id": conv.id,
                    "project_id": conv.project_id,
                    "project_name": proj.name if proj else "",
                    "title": conv.title,
                    "workdir": proj.workdir if proj else "",
                    "unread": int(conv.unread or 0),
                    "busy": self.orchestrator.is_conversation_busy(conv.id),
                    "running_employee_ids": running_ids,
                    "running_employee_names": running_names,
                    "status_text": self._conv_status.get(conv.id, ""),
                    "last_seq": summ["last_seq"],
                    "last_done_agent_seq": summ["last_done_agent_seq"],
                    "done_agent_seqs": summ["done_agent_seqs"],
                    "live_steerable_ids": self.orchestrator.get_live_steerable_employee_ids(conv.id),
                    "last_employee_id": conv.last_employee_id,
                    "bound_employee_id": conv.bound_employee_id,
                    "external_source": conv.external_source,
                    "queued": self.orchestrator.get_queued_turns(conv.id),
                },
                "messages": [self._serialize_message_for_mobile(m, proj) for m in msgs],
                "pending_interactions": self._remote_get_pending_interactions(""),
            }
        return self._call_on_ui(_work)

    def _remote_create_conversation(self, proj_id: str, title: str) -> dict:
        def _work() -> dict:
            proj = self.store.get_project(proj_id)
            if proj is None:
                return {"ok": False, "error": "项目不存在"}
            conv = self.store.create_conversation(proj.id, title)
            sys_msg = ChatMessage(
                id=new_id("msg"),
                conversation_id=conv.id,
                sender_type="system",
                sender_id="system",
                sender_name="系统",
                content=f"已在「{proj.name}」开启新对话 · 首次请 @ 指定员工，后续不 @ 自动延续上次员工",
                timestamp=now_iso(),
            )
            self.store.append_message(sys_msg)
            self._refresh_project_tree()
            self.remote_bridge.broadcast_event("conversation_created", {"project_id": proj.id, "conversation_id": conv.id})
            return {"ok": True, "conversation_id": conv.id, "title": conv.title}
        return self._call_on_ui(_work)

    def _remote_send_message(
        self,
        conv_id: str,
        text: str,
        attachments: list[str],
        dev: TrustedDevice,
        mode: str = "auto",
        voice_mode: bool = False,
    ) -> dict:
        def _work() -> dict:
            conv = self.store.get_conversation(conv_id)
            if conv is None:
                return {"ok": False, "error": "对话不存在"}
            proj = self.store.get_project(conv.project_id)
            if proj is None:
                return {"ok": False, "error": "项目不存在"}
            if not text and not attachments:
                return {"ok": False, "error": "消息内容不能为空"}
            self._mark_conversation_read(conv.id, broadcast=True)

            busy = self.orchestrator.is_conversation_busy(conv.id)
            active_members = self._get_active_members(proj)
            targets, _reason = self.orchestrator.resolve_targets(
                text, proj, conv, active_members, prefer_running=busy
            )
            if targets and not (proj.workdir and os.path.isdir(proj.workdir)):
                return {
                    "ok": False,
                    "error": f"项目工作目录不存在或暂不可访问：{proj.workdir or '（未设置）'}。请在电脑端重新选择该项目的工作目录后再试。",
                }
            if not targets:
                # First message without @: persist user message without invoking any AI model
                msg_dict = self._record_user_message_only(
                    proj, conv, text, attachments, meta=f"来自 {dev.device_name}"
                )
                return {
                    "ok": True,
                    "queued": False,
                    "no_reply": True,
                    "message": msg_dict,
                    "targets": [],
                }

            eff_mode = (mode or "auto").strip().lower()
            if busy and eff_mode == "queue":
                qitem = self.orchestrator.enqueue_turn(
                    conv.id, text, attachments, targets,
                    sender_meta=f"来自 {dev.device_name}",
                    voice_mode=bool(voice_mode),
                )
                return {
                    "ok": True,
                    "queued": True,
                    "queue_id": qitem.queue_id,
                    "queued_items": self.orchestrator.get_queued_turns(conv.id),
                    "targets": [t.name for t in targets],
                }

            want_steer = busy and eff_mode in ("steer", "parallel", "auto")
            msg_dict, action = self._commit_and_dispatch_user_message(
                proj,
                conv,
                text,
                attachments,
                targets,
                steer=want_steer,
                sender_meta=f"来自 {dev.device_name}",
                voice_mode=bool(voice_mode),
            )
            return {
                "ok": True,
                "queued": False,
                "action": action,
                "steered": action in ("live_steer", "restart_steer"),
                "live_steered": action == "live_steer",
                "parallel": action == "parallel",
                "message": msg_dict,
                "targets": [t.name for t in targets],
                "running_employee_ids": self.orchestrator.get_running_employee_ids(conv.id),
            }
        return self._call_on_ui(_work)

    def _remote_queue_action(self, conv_id: str, action: str, queue_id: str) -> dict:
        def _work() -> dict:
            if action == "cancel":
                ok = self.orchestrator.cancel_queued(conv_id, queue_id)
                return {"ok": ok, "queued": self.orchestrator.get_queued_turns(conv_id)}
            if action == "promote":
                ok = self._execute_queued_turn(conv_id, queue_id=queue_id, steer=True)
                return {"ok": ok, "queued": self.orchestrator.get_queued_turns(conv_id)}
            return {"ok": False, "error": f"不支持的队列操作: {action}"}
        return self._call_on_ui(_work)

    def _remote_get_external_list(self, engine: str, query: str, force_refresh: bool) -> dict:
        # Pure read-only local disk scan — runs straight on HTTP worker thread without blocking Tk UI!
        items = list_external_conversations(
            engine=engine or "all",
            query=query or "",
            limit=120,
            force_refresh=bool(force_refresh),
        )
        groups = group_external_by_project(items)
        return {"ok": True, "projects": groups, "total": len(items)}

    def _remote_open_external(self, payload: dict) -> dict:
        return self._call_on_ui(lambda: self._open_or_import_external_conversation(payload))

    def _remote_query_quota(self, emp_id: str) -> dict:
        def start() -> Future[QuotaReport]:
            emp = self.store.get_employee(emp_id)
            if emp is None or emp.engine not in self._quota_labels:
                raise ValueError("该员工不支持额度查询")
            return self._start_quota_query(emp.engine)

        try:
            result = self._call_on_ui(start)
            return result.result(timeout=50).mobile_payload()
        except TimeoutError:
            return {"ok": False, "error": "额度查询超时，请稍后刷新"}
        except (ValueError, OSError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}

    def _remote_update_employee(self, emp_id: str, payload: dict) -> dict:
        def _work() -> dict:
            emp = self.store.get_employee(emp_id)
            if emp is None:
                return {"ok": False, "error": "员工不存在"}
            if emp.engine == "custom":
                return {"ok": False, "error": "自定义命令员工暂不支持快捷切换模型"}
            model_arg = str(payload["model"]) if "model" in payload and payload["model"] is not None else None
            effort_arg = str(payload["effort"]) if "effort" in payload and payload["effort"] is not None else None
            speed = payload.get("codex_speed")
            if "codex_speed" in payload and not isinstance(speed, str):
                return {"ok": False, "error": "无效的 Codex 速度设置"}
            try:
                updated = self._apply_employee_model_effort(
                    emp_id, model=model_arg, effort=effort_arg, codex_speed=speed, announce=True,
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if updated is None:
                return {"ok": False, "error": "更新员工配置失败"}
            return {"ok": True, "employee": self._serialize_employee_for_mobile(updated)}
        return self._call_on_ui(_work)

    def _remote_mark_read(self, conv_id: str) -> dict:
        def _work() -> dict:
            if not conv_id:
                return {"ok": False, "error": "缺少会话 ID"}
            self._mark_conversation_read(conv_id, broadcast=True)
            return {"ok": True, "conversation_id": conv_id, "unread": 0}
        return self._call_on_ui(_work)

    def _remote_stop_conversation(self, conv_id: str) -> dict:
        self.orchestrator.stop_conversation(conv_id)
        return {"ok": True}

    def _remote_retry_message(self, conv_id: str, msg_id: str) -> dict:
        def _work() -> dict:
            conv = self.store.get_conversation(conv_id)
            if conv is None:
                return {"ok": False, "error": "对话不存在"}
            proj = self.store.get_project(conv.project_id)
            if proj is None:
                return {"ok": False, "error": "项目不存在"}
            if not (proj.workdir and os.path.isdir(proj.workdir)):
                return {
                    "ok": False,
                    "error": f"项目工作目录不存在或暂不可访问：{proj.workdir or '（未设置）'}。请在电脑端重新选择该项目的工作目录后再试。",
                }
            msgs = self.store.get_messages(conv.id)
            target_msg = next((m for m in msgs if m.id == msg_id), None)
            if target_msg is None:
                return {"ok": False, "error": "消息不存在"}
            emp = self.store.get_employee(target_msg.sender_id)
            if emp is None:
                return {"ok": False, "error": "员工不存在"}
            last_user = next((m for m in reversed(msgs) if m.sender_type == "user"), None)
            retry_voice = bool(last_user and "朗读" in (last_user.meta or ""))
            self.orchestrator.dispatch(
                project=proj,
                conversation=conv,
                user_text=last_user.content if last_user else "",
                attachments=last_user.attachments if last_user else [],
                active_members=self._get_active_members(proj),
                history_snapshot=msgs,
                settings=self.store.settings,
                explicit_targets=[emp],
                voice_mode=retry_voice,
            )
            if conv.id == self.active_conv_id:
                self._update_composer_controls()
            return {"ok": True}
        return self._call_on_ui(_work)

    def _remote_get_allowed_dirs(self, conv_id: str) -> list[str]:
        def _work() -> list[str]:
            conv = self.store.get_conversation(conv_id) if conv_id else None
            if conv is not None:
                proj = self.store.get_project(conv.project_id)
                if proj is not None:
                    return proj.all_workdirs
            out: list[str] = []
            for p in self.store.projects:
                for d in p.all_workdirs:
                    if d not in out:
                        out.append(d)
            return out
        return self._call_on_ui(_work)

    # ------------------------------------------------------------------
    # System Tray Resident Lifecycle
    # ------------------------------------------------------------------
    def _init_tray(self) -> None:
        if sys.platform != "win32":
            return
        try:
            ico = get_app_icon_ico()
            tray = WindowsTrayIcon(
                tooltip="AI 员工工作台",
                icon_path=ico if ico.is_file() else None,
                on_show=lambda: self._ui_calls.put(self._restore_from_tray),
                on_hide=lambda: self._ui_calls.put(self._hide_to_tray),
                on_quit=lambda: self._ui_calls.put(self._quit_app),
                is_window_visible=self._is_window_visible_threadsafe,
                on_notification_click=lambda cid: self._ui_calls.put(
                    lambda c=cid: self._open_from_desktop_notification(c)
                ),
            )
            if tray.start():
                self.tray = tray
                atexit.register(self._cleanup_tray_atexit)
            else:
                tray.stop()
        except Exception:
            self.tray = None

    @staticmethod
    def _clean_notification_preview(raw: str) -> str:
        from .storage import _clean_preview_text
        txt = _clean_preview_text(raw)
        return txt[:120] + ("…" if len(txt) > 120 else "")

    def _is_window_foreground_now(self) -> bool:
        if self._hidden_to_tray or self._quitting or not self.root.winfo_exists():
            return False
        try:
            if self.root.state() in ("withdrawn", "iconic"):
                return False
        except tk.TclError:
            return False
        hwnd = self._get_root_wrapper_hwnd()
        return is_window_foreground(hwnd) if hwnd else False

    def _is_pc_viewing_conv(self, conv_id: str) -> bool:
        return (
            bool(conv_id)
            and self._is_window_foreground_now()
            and self.active_page == "chats"
            and conv_id == self.active_conv_id
        )

    def _mark_conversation_read(self, conv_id: str, *, broadcast: bool = True, refresh_tree: bool = True) -> bool:
        if not conv_id:
            return False
        conv = self.store.get_conversation(conv_id)
        if conv is None or not conv.unread:
            return False
        conv.unread = 0
        self.store.update_conversation(conv)
        if refresh_tree:
            self._refresh_project_tree()
        if broadcast and getattr(self, "remote_bridge", None) is not None:
            self.remote_bridge.broadcast_event(
                "conv_read",
                {"conversation_id": conv.id, "unread": 0},
            )
        return True

    def _on_root_focus_in(self, event=None) -> None:
        if event is not None and event.widget is not self.root:
            return
        if self._hidden_to_tray or self._quitting:
            return
        if self.active_page == "chats" and self.active_conv_id:
            self._mark_conversation_read(self.active_conv_id, broadcast=True)

    def _maybe_show_desktop_notification(self, conv: Conversation, title: str, body: str) -> None:
        if self._quitting or not getattr(self.store.settings, "desktop_notify", True):
            return
        tray = getattr(self, "tray", None)
        if tray is None or not tray.active:
            return
        # Skip noisy popups only when the user is actively looking at this exact conversation in the foreground.
        if self._is_pc_viewing_conv(conv.id):
            return
        tray.show_notification(title, body, payload=conv.id)

    def _open_from_desktop_notification(self, conv_id: str) -> None:
        if self._quitting or not self.root.winfo_exists():
            return
        self._restore_from_tray()
        if self.active_page != "chats":
            self._switch_page("chats")
        if conv_id and self.store.get_conversation(conv_id) is not None:
            self._select_conversation(conv_id)
            self._mark_conversation_read(conv_id, broadcast=True)

    def _stop_tray(self) -> None:
        tray = getattr(self, "tray", None)
        self.tray = None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass

    def _cleanup_tray_atexit(self) -> None:
        self._stop_tray()
        guard = getattr(self, "_instance_guard", None)
        self._instance_guard = None
        if guard is not None:
            try:
                guard.release()
            except Exception:
                pass

    def _get_root_wrapper_hwnd(self) -> int:
        if sys.platform != "win32" or not self.root.winfo_exists():
            return 0
        chrome = getattr(self, "chrome", None)
        if chrome is not None and getattr(chrome, "attached", False) and getattr(chrome, "hwnd", None):
            try:
                if chrome.u.IsWindow(chrome.hwnd):
                    return int(chrome.hwnd)
            except Exception:
                pass
        try:
            client = int(self.root.winfo_id())
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.GetParent.argtypes = [ctypes.wintypes.HWND]
            u32.GetParent.restype = ctypes.wintypes.HWND
            parent = u32.GetParent(client)
            return int(parent or client)
        except Exception:
            return 0

    def _is_window_visible_threadsafe(self) -> bool:
        if self._hidden_to_tray or self._quitting:
            return False
        chrome = getattr(self, "chrome", None)
        hwnd = getattr(chrome, "hwnd", None) if chrome is not None else None
        if hwnd:
            try:
                return bool(chrome.u.IsWindowVisible(hwnd))
            except Exception:
                pass
        return True

    @staticmethod
    def _set_dwm_cloak(hwnd: int, on: bool) -> None:
        if sys.platform != "win32" or not hwnd:
            return
        try:
            dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
            dwm.DwmSetWindowAttribute.argtypes = [
                ctypes.wintypes.HWND,
                ctypes.wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.wintypes.DWORD,
            ]
            val = ctypes.c_int(1 if on else 0)
            dwm.DwmSetWindowAttribute(hwnd, 13, ctypes.byref(val), 4)
        except Exception:
            pass

    def _hide_to_tray(self) -> None:
        if self._quitting or not self.root.winfo_exists():
            return
        self._close_mention_popup()
        self._close_emp_quick_switcher()
        tip = getattr(self.root, "_tkwebui_active_tooltip", None)
        if tip is not None:
            try:
                tip.hide()
            except Exception:
                pass

        hwnd = self._get_root_wrapper_hwnd()
        was_zoomed = False
        if hwnd:
            was_zoomed = is_window_maximized(hwnd)
        else:
            try:
                was_zoomed = self.root.state() == "zoomed"
            except tk.TclError:
                was_zoomed = False
        self._tray_restore_zoomed = was_zoomed

        chrome = getattr(self, "chrome", None)
        if chrome is not None:
            try:
                chrome.paint_control("close", False)
            except Exception:
                pass

        self._hidden_to_tray = True
        try:
            self.root.withdraw()
        except tk.TclError:
            pass

    def _restore_from_tray(self) -> None:
        if self._quitting or not self.root.winfo_exists():
            return
        chrome = getattr(self, "chrome", None)
        try:
            st = self.root.state()
        except tk.TclError:
            return
        was_hidden = self._hidden_to_tray or st == "withdrawn"
        self._hidden_to_tray = False

        if was_hidden:
            cloaked_hwnds: list[int] = []
            try:
                old_hwnd = self._get_root_wrapper_hwnd()
                if old_hwnd:
                    self._set_dwm_cloak(old_hwnd, True)
                    cloaked_hwnds.append(old_hwnd)
                self.root.deiconify()
                if self._tray_restore_zoomed:
                    self.root.state("zoomed")
                self.root.update()
                if chrome is not None:
                    if not getattr(chrome, "attached", False):
                        chrome.attach()
                    chrome.refresh_cache()
                    chrome.paint_control("close", False)
                    chrome.paint_control("maximize", False)
                new_hwnd = self._get_root_wrapper_hwnd()
                if new_hwnd and new_hwnd not in cloaked_hwnds:
                    cloaked_hwnds.append(new_hwnd)
            finally:
                for h in cloaked_hwnds:
                    self._set_dwm_cloak(h, False)
        elif st == "iconic":
            hwnd = self._get_root_wrapper_hwnd()
            if hwnd and sys.platform == "win32":
                bring_window_to_front(hwnd, keep_topmost=bool(getattr(chrome, "pinned", False)))
            else:
                try:
                    self.root.deiconify()
                except tk.TclError:
                    pass
            self.root.update_idletasks()
            if chrome is not None:
                chrome.refresh_cache()

        hwnd = self._get_root_wrapper_hwnd()
        keep_topmost = bool(getattr(chrome, "pinned", False))
        if hwnd and sys.platform == "win32":
            bring_window_to_front(hwnd, keep_topmost=keep_topmost)
        try:
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            pass
        if chrome is not None:
            try:
                chrome.schedule_cache()
            except Exception:
                pass
        self._force_clean_redraw()
        if self.active_page == "chats" and self.active_conv_id:
            self._mark_conversation_read(self.active_conv_id, broadcast=True)
        if self._interaction_queue:
            self.root.after(20, self._pump_interaction_queue)

    def _on_close(self) -> None:
        if self.tray is not None and self.tray.active:
            self._hide_to_tray()
            return
        self._quit_app()

    def _quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._stop_tray()
        for attr in ("_poll_job", "_resize_job", "_stream_flush_job"):
            job = getattr(self, attr, None)
            if job is not None:
                setattr(self, attr, None)
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
        self._close_all_interactions()
        self._close_mention_popup()
        self._close_emp_quick_switcher()
        try:
            self.root.withdraw()
        except tk.TclError:
            pass
        self.remote_bridge.stop()
        for token, _ in self._quota_jobs.values():
            token.cancel()
        self.orchestrator.stop_all()
        self.store.close()
        if hasattr(self, "chrome"):
            self.chrome.detach()
        guard = getattr(self, "_instance_guard", None)
        self._instance_guard = None
        if guard is not None:
            try:
                guard.release()
            except Exception:
                pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
