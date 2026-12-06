"""Retained single-Canvas Harness-style Project -> Conversation tree sidebar (zero flicker)."""
from __future__ import annotations

from dataclasses import dataclass
import tkinter as tk
from tkinter import font as tkfont, ttk
from typing import Callable

from tkwebui import PALETTE, ThemedMenu

from .ui_icons import make_avatar, make_pill_bg, vector_icon


TREE_BG = "#F7F7F8"
PROJ_HOVER = "#ECEEF1"
CONV_HOVER = "#EAECEF"
CONV_SELECTED = "#E0E6EC"
CONV_PINNED = "#F1F2F4"


@dataclass
class ConversationNode:
    conv_id: str
    project_id: str
    title: str
    preview: str
    time_text: str
    pinned: bool
    unread: int
    busy: bool
    last_emp_initials: str = ""
    last_emp_color: str = "#07C160"
    last_emp_avatar: str = ""


@dataclass
class ProjectNode:
    project_id: str
    name: str
    folder_name: str
    workdir: str
    pinned: bool
    collapsed: bool
    conversations: list[ConversationNode]


class _FlatItem:
    def __init__(self, kind: str, y0: int, y1: int, project: ProjectNode, conv: ConversationNode | None = None) -> None:
        self.kind = kind  # "project" | "conv" | "empty"
        self.y0 = y0
        self.y1 = y1
        self.project = project
        self.conv = conv


class ProjectTreeCanvas(ttk.Frame):
    """Codex / Harness-style two-level Project -> Conversation sidebar on a single Canvas."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_select_conversation: Callable[[str], None],
        on_toggle_project: Callable[[str], None],
        on_new_conversation: Callable[[str], None],
        on_project_action: Callable[[str, str], None],
        on_conversation_action: Callable[[str, str], None],
        **kwargs,
    ) -> None:
        super().__init__(master, **kwargs)
        self.on_select_conversation = on_select_conversation
        self.on_toggle_project = on_toggle_project
        self.on_new_conversation = on_new_conversation
        self.on_project_action = on_project_action
        self.on_conversation_action = on_conversation_action

        self.scale = self.winfo_fpixels("1i") / 96.0
        self.px = lambda n: max(1, round(n * self.scale))

        self.proj_h = self.px(40)
        self.conv_h = self.px(54)
        self.empty_h = self.px(32)

        self.nodes: list[ProjectNode] = []
        self._flat: list[_FlatItem] = []
        self.active_conv_id: str = ""
        self._hover_idx: int | None = None
        self._hover_plus: bool = False
        self._last_cursor: str = ""
        self._draw_job: str | None = None
        self._draw_dirty: bool = True
        self._last_draw_w: int = 0
        self._last_total_h: int = 1
        self._last_data_sig: tuple | None = None
        self._elide_cache: dict[tuple[str, str, int], str] = {}
        self._conv_row_items: dict[str, tuple[int, int, int, int]] = {}  # conv_id -> (idx, bg_id, bar_id, title_id)
        self._photos: list[tk.PhotoImage] = []

        self._proj_font = tkfont.Font(root=self, family="Microsoft YaHei UI", size=9, weight="bold")
        self._conv_font = tkfont.Font(root=self, family="Microsoft YaHei UI", size=9)
        self._conv_bold = tkfont.Font(root=self, family="Microsoft YaHei UI", size=9, weight="bold")
        self._sub_font = tkfont.Font(root=self, family="Microsoft YaHei UI", size=8)
        self._badge_font = tkfont.Font(root=self, family="Microsoft YaHei UI", size=8, weight="bold")

        style = ttk.Style(self)
        style.configure("ProjTree.Vertical.TScrollbar", background=TREE_BG, troughcolor=TREE_BG)

        self.canvas = tk.Canvas(
            self,
            background=TREE_BG,
            highlightthickness=0,
            borderwidth=0,
            takefocus=True,
        )
        self.bar = ttk.Scrollbar(
            self,
            orient="vertical",
            command=self.canvas.yview,
            style="ProjTree.Vertical.TScrollbar",
        )
        # Managed explicitly by ProjectTreeCanvas._draw().
        self.bar._tkwebui_auto_hide = False
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)

        # Keep Tk font handles referenced by persistent offscreen items so WinFont/MeasureCache stay warm across redraws.
        for fnt in (self._proj_font, self._conv_font, self._conv_bold, self._sub_font, self._badge_font):
            self.canvas.create_text(-9999, -9999, text="A", font=fnt, state="hidden", tags=("_pin_font",))

        # Pre-cached reusable vector icons (never regenerated on hover or redraw).
        self._folder_ic = vector_icon(self, "folder", self.px(15), color="#687282")
        self._plus_ic = vector_icon(self, "plus", self.px(13), color="#4B5563")
        self._plus_active_ic = vector_icon(self, "plus", self.px(13), color="#07C160")
        self._chat_ic = vector_icon(self, "chat", self.px(15), color="#8B93A1")
        self._pin_ic = vector_icon(self, "pin", self.px(12), color="#9AA0AA")

        # Persistent O(1) hover overlay items — moved on <Motion> without touching row items!
        self._hover_rect_id = self.canvas.create_rectangle(0, 0, 0, 0, fill=PROJ_HOVER, outline="", state="hidden", tags=("_hover",))
        self._plus_bg_id = self.canvas.create_rectangle(0, 0, 0, 0, fill="#DFF5E8", outline="", state="hidden", tags=("_hover_plus",))
        self._plus_img_id = self.canvas.create_image(0, 0, image=self._plus_active_ic, anchor="center", state="hidden", tags=("_hover_plus",))

        self.canvas.bind("<Configure>", self._on_configure)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Button-1>", self._click)
        self.canvas.bind("<Button-3>", self._right_click)
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<Leave>", self._leave)
        self.bind("<Destroy>", self._cleanup, add="+")

    def set_data(self, nodes: list[ProjectNode], active_conv_id: str) -> None:
        sig = tuple(
            (
                p.project_id,
                p.name,
                p.pinned,
                p.collapsed,
                tuple(
                    (
                        c.conv_id,
                        c.title,
                        c.preview,
                        c.time_text,
                        c.pinned,
                        c.unread,
                        c.busy,
                        c.last_emp_initials,
                        c.last_emp_color,
                        c.last_emp_avatar,
                    )
                    for c in p.conversations
                ),
            )
            for p in nodes
        )
        if sig == self._last_data_sig:
            if active_conv_id != self.active_conv_id:
                self.set_active(active_conv_id)
            return
        self._last_data_sig = sig
        self.nodes = list(nodes)
        self.active_conv_id = active_conv_id
        self._rebuild_flat()
        self._draw_dirty = True
        self._schedule()

    def set_active(self, active_conv_id: str) -> None:
        """O(1) selection highlight switch without rebuilding any Canvas items."""
        old_id = self.active_conv_id
        if old_id == active_conv_id:
            return
        self.active_conv_id = active_conv_id
        if self._draw_dirty or not self._conv_row_items:
            self._schedule()
            return
        c = self.canvas
        for cid in (old_id, active_conv_id):
            info = self._conv_row_items.get(cid)
            if info is None:
                continue
            idx, bg_id, bar_id, title_id = info
            item = self._flat[idx] if 0 <= idx < len(self._flat) else None
            if item is None or item.conv is None:
                continue
            sel = cid == self.active_conv_id
            if sel:
                bg = CONV_SELECTED
            elif item.conv.pinned:
                bg = CONV_PINNED
            else:
                bg = ""
            if bg:
                c.itemconfigure(bg_id, fill=bg, state="normal")
            else:
                c.itemconfigure(bg_id, state="hidden")
            c.itemconfigure(bar_id, state="normal" if sel else "hidden")
            c.itemconfigure(title_id, font=self._conv_bold if sel else self._conv_font)
        self._update_hover_overlay()

    def _rebuild_flat(self) -> None:
        self._flat = []
        y = self.px(6)
        for idx, proj in enumerate(self.nodes):
            if idx > 0:
                y += self.px(6)
            self._flat.append(_FlatItem("project", y, y + self.proj_h, proj))
            y += self.proj_h
            if not proj.collapsed:
                if not proj.conversations:
                    self._flat.append(_FlatItem("empty", y, y + self.empty_h, proj))
                    y += self.empty_h
                else:
                    for conv in proj.conversations:
                        self._flat.append(_FlatItem("conv", y, y + self.conv_h, proj, conv))
                        y += self.conv_h

    def _on_configure(self, event=None) -> None:
        w = max(140, event.width if event is not None else self.canvas.winfo_width())
        if w != self._last_draw_w:
            self._draw_dirty = True
            self._schedule()
        else:
            self._sync_scrollbar()

    def _sync_scrollbar(self) -> None:
        h = self.canvas.winfo_height()
        if h <= 1:
            return
        need = self._last_total_h > h
        if need and not self.bar.winfo_manager():
            self.bar.pack(side="right", fill="y")
        elif not need and self.bar.winfo_manager():
            self.bar.pack_forget()

    def _schedule(self, _event=None) -> None:
        if self._draw_job is None:
            self._draw_job = self.after_idle(self._draw)

    def _elide(self, text: str, fnt: tkfont.Font, max_w: int) -> str:
        clean = " ".join((text or "").splitlines()).strip()
        if max_w <= 16 or not clean:
            return ""
        key = (clean, str(fnt), max_w)
        cached = self._elide_cache.get(key)
        if cached is not None:
            return cached
        # Fast heuristic: short strings well below max_w rarely need binary search.
        if fnt.measure(clean) <= max_w:
            res = clean
        else:
            lo, hi = 0, len(clean)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fnt.measure(clean[:mid] + "…") <= max_w:
                    lo = mid
                else:
                    hi = mid - 1
            res = clean[:lo] + "…"
        if len(self._elide_cache) > 512:
            self._elide_cache.clear()
        self._elide_cache[key] = res
        return res

    def _plus_rect(self, w: int, y0: int, y1: int) -> tuple[int, int, int, int]:
        sz = self.px(24)
        rx1 = w - self.px(10)
        rx0 = rx1 - sz
        cy = (y0 + y1) // 2
        return rx0, cy - sz // 2, rx1, cy + sz // 2

    def _update_hover_overlay(self) -> None:
        """O(1) hover feedback: moves 1-2 pre-allocated Canvas items without redrawing the tree."""
        if not self.winfo_exists():
            return
        c = self.canvas
        idx = self._hover_idx
        if idx is None or not (0 <= idx < len(self._flat)):
            c.itemconfigure(self._hover_rect_id, state="hidden")
            c.itemconfigure(self._plus_bg_id, state="hidden")
            c.itemconfigure(self._plus_img_id, state="hidden")
            return
        w = max(140, self._last_draw_w or c.winfo_width())
        item = self._flat[idx]
        y0, y1 = item.y0, item.y1
        if item.kind == "project":
            c.coords(self._hover_rect_id, self.px(6), y0 + 1, w - self.px(6), y1 - 1)
            c.itemconfigure(self._hover_rect_id, fill=PROJ_HOVER, state="normal")
            c.tag_lower(self._hover_rect_id)
            if self._hover_plus:
                pr = self._plus_rect(w, y0, y1)
                c.coords(self._plus_bg_id, pr[0], pr[1], pr[2], pr[3])
                c.coords(self._plus_img_id, (pr[0] + pr[2]) // 2, (pr[1] + pr[3]) // 2)
                c.itemconfigure(self._plus_bg_id, state="normal")
                c.itemconfigure(self._plus_img_id, state="normal")
                c.tag_raise(self._plus_bg_id)
                c.tag_raise(self._plus_img_id)
            else:
                c.itemconfigure(self._plus_bg_id, state="hidden")
                c.itemconfigure(self._plus_img_id, state="hidden")
        elif item.kind == "conv" and item.conv is not None:
            c.itemconfigure(self._plus_bg_id, state="hidden")
            c.itemconfigure(self._plus_img_id, state="hidden")
            if item.conv.conv_id == self.active_conv_id:
                c.itemconfigure(self._hover_rect_id, state="hidden")
            else:
                c.coords(self._hover_rect_id, self.px(24), y0 + self.px(2), w - self.px(8), y1 - self.px(2))
                c.itemconfigure(self._hover_rect_id, fill=CONV_HOVER, state="normal")
                c.tag_lower(self._hover_rect_id)
        else:
            c.itemconfigure(self._hover_rect_id, state="hidden")
            c.itemconfigure(self._plus_bg_id, state="hidden")
            c.itemconfigure(self._plus_img_id, state="hidden")

    def _draw(self) -> None:
        self._draw_job = None
        if not self.winfo_exists():
            return
        c = self.canvas
        w = max(140, c.winfo_width())
        if not self._draw_dirty and w == self._last_draw_w:
            self._sync_scrollbar()
            return
        self._draw_dirty = False
        self._last_draw_w = w
        c.delete("row")
        self._conv_row_items.clear()
        self._photos = []

        folder_ic = self._folder_ic
        plus_ic = self._plus_ic
        chat_ic = self._chat_ic
        pin_ic = self._pin_ic

        guide_x = self.px(18)

        for idx, item in enumerate(self._flat):
            y0, y1 = item.y0, item.y1

            if item.kind == "project":
                proj = item.project
                cy = (y0 + y1) // 2
                chev = "▸" if proj.collapsed else "▾"
                c.create_text(self.px(14), cy, text=chev, fill="#7D8592", font=self._sub_font, anchor="center", tags=("row",))
                c.create_image(self.px(25), cy, image=folder_ic, anchor="w", tags=("row",))

                pr = self._plus_rect(w, y0, y1)
                c.create_image((pr[0] + pr[2]) // 2, (pr[1] + pr[3]) // 2, image=plus_ic, anchor="center", tags=("row",))

                count_txt = f"{len(proj.conversations)}"
                count_w = self._sub_font.measure(count_txt)
                c.create_text(pr[0] - self.px(6), cy, text=count_txt, fill="#9AA0AA", font=self._sub_font, anchor="e", tags=("row",))

                tx = self.px(46)
                if proj.pinned:
                    c.create_image(tx, cy, image=pin_ic, anchor="w", tags=("row",))
                    tx += self.px(15)
                max_tw = max(40, pr[0] - self.px(14) - count_w - tx)
                c.create_text(
                    tx,
                    cy,
                    text=self._elide(proj.name, self._proj_font, max_tw),
                    fill="#1F242D",
                    font=self._proj_font,
                    anchor="w",
                    tags=("row",),
                )

            elif item.kind == "empty":
                c.create_line(guide_x, y0, guide_x, y1 - self.px(4), fill="#E3E6EC", tags=("row",))
                c.create_text(
                    self.px(32),
                    (y0 + y1) // 2,
                    text="暂无对话 · 点击项目右侧 + 新建",
                    fill="#9AA0AA",
                    font=self._sub_font,
                    anchor="w",
                    tags=("row",),
                )

            elif item.kind == "conv" and item.conv is not None:
                conv = item.conv
                sel = conv.conv_id == self.active_conv_id
                if sel:
                    bg = CONV_SELECTED
                elif conv.pinned:
                    bg = CONV_PINNED
                else:
                    bg = ""

                bg_id = c.create_rectangle(
                    self.px(24),
                    y0 + self.px(2),
                    w - self.px(8),
                    y1 - self.px(2),
                    fill=bg or CONV_SELECTED,
                    outline="",
                    state="normal" if bg else "hidden",
                    tags=("row",),
                )
                c.create_line(guide_x, y0, guide_x, y1, fill="#E3E6EC", tags=("row",))

                bar_id = c.create_rectangle(
                    self.px(24),
                    y0 + self.px(9),
                    self.px(27),
                    y1 - self.px(9),
                    fill="#07C160",
                    outline="",
                    state="normal" if sel else "hidden",
                    tags=("row",),
                )

                # Mini employee avatar (last spoken employee) or clean chat icon
                av_sz = self.px(26)
                av_x = self.px(34)
                av_y = y0 + (self.conv_h - av_sz) // 2
                if conv.last_emp_avatar or conv.last_emp_initials:
                    av = make_avatar(
                        self,
                        conv.last_emp_initials or "AI",
                        conv.last_emp_color,
                        size=av_sz,
                        radius=self.px(6),
                        image_path=conv.last_emp_avatar,
                    )
                    self._photos.append(av)
                    c.create_image(av_x, av_y, image=av, anchor="nw", tags=("row",))
                else:
                    c.create_image(av_x + av_sz // 2, av_y + av_sz // 2, image=chat_ic, anchor="center", tags=("row",))

                # Busy pulse dot or unread pill
                if conv.busy:
                    dr = self.px(4)
                    dx, dy = av_x + av_sz, av_y + self.px(1)
                    c.create_oval(dx - dr, dy - dr, dx + dr, dy + dr, fill="#07C160", outline="#FFFFFF", width=1, tags=("row",))
                elif conv.unread > 0:
                    lbl = "99+" if conv.unread > 99 else str(conv.unread)
                    bw = max(self.px(15), self._badge_font.measure(lbl) + self.px(7))
                    bh = self.px(14)
                    pill = make_pill_bg(self, bw, bh, "#FA5151")
                    self._photos.append(pill)
                    bx = av_x + av_sz - bw // 2
                    by = max(y0 + self.px(3), av_y - self.px(3))
                    c.create_image(bx, by, image=pill, anchor="nw", tags=("row",))
                    c.create_text(bx + bw / 2, by + bh / 2, text=lbl, fill="#FFFFFF", font=self._badge_font, tags=("row",))

                tx = av_x + av_sz + self.px(9)
                rpad = self.px(14)
                tw = self._sub_font.measure(conv.time_text) if conv.time_text else 0
                if conv.time_text:
                    c.create_text(
                        w - rpad,
                        y0 + self.px(18),
                        text=conv.time_text,
                        fill="#9A9FA8",
                        font=self._sub_font,
                        anchor="e",
                        tags=("row",),
                    )

                title_font = self._conv_bold if sel else self._conv_font
                title_max = max(40, w - tx - rpad - tw - self.px(6))
                title_id = c.create_text(
                    tx,
                    y0 + self.px(18),
                    text=self._elide(conv.title, title_font, title_max),
                    fill=PALETTE["fg"],
                    font=title_font,
                    anchor="w",
                    tags=("row",),
                )

                pin_pad = self.px(15) if conv.pinned else 0
                prev_max = max(40, w - tx - rpad - pin_pad)
                prev_col = "#07C160" if conv.busy else "#7B818C"
                c.create_text(
                    tx,
                    y0 + self.px(37),
                    text=self._elide(conv.preview or "直接发消息或 @ 其他员工", self._sub_font, prev_max),
                    fill=prev_col,
                    font=self._sub_font,
                    anchor="w",
                    tags=("row",),
                )
                if conv.pinned:
                    c.create_image(w - rpad, y0 + self.px(37), image=pin_ic, anchor="e", tags=("row",))

                self._conv_row_items[conv.conv_id] = (idx, bg_id, bar_id, title_id)

        total_h = max(1, (self._flat[-1].y1 + self.px(12)) if self._flat else 1)
        self._last_total_h = total_h
        c.configure(scrollregion=(0, 0, w, total_h))
        self._sync_scrollbar()
        self._update_hover_overlay()

    def _hit(self, x: int, y: int) -> tuple[int | None, bool]:
        cy = self.canvas.canvasy(y)
        w = max(140, self.canvas.winfo_width())
        for idx, item in enumerate(self._flat):
            if item.y0 <= cy < item.y1:
                if item.kind == "project":
                    pr = self._plus_rect(w, item.y0, item.y1)
                    in_plus = pr[0] - 2 <= x <= pr[2] + 2 and pr[1] - 2 <= cy <= pr[3] + 2
                    return idx, in_plus
                return idx, False
        return None, False

    def _click(self, event) -> None:
        idx, in_plus = self._hit(event.x, event.y)
        if idx is None:
            return
        item = self._flat[idx]
        if item.kind == "project":
            if in_plus:
                self.on_new_conversation(item.project.project_id)
            else:
                self.on_toggle_project(item.project.project_id)
        elif item.kind == "empty":
            self.on_new_conversation(item.project.project_id)
        elif item.kind == "conv" and item.conv is not None:
            self.set_active(item.conv.conv_id)
            self.on_select_conversation(item.conv.conv_id)

    def _right_click(self, event) -> None:
        idx, _ = self._hit(event.x, event.y)
        if idx is None:
            return
        item = self._flat[idx]
        menu = ThemedMenu(self, tearoff=False)
        if item.kind in ("project", "empty"):
            pid = item.project.project_id
            menu.add_command(label="在此项目新建对话", command=lambda: self.on_new_conversation(pid))
            menu.add_command(label="打开项目主文件夹", command=lambda: self.on_project_action(pid, "open_dir"))
            menu.add_command(label="添加更多文件夹", command=lambda: self.on_project_action(pid, "add_dir"))
            menu.add_command(label="更换项目主目录", command=lambda: self.on_project_action(pid, "change_dir"))
            menu.add_separator()
            menu.add_command(
                label="取消置顶项目" if item.project.pinned else "置顶项目",
                command=lambda: self.on_project_action(pid, "toggle_pin"),
            )
            menu.add_command(label="重命名项目", command=lambda: self.on_project_action(pid, "rename"))
            menu.add_command(label="移除项目（保留本地文件）", command=lambda: self.on_project_action(pid, "delete"))
        elif item.kind == "conv" and item.conv is not None:
            cid = item.conv.conv_id
            menu.add_command(
                label="取消置顶对话" if item.conv.pinned else "置顶对话",
                command=lambda: self.on_conversation_action(cid, "toggle_pin"),
            )
            menu.add_command(label="重命名对话", command=lambda: self.on_conversation_action(cid, "rename"))
            menu.add_command(label="重置 CLI 续聊会话", command=lambda: self.on_conversation_action(cid, "reset_session"))
            menu.add_separator()
            menu.add_command(label="清空对话记录", command=lambda: self.on_conversation_action(cid, "clear"))
            menu.add_command(label="删除此对话", command=lambda: self.on_conversation_action(cid, "delete"))
        menu.tk_popup(event.x_root, event.y_root)

    def _motion(self, event) -> None:
        idx, in_plus = self._hit(event.x, event.y)
        cursor = "hand2" if idx is not None else ""
        if cursor != self._last_cursor:
            self._last_cursor = cursor
            self.canvas.configure(cursor=cursor)
        if idx != self._hover_idx or in_plus != self._hover_plus:
            self._hover_idx = idx
            self._hover_plus = in_plus
            self._update_hover_overlay()

    def _leave(self, _event=None) -> None:
        if self._last_cursor:
            self._last_cursor = ""
            self.canvas.configure(cursor="")
        if self._hover_idx is not None:
            self._hover_idx = None
            self._hover_plus = False
            self._update_hover_overlay()

    def _wheel(self, event) -> str:
        total_h = (self._flat[-1].y1 + self.px(12)) if self._flat else 0
        if total_h > self.canvas.winfo_height():
            self.canvas.yview_scroll(-int(event.delta / 120) * 2, "units")
        return "break"

    def _cleanup(self, event) -> None:
        if event.widget is self and self._draw_job is not None:
            self.after_cancel(self._draw_job)
            self._draw_job = None
