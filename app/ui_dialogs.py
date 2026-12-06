"""Dialogs, image preview modal, minimal multi-folder new project dialog, and floating @mention popup."""
from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk
from typing import Callable

from tkwebui import (
    PALETTE,
    Card,
    Dropdown,
    ImageViewer,
    Modal,
    PlaceholderEntry,
    ResultDialog,
    ScrollArea,
    Tooltip,
    notify,
)

from .engines import LocalEngineProfile, detect_local_cli_profile, format_effort_label
from .external_history import group_external_by_project, list_external_conversations
from .models import ENGINE_META, Employee, new_id
from .paths import create_managed_workspace_dir, get_app_dir
from .ui_chat_area import open_path_default, reveal_in_explorer
from .ui_icons import make_avatar, vector_icon


PRESET_COLORS = [
    "#4F46E5",
    "#0F766E",
    "#C26D1F",
    "#2563EB",
    "#07C160",
    "#9333EA",
    "#DC2626",
    "#475569",
]

PERMISSION_LABELS = [
    ("inherit", "跟随引擎默认"),
    ("default", "默认确认"),
    ("accept_edit", "自动应用编辑"),
    ("plan", "仅规划 (Plan)"),
    ("full_auto", "全自动免确认"),
]


def _run_native_dialog_in_modal(modal: Modal, dialog_fn: Callable, **kwargs):
    """Run a native Tk filedialog from inside a tkwebui.Modal without losing Z-order or grab."""
    if modal._closed:
        return ""
    try:
        modal.grab_release()
    except tk.TclError:
        pass
    try:
        return dialog_fn(parent=modal, **kwargs)
    finally:
        if not modal._closed and modal.winfo_exists():
            try:
                if modal.mask.winfo_exists():
                    modal.mask.attributes("-topmost", True)
                    modal.mask.lift()
                modal.attributes("-topmost", True)
                modal.lift()
                modal.update_idletasks()
                if not getattr(modal, "_host_topmost", False):
                    if modal.mask.winfo_exists():
                        modal.mask.attributes("-topmost", False)
                    modal.attributes("-topmost", False)
                    if modal.mask.winfo_exists():
                        modal.mask.lift(modal.host)
                    modal.lift(modal.mask if modal.mask.winfo_exists() else modal.host)
                modal.grab_set()
                modal.focus_force()
            except tk.TclError:
                pass


def _refresh_placeholder(entry: PlaceholderEntry | None) -> None:
    if entry is None:
        return
    ctrl = getattr(entry, "_placeholder", None) or getattr(entry, "_tkwebui_placeholder", None)
    if ctrl is not None and not getattr(ctrl, "closed", False):
        try:
            ctrl.refresh()
        except Exception:
            pass


class ImagePreviewDialog(Modal):
    """Zoomable in-app image preview modal powered by tkwebui.ImageViewer."""

    def __init__(self, master: tk.Misc, image_path: str) -> None:
        self._image_path = image_path
        super().__init__(master, f"图片预览 · {Path(image_path).name}", width=860, height=640)
        px = lambda n: max(1, round(n * self.scale))

        self.viewer = ImageViewer(self.body, height=450)
        self.viewer.pack(fill="both", expand=True)
        self.viewer.load(image_path)

        ttk.Button(
            self.actions,
            text="打开所在文件夹",
            command=lambda: reveal_in_explorer(self._image_path),
        ).pack(side="left")
        ttk.Button(
            self.actions,
            text="系统默认程序打开",
            command=lambda: open_path_default(self._image_path),
        ).pack(side="left", padx=(px(8), 0))
        self.primary.configure(text="关闭", command=self.close)


class MentionPopup(tk.Toplevel):
    """Floating WeChat-style @mention autocomplete popup above composer."""

    def __init__(
        self,
        host: tk.Misc,
        items: list[tuple[str, str, str, str, str]],  # (insert_text, title, subtitle, color, image_path)
        x: int,
        y: int,
        on_pick: Callable[[str], None],
    ) -> None:
        self.host = host.winfo_toplevel()
        self.on_pick = on_pick
        self.items = list(items)
        self.cursor = 0
        self._closed = False
        self.scale = self.host.winfo_fpixels("1i") / 96.0
        self.px = lambda n: max(1, round(n * self.scale))
        self.corner_radius = 6
        self._region_size = None
        self._photos: list[tk.PhotoImage] = []
        self._rows: list[tuple[tk.Frame, list[tk.Widget]]] = []

        super().__init__(self.host)
        self.withdraw()
        self.overrideredirect(True)
        self.transient(self.host)
        self.configure(background=PALETTE["bg"])

        card = Card(self, padding=5, border_color="#CFD5DF")
        card.pack(fill="both", expand=True, padx=1, pady=1)

        self.list_frame = tk.Frame(card, bg=PALETTE["bg"])
        self.list_frame.pack(fill="both", expand=True)

        av_sz = self.px(24)
        for idx, (insert_text, title, subtitle, color, img_path) in enumerate(self.items):
            row = tk.Frame(self.list_frame, bg=PALETTE["bg"], padx=self.px(8), pady=self.px(5), cursor="hand2")
            row.pack(fill="x", pady=1)
            av = make_avatar(self, title[:2], color, size=av_sz, radius=self.px(5), image_path=img_path)
            self._photos.append(av)
            w_av = tk.Label(row, image=av, bg=PALETTE["bg"], borderwidth=0)
            w_av.pack(side="left", padx=(0, self.px(8)))
            w_title = tk.Label(
                row,
                text=title,
                bg=PALETTE["bg"],
                fg=PALETTE["fg"],
                font=("Microsoft YaHei UI", 9, "bold"),
                anchor="w",
            )
            w_title.pack(side="left")
            w_sub = tk.Label(
                row,
                text=subtitle,
                bg=PALETTE["bg"],
                fg=PALETTE["muted"],
                font=("Microsoft YaHei UI", 8),
                anchor="e",
            )
            w_sub.pack(side="right", padx=(self.px(12), 0))
            widgets = [row, w_av, w_title, w_sub]
            for w in widgets:
                w.bind("<Enter>", lambda _e, i=idx: self.highlight(i))
                w.bind("<ButtonPress-1>", lambda _e, i=idx: self.pick(i))
            self._rows.append((row, widgets))

        self.update_idletasks()
        w = max(self.px(240), self.winfo_reqwidth())
        h = min(self.px(280), self.winfo_reqheight())
        top_y = max(12, y - h - self.px(6))
        self.geometry(f"{w}x{h}+{int(x)}+{int(top_y)}")
        self.attributes("-topmost", True)
        self.deiconify()
        self.update_idletasks()
        Modal.round_corners(self)
        self.highlight(0)

    def highlight(self, index: int) -> None:
        if not self._rows or self._closed:
            return
        index = index % len(self._rows)
        self.cursor = index
        for idx, (_row, widgets) in enumerate(self._rows):
            bg = "#E8F7EE" if idx == index else PALETTE["bg"]
            for w in widgets:
                w.configure(bg=bg)

    def move(self, delta: int) -> None:
        if self._rows and not self._closed:
            self.highlight(self.cursor + delta)

    def pick_current(self) -> None:
        self.pick(self.cursor)

    def pick(self, index: int) -> None:
        if self._closed or not (0 <= index < len(self.items)):
            return
        val = self.items[index][0]
        self.close()
        self.on_pick(val)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            super().destroy()
        except tk.TclError:
            pass


class NewProjectDialog(ResultDialog):
    """Minimal modal dialog for creating a project: ONLY project name and one or more folders."""

    def __init__(self, master: tk.Misc) -> None:
        super().__init__(master, "新建项目", width=520, height=430)
        self.px = lambda n: max(1, round(n * self.scale))
        px = self.px

        self.name_var = tk.StringVar(value="")
        self.folders: list[str] = []

        ttk.Label(self.body, text="项目名称", style="Strong.TLabel").pack(anchor="w", pady=(0, px(5)))
        self.name_entry = PlaceholderEntry(
            self.body,
            textvariable=self.name_var,
            placeholder="填写项目名（留空默认取第一个文件夹名）",
        )
        self.name_entry.pack(fill="x", pady=(0, px(14)))
        self.name_entry.bind("<Return>", lambda _e: self._submit())
        self.initial_focus = self.name_entry

        hdr = ttk.Frame(self.body)
        hdr.pack(fill="x", pady=(0, px(6)))
        ttk.Label(hdr, text="项目文件夹（可添加多个）", style="Strong.TLabel").pack(side="left")
        ttk.Button(
            hdr,
            text="+ 添加文件夹",
            command=self._add_folder,
            padding=(px(10), px(3)),
        ).pack(side="right")

        list_shell = tk.Frame(
            self.body,
            bg="#F8F9FB",
            highlightbackground="#DCE1E8",
            highlightthickness=1,
            height=px(188),
        )
        list_shell.pack(fill="x", pady=(0, px(4)))
        list_shell.pack_propagate(False)

        self.list_scroll = ScrollArea(list_shell)
        self.list_scroll.canvas.configure(background="#F8F9FB")
        self.list_scroll.pack(fill="both", expand=True)
        self.list_card = tk.Frame(self.list_scroll.body, bg="#F8F9FB", padx=px(8), pady=px(8))
        self.list_card.pack(fill="both", expand=True)

        self._render_folders()

        self.primary.configure(text="创建项目", command=self._submit)
        self.secondary.pack(side="right", padx=px(8))

    def _render_folders(self) -> None:
        for child in self.list_card.winfo_children():
            child.destroy()
        px = self.px

        if not self.folders:
            tk.Label(
                self.list_card,
                text="暂未选择本地文件夹\n点击右上角「+ 添加文件夹」可绑定一个或多个目录；\n如直接创建，将在 data/workspaces 下自动新建隔离目录。",
                bg="#F8F9FB",
                fg=PALETTE["muted"],
                font=("Microsoft YaHei UI", 9),
                justify="left",
                anchor="nw",
            ).pack(fill="both", expand=True, padx=px(4), pady=px(6))
            self.list_scroll.schedule()
            return

        for idx, folder in enumerate(self.folders):
            row = tk.Frame(self.list_card, bg="#FFFFFF", padx=px(8), pady=px(6))
            row.pack(fill="x", pady=(0, px(5)))

            tag_text = "主目录" if idx == 0 else f"附加 {idx}"
            tag_bg = "#E6F7ED" if idx == 0 else "#EEF2F6"
            tag_fg = "#068A45" if idx == 0 else "#4B5563"
            tk.Label(
                row,
                text=tag_text,
                bg=tag_bg,
                fg=tag_fg,
                font=("Microsoft YaHei UI", 8, "bold"),
                padx=px(5),
                pady=px(1),
            ).pack(side="left", padx=(0, px(8)))

            rm = tk.Label(
                row,
                text="×",
                bg="#FFFFFF",
                fg="#9AA2AE",
                font=("Microsoft YaHei UI", 10, "bold"),
                padx=px(4),
                cursor="hand2",
            )
            rm.pack(side="right")
            rm.bind("<Button-1>", lambda _e, p=folder: self._remove_folder(p))
            Tooltip(rm, "移除此文件夹")

            if idx > 0:
                up = tk.Label(
                    row,
                    text="设为主",
                    bg="#FFFFFF",
                    fg="#087DFF",
                    font=("Microsoft YaHei UI", 8),
                    padx=px(5),
                    cursor="hand2",
                )
                up.pack(side="right")
                up.bind("<Button-1>", lambda _e, p=folder: self._promote_folder(p))
                Tooltip(up, "将此文件夹设为主工作目录")

            display = folder if len(folder) <= 42 else f"…{folder[-40:]}"
            path_lbl = tk.Label(
                row,
                text=display,
                bg="#FFFFFF",
                fg=PALETTE["fg"],
                font=("Microsoft YaHei UI", 9),
                anchor="w",
            )
            path_lbl.pack(side="left", fill="x", expand=True)
            Tooltip(path_lbl, folder)

        self.list_scroll.schedule()

    def _promote_folder(self, path: str) -> None:
        if path in self.folders:
            self.folders.remove(path)
            self.folders.insert(0, path)
            self._render_folders()

    def _add_folder(self) -> None:
        init_dir = str(Path(self.folders[-1]).parent) if self.folders else None
        kwargs = {"title": "选择项目文件夹（可多次添加）"}
        if init_dir:
            kwargs["initialdir"] = init_dir
        chosen = _run_native_dialog_in_modal(self, filedialog.askdirectory, **kwargs)
        if not chosen:
            return
        resolved = str(Path(chosen).resolve())
        if Path(resolved) == get_app_dir().resolve():
            notify(self, "不建议直接选择本软件程序根目录。", kind="warning")
            return
        if resolved in self.folders:
            notify(self, "该文件夹已在列表中。", kind="info")
            return
        self.folders.append(resolved)
        if not self.name_var.get().strip():
            self.name_var.set(Path(resolved).name or "新项目")
            _refresh_placeholder(self.name_entry)
        self._render_folders()

    def _remove_folder(self, path: str) -> None:
        if path in self.folders:
            self.folders.remove(path)
        self._render_folders()

    def _submit(self) -> None:
        name = self.name_var.get().strip()
        if not self.folders:
            if not name:
                notify(self, "请填写项目名称或至少添加一个项目文件夹。", kind="warning")
                return
            primary = str(create_managed_workspace_dir(name))
            extras: list[str] = []
        else:
            primary = self.folders[0]
            extras = self.folders[1:]
            if not name:
                name = Path(primary).name or "新项目"

        self.accept(
            {
                "name": name,
                "workdir": primary,
                "extra_workdirs": extras,
            }
        )


class EmployeeEditorDialog(ResultDialog):
    """Modal dialog for editing employee profile (no roles/system prompts) or adding a custom CLI employee."""

    def __init__(
        self,
        master: tk.Misc,
        employee: Employee | None = None,
        profiles: dict[str, LocalEngineProfile] | None = None,
    ) -> None:
        self._editing = employee
        self._profiles = profiles or {}
        title = f"编辑 · {employee.name}" if employee else "新增自定义 AI 员工"
        super().__init__(master, title, width=540, height=520)

        self.px = lambda n: max(1, round(n * self.scale))
        px = self.px

        eng_options = [
            ("antigravity", "Antigravity"),
            ("codex", "Codex"),
            ("claude", "Claude Code"),
            ("deepseek", "DeepSeek Harness (dsh)"),
            ("custom", "自定义 CLI"),
        ]
        self._eng_label_to_key = {lbl: key for key, lbl in eng_options}
        self._eng_key_to_label = {key: lbl for key, lbl in eng_options}
        self._perm_label_to_key = {lbl: key for key, lbl in PERMISSION_LABELS}
        self._perm_key_to_label = {key: lbl for key, lbl in PERMISSION_LABELS}

        init_eng = employee.engine if employee else "custom"
        self.name_var = tk.StringVar(value=employee.name if employee else "")
        self.initials_var = tk.StringVar(value=employee.initials if employee else "AI")
        self.engine_var = tk.StringVar(value=self._eng_key_to_label.get(init_eng, "自定义 CLI"))
        self.model_var = tk.StringVar(value="")
        self.effort_var = tk.StringVar(value="")
        perm_key = (employee.permission_mode or "inherit") if employee else "inherit"
        self.perm_var = tk.StringVar(value=self._perm_key_to_label.get(perm_key, "跟随引擎默认"))
        self.extra_var = tk.StringVar(value=employee.extra_args if employee else "")
        self.color_var = tk.StringVar(value=employee.color if employee else PRESET_COLORS[0])
        self.avatar_var = tk.StringVar(value=employee.avatar_path if employee else "")

        self._model_label_to_val: dict[str, str] = {}
        self._effort_label_to_val: dict[str, str] = {}

        top_grid = ttk.Frame(self.body)
        top_grid.pack(fill="x", pady=(0, px(12)))
        top_grid.columnconfigure(0, weight=2)
        top_grid.columnconfigure(1, weight=1)

        ttk.Label(top_grid, text="名称（用于 @ 点名）", style="Strong.TLabel").grid(row=0, column=0, sticky="w", pady=(0, px(4)))
        name_entry = PlaceholderEntry(top_grid, textvariable=self.name_var, placeholder="例如：Gemini")
        name_entry.grid(row=1, column=0, sticky="ew", padx=(0, px(8)))
        self.initial_focus = name_entry

        ttk.Label(top_grid, text="简称（无图时回退）", style="Strong.TLabel").grid(row=0, column=1, sticky="w", pady=(0, px(4)))
        ttk.Entry(top_grid, textvariable=self.initials_var).grid(row=1, column=1, sticky="ew")

        eng_grid = ttk.Frame(self.body)
        eng_grid.pack(fill="x", pady=(0, px(12)))
        eng_grid.columnconfigure(0, weight=1)
        eng_grid.columnconfigure(1, weight=1)

        ttk.Label(eng_grid, text="底层引擎", style="Strong.TLabel").grid(row=0, column=0, sticky="w", pady=(0, px(4)))
        if employee and employee.is_builtin:
            tk.Label(
                eng_grid,
                text=self._eng_key_to_label.get(employee.engine, employee.engine),
                bg="#F3F4F6",
                fg="#4B5563",
                font=("Microsoft YaHei UI", 9),
                anchor="w",
                padx=px(10),
                pady=px(6),
            ).grid(row=1, column=0, sticky="ew", padx=(0, px(8)))
        else:
            Dropdown(
                eng_grid,
                [lbl for _, lbl in eng_options],
                variable=self.engine_var,
                command=lambda _v: self._rebuild_model_effort_row(),
            ).grid(row=1, column=0, sticky="ew", padx=(0, px(8)))

        ttk.Label(eng_grid, text="权限模式", style="Strong.TLabel").grid(row=0, column=1, sticky="w", pady=(0, px(4)))
        Dropdown(eng_grid, [lbl for _, lbl in PERMISSION_LABELS], variable=self.perm_var).grid(
            row=1, column=1, sticky="ew"
        )

        self.me_grid = ttk.Frame(self.body)
        self.me_grid.pack(fill="x", pady=(0, px(12)))
        self.me_grid.columnconfigure(0, weight=1)
        self.me_grid.columnconfigure(1, weight=1)
        self._rebuild_model_effort_row(
            init_model=employee.model if employee else "",
            init_effort=employee.reasoning_effort if employee else "",
        )

        ttk.Label(self.body, text="自定义头像（留空默认使用官方标志图标）", style="Strong.TLabel").pack(
            anchor="w", pady=(0, px(4))
        )
        av_row = ttk.Frame(self.body)
        av_row.pack(fill="x", pady=(0, px(12)))
        self.avatar_entry = PlaceholderEntry(av_row, textvariable=self.avatar_var, placeholder="留空自动使用官方标志图标")
        self.avatar_entry.pack(
            side="left", fill="x", expand=True, padx=(0, px(6))
        )
        ttk.Button(
            av_row,
            image=vector_icon(self, "folder", px(15), color=PALETTE["muted"]),
            command=self._pick_avatar,
            padding=(px(8), px(5)),
        ).pack(side="left")

        extra_lbl = "自定义命令模板（支持 {prompt} / {cwd}）" if init_eng == "custom" else "额外 CLI 参数（可选）"
        ttk.Label(self.body, text=extra_lbl, style="Strong.TLabel").pack(anchor="w", pady=(0, px(4)))
        PlaceholderEntry(self.body, textvariable=self.extra_var, placeholder="可选，留空按本机默认配置运行").pack(
            fill="x", pady=(0, px(8))
        )

        self.primary.configure(text="保存", command=self._submit)
        self.secondary.pack(side="right", padx=px(8))

    def _current_engine(self) -> str:
        if self._editing and self._editing.is_builtin:
            return self._editing.engine
        return self._eng_label_to_key.get(self.engine_var.get(), "custom")

    def _rebuild_model_effort_row(self, init_model: str | None = None, init_effort: str | None = None) -> None:
        for child in self.me_grid.winfo_children():
            child.destroy()
        px = self.px
        eng = self._current_engine()
        profile = self._profiles.get(eng) or detect_local_cli_profile(eng)

        cur_model = init_model if init_model is not None else self._model_label_to_val.get(self.model_var.get(), "")
        cur_effort = init_effort if init_effort is not None else self._effort_label_to_val.get(self.effort_var.get(), "")

        auto_m_lbl = f"跟随本机配置 ({profile.default_model})" if profile.default_model else "跟随本机配置"
        m_items = [auto_m_lbl]
        self._model_label_to_val = {auto_m_lbl: ""}
        for m in profile.models:
            m_items.append(m)
            self._model_label_to_val[m] = m
        if cur_model and cur_model not in self._model_label_to_val:
            m_items.append(cur_model)
            self._model_label_to_val[cur_model] = cur_model
        self.model_var.set(cur_model if cur_model else auto_m_lbl)

        ttk.Label(self.me_grid, text="模型", style="Strong.TLabel").grid(row=0, column=0, sticky="w", pady=(0, px(4)))
        if eng == "custom":
            PlaceholderEntry(self.me_grid, textvariable=self.model_var, placeholder="可选模型名").grid(
                row=1, column=0, sticky="ew", padx=(0, px(8))
            )
            self._model_label_to_val = {}
        else:
            Dropdown(
                self.me_grid,
                m_items,
                variable=self.model_var,
                command=lambda _v: self._rebuild_effort_only(),
            ).grid(row=1, column=0, sticky="ew", padx=(0, px(8)))

        ttk.Label(self.me_grid, text="思考强度", style="Strong.TLabel").grid(row=0, column=1, sticky="w", pady=(0, px(4)))
        self._effort_holder = ttk.Frame(self.me_grid)
        self._effort_holder.grid(row=1, column=1, sticky="ew")
        self._build_effort_dropdown(profile, cur_model, cur_effort)

    def _rebuild_effort_only(self) -> None:
        eng = self._current_engine()
        profile = self._profiles.get(eng) or detect_local_cli_profile(eng)
        cur_model = self._model_label_to_val.get(self.model_var.get(), "")
        cur_effort = self._effort_label_to_val.get(self.effort_var.get(), "")
        self._build_effort_dropdown(profile, cur_model, cur_effort)

    def _build_effort_dropdown(self, profile: LocalEngineProfile, model: str, cur_effort: str) -> None:
        for child in self._effort_holder.winfo_children():
            child.destroy()
        levels = profile.efforts_for_model(model)
        def_e = format_effort_label(profile.default_effort) if profile.default_effort else ""
        auto_e_lbl = f"跟随本机配置 ({def_e})" if def_e else "跟随本机配置"
        e_items = [auto_e_lbl]
        self._effort_label_to_val = {auto_e_lbl: ""}
        selected_lbl = auto_e_lbl
        for lv in levels:
            lbl = format_effort_label(lv)
            e_items.append(lbl)
            self._effort_label_to_val[lbl] = lv
            if lv == cur_effort:
                selected_lbl = lbl
        self.effort_var.set(selected_lbl)
        Dropdown(self._effort_holder, e_items, variable=self.effort_var).pack(fill="x")

    def _pick_avatar(self) -> None:
        chosen = _run_native_dialog_in_modal(
            self,
            filedialog.askopenfilename,
            title="选择员工头像图片",
            filetypes=[("图片文件", "*.png *.jpg *.jpeg *.webp *.bmp"), ("所有文件", "*.*")],
        )
        if chosen:
            self.avatar_var.set(chosen)
            _refresh_placeholder(self.avatar_entry)

    def _submit(self) -> None:
        name = self.name_var.get().strip().replace("@", "")
        if not name:
            notify(self, "请填写名称。", kind="warning")
            return
        eng_key = self._current_engine()
        perm_key = self._perm_label_to_key.get(self.perm_var.get(), "inherit")
        if perm_key == "inherit":
            perm_key = ""
        model_val = (
            self.model_var.get().strip()
            if eng_key == "custom"
            else self._model_label_to_val.get(self.model_var.get(), "")
        )
        effort_val = self._effort_label_to_val.get(self.effort_var.get(), "")
        initials = (self.initials_var.get().strip() or name[:2]).upper()[:2]
        emp = Employee(
            id=self._editing.id if self._editing else new_id("emp"),
            name=name,
            role="",
            engine=eng_key,
            color=self.color_var.get() or ENGINE_META[eng_key]["color"],
            initials=initials,
            system_prompt="",
            model=model_val,
            reasoning_effort=effort_val,
            permission_mode=perm_key,
            enabled=self._editing.enabled if self._editing else True,
            extra_args=self.extra_var.get().strip(),
            avatar_path=self.avatar_var.get().strip(),
        )
        self.accept(emp)


class ExternalSessionsDialog(ResultDialog):
    """Modal browser for local Codex / Antigravity / Claude App & CLI projects and conversations."""

    def __init__(self, master: tk.Misc) -> None:
        super().__init__(master, "本机外部对话（Codex · Antigravity · Claude）", width=680, height=580)
        self.px = lambda n: max(1, round(n * self.scale))
        px = self.px

        self._engine_var = tk.StringVar(value="all")
        self._query_var = tk.StringVar(value="")
        self._filter_btns: dict[str, tk.Label] = {}
        self._loading = False

        # Keep filter bar & search fixed at top and give the list 100% of remaining vertical height
        self.area.pack_forget()
        content = ttk.Frame(self.shell)
        content.pack(fill="both", expand=True)

        top_bar = ttk.Frame(content)
        top_bar.pack(fill="x", pady=(0, px(8)))

        filters = [
            ("all", "全部"),
            ("codex", "Codex"),
            ("antigravity", "Antigravity"),
            ("claude", "Claude"),
        ]
        for key, label in filters:
            pill = tk.Label(
                top_bar,
                text=label,
                font=("Microsoft YaHei UI", 9, "bold"),
                padx=px(10),
                pady=px(4),
                cursor="hand2",
            )
            pill.pack(side="left", padx=(0, px(6)))
            pill.bind("<Button-1>", lambda _e, k=key: self._set_engine(k))
            self._filter_btns[key] = pill

        ttk.Button(
            top_bar,
            image=vector_icon(self, "refresh", px(14), color=PALETTE["muted"]),
            style="Quiet.TButton",
            command=lambda: self._load_async(force=True),
            padding=(px(6), px(4)),
        ).pack(side="right")

        self.search_entry = PlaceholderEntry(
            content,
            textvariable=self._query_var,
            placeholder="搜索项目名、文件夹路径或对话标题…",
        )
        self.search_entry.pack(fill="x", pady=(0, px(8)))
        self._query_var.trace_add("write", lambda *_: self._render_list())
        self.initial_focus = self.search_entry

        list_shell = tk.Frame(
            content,
            bg="#F8F9FB",
            highlightbackground="#DCE1E8",
            highlightthickness=1,
        )
        list_shell.pack(fill="both", expand=True)

        self.scroll = ScrollArea(list_shell)
        self.scroll.canvas.configure(background="#F8F9FB")
        self.scroll.pack(fill="both", expand=True)
        self.list_body = tk.Frame(self.scroll.body, bg="#F8F9FB", padx=px(8), pady=px(8))
        self.list_body.pack(fill="both", expand=True)

        self._all_items = []
        self.primary.configure(text="关闭", command=self.close)
        self.secondary.pack_forget()
        self._update_filter_pills()
        self._load_async(force=False)

    def _set_engine(self, eng: str) -> None:
        self._engine_var.set(eng)
        self._update_filter_pills()
        self._render_list()

    def _update_filter_pills(self) -> None:
        cur = self._engine_var.get()
        for key, lbl in self._filter_btns.items():
            if key == cur:
                lbl.configure(bg="#E6F7ED", fg="#068A45")
            else:
                lbl.configure(bg="#EEF1F5", fg="#4B5563")

    def _load_async(self, force: bool = False) -> None:
        if self._loading:
            return
        self._loading = True
        for child in self.list_body.winfo_children():
            child.destroy()
        tk.Label(
            self.list_body,
            text="正在扫描本机 Codex / Antigravity / Claude 对话列表…",
            bg="#F8F9FB",
            fg=PALETTE["muted"],
            font=("Microsoft YaHei UI", 9),
            pady=self.px(24),
        ).pack()

        import threading

        def _worker() -> None:
            items = list_external_conversations(engine="all", limit=180, force_refresh=force)
            if not self._closed and self.winfo_exists():
                self.after(0, lambda: self._on_loaded(items))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_loaded(self, items) -> None:
        self._loading = False
        self._all_items = list(items)
        self._render_list()

    def _render_list(self) -> None:
        if self._closed or not self.winfo_exists():
            return
        for child in self.list_body.winfo_children():
            child.destroy()
        px = self.px
        eng = self._engine_var.get()
        q = (self._query_var.get() or "").strip().lower()

        filtered = []
        for it in self._all_items:
            if eng != "all" and it.engine != eng:
                continue
            if q:
                hay = f"{it.title} {it.project_name} {it.workdir} {it.preview} {it.source_label}".lower()
                if q not in hay:
                    continue
            filtered.append(it)

        groups = group_external_by_project(filtered)
        if not groups:
            tk.Label(
                self.list_body,
                text="未找到匹配的本机对话",
                bg="#F8F9FB",
                fg=PALETTE["muted"],
                font=("Microsoft YaHei UI", 9),
                pady=px(24),
            ).pack()
            self.scroll.schedule()
            return

        eng_colors = {
            "codex": ("#CCFBF1", "#0F766E"),
            "antigravity": ("#EEF2FF", "#4F46E5"),
            "claude": ("#FEF3C7", "#B45309"),
        }

        for grp in groups[:40]:
            ebg, efg = eng_colors.get(grp["engine"], ("#EEF2F6", "#475569"))
            ghdr = tk.Frame(self.list_body, bg="#F8F9FB")
            ghdr.pack(fill="x", pady=(px(6), px(3)))
            tk.Label(
                ghdr,
                text=ENGINE_META.get(grp["engine"], {}).get("short", grp["engine"].upper()),
                bg=ebg,
                fg=efg,
                font=("Microsoft YaHei UI", 7, "bold"),
                padx=px(5),
                pady=px(1),
            ).pack(side="left", padx=(0, px(6)))
            tk.Label(
                ghdr,
                text=grp["name"],
                bg="#F8F9FB",
                fg="#1F242D",
                font=("Microsoft YaHei UI", 9, "bold"),
                anchor="w",
            ).pack(side="left")
            wd = grp.get("workdir") or ""
            if wd:
                short_wd = wd if len(wd) <= 44 else f"…{wd[-42:]}"
                wlbl = tk.Label(
                    ghdr,
                    text=short_wd,
                    bg="#F8F9FB",
                    fg="#8C939E",
                    font=("Microsoft YaHei UI", 8),
                    anchor="e",
                )
                wlbl.pack(side="right")
                Tooltip(wlbl, wd)

            for conv in grp["conversations"][:8]:
                row = tk.Frame(self.list_body, bg="#FFFFFF", padx=px(10), pady=px(7), cursor="hand2")
                row.pack(fill="x", pady=(0, px(4)))

                btn = ttk.Button(
                    row,
                    text="继续对话",
                    style="Primary.TButton",
                    command=lambda c=conv: self.accept(c),
                    padding=(px(10), px(3)),
                )
                btn.pack(side="right", padx=(px(8), 0))

                left = tk.Frame(row, bg="#FFFFFF")
                left.pack(side="left", fill="both", expand=True)

                top_l = tk.Frame(left, bg="#FFFFFF")
                top_l.pack(fill="x")
                tk.Label(
                    top_l,
                    text=conv.get("source_label") or grp["engine"],
                    bg=ebg,
                    fg=efg,
                    font=("Microsoft YaHei UI", 7, "bold"),
                    padx=px(4),
                ).pack(side="left", padx=(0, px(6)))
                tk.Label(
                    top_l,
                    text=conv.get("title") or "未命名对话",
                    bg="#FFFFFF",
                    fg="#111827",
                    font=("Microsoft YaHei UI", 9, "bold"),
                    anchor="w",
                ).pack(side="left", fill="x", expand=True)

                sub_parts = [conv.get("time_short") or ""]
                if conv.get("native_resumable"):
                    sub_parts.append("原生续聊")
                else:
                    sub_parts.append("导入历史续聊")
                if conv.get("model"):
                    sub_parts.append(conv["model"])
                tk.Label(
                    left,
                    text=" · ".join(p for p in sub_parts if p),
                    bg="#FFFFFF",
                    fg="#8C939E",
                    font=("Microsoft YaHei UI", 8),
                    anchor="w",
                ).pack(anchor="w", pady=(px(2), 0))

        self.scroll.schedule()
