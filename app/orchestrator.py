"""Project-scoped multi-agent conversation orchestrator: default DeepSeek assistant + on-demand @mentions."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import queue
import re
import threading
from typing import Any, Callable
from urllib.parse import unquote

from .engines import (
    CancelToken,
    InteractionRequest,
    InteractionResponse,
    LiveTurnHandle,
    apply_timeline_event,
    run_employee_turn,
)
from .external_history import find_agy_brain_dir
from .models import (
    ENGINE_META,
    IMAGE_EXTS,
    AppSettings,
    ChatMessage,
    Conversation,
    Employee,
    Project,
    new_id,
    now_iso,
)

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\r\n]+)\)")


def _format_prompt_ts(ts: str) -> str:
    """Format YYYY-MM-DD HH:MM:SS into cross-day safe MM-DD HH:MM."""
    s = (ts or "").strip()
    if len(s) >= 16:
        return s[5:16]
    return s


def _resolve_local_file(raw: str, workdirs: list[str]) -> str:
    """Resolve a Markdown link target or attachment path to an existing local file path."""
    s = (raw or "").strip().strip("\"'<>")
    if not s or re.match(r"^(?:https?|mailto|data):", s, flags=re.IGNORECASE) or s.startswith("#"):
        return ""
    if s.lower().startswith("file://"):
        s = unquote(s[7:])
        if len(s) >= 3 and s[0] == "/" and s[2] == ":":
            s = s[1:]
    try:
        p = Path(s)
        if p.is_file():
            return str(p.resolve())
        if not p.is_absolute():
            for wd in workdirs:
                if not wd:
                    continue
                cand = Path(wd) / p
                if cand.is_file():
                    return str(cand.resolve())
    except OSError:
        return ""
    return ""


def _extract_local_images(
    msgs: list[ChatMessage],
    extra_attachments: list[str],
    workdirs: list[str],
    limit: int = 4,
) -> list[str]:
    """Collect up to `limit` most recent unique existing local image paths from attachments and Markdown links."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str) -> None:
        resolved = _resolve_local_file(raw_path, workdirs)
        if not resolved or Path(resolved).suffix.lower() not in IMAGE_EXTS:
            return
        key = os.path.normcase(resolved)
        if key in seen:
            return
        seen.add(key)
        ordered.append(resolved)

    for m in msgs:
        for att in m.attachments or []:
            _add(att)
        for target in _MD_LINK_RE.findall(m.content or ""):
            _add(target)
    for att in extra_attachments or []:
        _add(att)

    return ordered[-limit:] if len(ordered) > limit else ordered


_PLACEHOLDER_AGENT_CONTENTS = frozenset({
    "（无回复内容）",
    "（已停止生成）",
    "（已在处理中途接收实时插话）",
    "No response requested.",
})


def _filter_valid_history(history: list[ChatMessage]) -> list[ChatMessage]:
    return [
        m
        for m in history
        if m.sender_type != "system"
        and m.status != "error"
        and (
            bool(m.attachments)
            or (
                bool(m.content.strip())
                and not (m.sender_type == "agent" and m.content.strip() in _PLACEHOLDER_AGENT_CONTENTS)
            )
        )
    ]


def _format_history_lines(msgs: list[ChatMessage], user_name: str) -> list[str]:
    """Keep the full text and attachments of every message in chronological order."""
    lines = []
    for msg in msgs:
        who = user_name if msg.sender_type == "user" else msg.sender_name
        entry = f"[{_format_prompt_ts(msg.timestamp)}] {who}:"
        if msg.content:
            entry += " " + msg.content
        if msg.attachments:
            entry += f"\n  [附件: {' ; '.join(msg.attachments)}]"
        lines.append(entry)
    return lines


def _supports_session_resume(employee: Employee, settings: AppSettings) -> bool:
    if not settings.use_session_resume:
        return False
    if employee.engine == "antigravity":
        cfg = settings.engines.get("antigravity")
        if cfg is not None and cfg.backend == "sdk":
            return False
        return True
    return employee.engine in ("codex", "claude", "deepseek")


def _relay_hint(project: Project, employee: Employee, members: list[Employee]) -> str:
    peers = "、".join(m.name for m in members if m.id != employee.id)
    if project.auto_relay and project.max_relay_rounds > 0 and peers:
        return (f"【群内协作】你是{employee.name}。可接力的同事有：{peers}。需要同事执行任务时，"
                "在最终回复末尾单独写一行「@员工全名 具体任务」，多人各写一行。"
                "工作台会将任务发给对方，回复显示在本群，无需另开 CLI。")
    return ""


def _relay_requests(message: ChatMessage, members: list[Employee]) -> list[tuple[Employee, str]]:
    """Read only trailing handoff lines outside Markdown code or quotations."""
    if message.status != "done":
        return []
    _, full = split_voice_reply(message.content)
    requests: list[tuple[Employee, str]] = []
    fence = ""
    named_members = sorted(members, key=lambda e: -len(e.name))
    for line in (full or message.content).rstrip().splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
        if not line.strip():
            continue
        # Longest exact display name wins (employee names may contain spaces).
        for emp in named_members:
            match = re.match(r"^ {0,3}[@＠]" + re.escape(emp.name) + r"(?=$|[\s:：,，])", line, re.I)
            if match:
                if emp.id != message.sender_id:
                    task = line[match.end():].lstrip(" :：,，\t") or message.content
                    requests.append((emp, f"{message.sender_name} → {emp.name}：{task}"))
                break
        else:
            requests.clear()
    return requests


@dataclass
class UIEvent:
    kind: str  # message_start | message_delta | message_tool | message_done | status | queue_updated | dequeue_next | batch_done
    conversation_id: str
    payload: dict[str, Any]


VOICE_MODE_INSTRUCTION = (
    "【朗读模式已开启（严格按两段输出）】\n"
    "用户当前处于语音听取模式（不方便看屏幕），但希望后续可展开查看完整内容。请严格按以下两段结构输出：\n"
    "1. 第一行固定写 `[语音播报]`，紧接着用 150～350 字自然口语中文直接播报核心结论、关键数据与下一步建议；"
    "该段严禁出现代码块、Markdown 符号（# * ` | -）、表格、网址、文件路径、LaTeX 公式或表情符号，像真人对着耳机口述一样连贯通顺。\n"
    "2. 随后另起一行固定写 `[完整回复]`，在其下方给出原本完整的正常回复（可自由包含代码、表格、公式、详细步骤与 [文件名](绝对路径) 链接）。"
)

VOICE_MODE_OFF_HINT = "【朗读模式已关闭】本轮请恢复普通格式直接回复，不要再输出 `[语音播报]` 或 `[完整回复]` 分段标记。"


def split_voice_reply(content: str) -> tuple[str, str]:
    """Split a dual-track `[语音播报]` / `[完整回复]` reply into `(voice_text, full_text)`.

    Returns `("", "")` when the message is a normal single-track reply.
    """
    if not content:
        return "", ""
    m_full = re.search(
        r"(?m)^\s*(?:\*\*)?[\[【]\s*完整回复\s*[\]】](?:\*\*)?\s*[:：]?\s*",
        content,
    )
    m_voice = re.search(
        r"(?m)^\s*(?:\*\*)?[\[【]\s*语音播报\s*[\]】](?:\*\*)?\s*[:：]?\s*",
        content,
    )
    if m_voice and m_full and m_full.start() > m_voice.start():
        voice_part = content[m_voice.end():m_full.start()].strip()
        full_part = content[m_full.end():].strip()
        return voice_part, full_part
    if m_voice and not m_full:
        # Streaming in progress (voice section arriving before [完整回复] marker)
        return content[m_voice.end():].strip(), ""
    return "", ""


@dataclass
class QueuedTurn:
    queue_id: str
    conversation_id: str
    text: str
    attachments: list[str]
    target_ids: list[str]
    target_names: list[str]
    sender_meta: str = ""
    voice_mode: bool = False
    created_at: str = field(default_factory=now_iso)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.queue_id,
            "text": self.text,
            "attachments": list(self.attachments),
            "target_ids": list(self.target_ids),
            "targets": list(self.target_names),
            "voice_mode": bool(self.voice_mode),
            "created_at": self.created_at,
        }


@dataclass
class _ActiveRun:
    token: CancelToken
    done_event: threading.Event
    target_ids: set[str]
    pending_ids: set[str] = field(default_factory=set)
    superseded: bool = False
    superseded_eids: set[str] = field(default_factory=set)
    emp_tokens: dict[str, CancelToken] = field(default_factory=dict)
    emp_done_events: dict[str, threading.Event] = field(default_factory=dict)
    handles: dict[str, LiveTurnHandle] = field(default_factory=dict)
    latest_steer_msg_ids: dict[str, str] = field(default_factory=dict)


class GroupOrchestrator:
    """Coordinates AI employee responses, live mid-turn steering, parallel/queued runs, and shared project context."""

    def __init__(self, event_queue: "queue.Queue[UIEvent]") -> None:
        self.events = event_queue
        self._lock = threading.Lock()
        self._targets_changed = threading.Condition(self._lock)
        self._active_runs: dict[str, list[_ActiveRun]] = {}
        self._queued_turns: dict[str, list[QueuedTurn]] = {}
        self._session_epochs: dict[str, int] = {}
        self._interaction_handler: Callable[[str, InteractionRequest, CancelToken], InteractionResponse] | None = None

    def get_session_epoch(self, conv_id: str) -> int:
        with self._lock:
            return self._session_epochs.get(conv_id, 0)

    def bump_session_epoch(self, conv_id: str) -> int:
        with self._lock:
            nxt = self._session_epochs.get(conv_id, 0) + 1
            self._session_epochs[conv_id] = nxt
            return nxt

    def set_interaction_handler(
        self,
        handler: Callable[[str, InteractionRequest, CancelToken], InteractionResponse] | None,
    ) -> None:
        self._interaction_handler = handler

    def is_conversation_busy(self, conv_id: str) -> bool:
        with self._lock:
            return bool(self._active_runs.get(conv_id))

    def has_any_busy(self) -> bool:
        with self._lock:
            return any(bool(v) for v in self._active_runs.values())

    def get_running_employee_ids(self, conv_id: str) -> list[str]:
        with self._lock:
            return list(dict.fromkeys(
                eid
                for r in self._active_runs.get(conv_id, [])
                if not r.superseded and not r.token.cancelled
                for eid in r.target_ids
                if eid not in r.superseded_eids
                and not ((et := r.emp_tokens.get(eid)) is not None and et.cancelled)
            ))

    def get_live_steerable_employee_ids(self, conv_id: str) -> list[str]:
        with self._lock:
            return list(dict.fromkeys(
                eid
                for r in self._active_runs.get(conv_id, [])
                if not r.superseded and not r.token.cancelled
                for eid, h in r.handles.items()
                if h.supports_live_steer
                and eid not in r.superseded_eids
                and not ((et := r.emp_tokens.get(eid)) is not None and et.cancelled)
            ))

    def try_live_steer(
        self,
        conv_id: str,
        targets: list[Employee],
        user_text: str,
        attachments: list[str],
        workdirs: list[str],
        *,
        voice_mode: bool = False,
        steer_msg_id: str = "",
    ) -> tuple[list[Employee], list[Employee]]:
        """Attempt true in-flight live steering for running CLI employees without killing their process.

        Returns `(live_steered, remaining)` so callers can dispatch/restart only those not live-steered.
        """
        handle_map: dict[str, tuple[_ActiveRun, LiveTurnHandle]] = {}
        with self._lock:
            for r in self._active_runs.get(conv_id, []):
                if not r.superseded and not r.token.cancelled:
                    for eid, h in r.handles.items():
                        if (
                            h.supports_live_steer
                            and eid not in r.superseded_eids
                            and not ((et := r.emp_tokens.get(eid)) is not None and et.cancelled)
                        ):
                            handle_map[eid] = (r, h)

        if not handle_map:
            return [], list(targets)

        payload_lines: list[str] = []
        if user_text.strip():
            payload_lines.append(user_text.strip())
        if attachments:
            payload_lines.append("【附加文件】" + " ; ".join(attachments))
        if voice_mode:
            payload_lines.append(VOICE_MODE_INSTRUCTION)
        steer_payload = "\n".join(payload_lines).strip()
        if not steer_payload:
            return [], list(targets)

        imgs = _extract_local_images([], attachments, workdirs, limit=4)
        steered: list[Employee] = []
        remaining: list[Employee] = []
        for emp in targets:
            pair = handle_map.get(emp.id)
            if pair is not None:
                prev_steer_id = ""
                if steer_msg_id:
                    with self._lock:
                        prev_steer_id = pair[0].latest_steer_msg_ids.get(emp.id, "")
                        pair[0].latest_steer_msg_ids[emp.id] = steer_msg_id
                if pair[1].inject(steer_payload, imgs):
                    steered.append(emp)
                else:
                    if steer_msg_id:
                        with self._lock:
                            if pair[0].latest_steer_msg_ids.get(emp.id) == steer_msg_id:
                                if prev_steer_id:
                                    pair[0].latest_steer_msg_ids[emp.id] = prev_steer_id
                                else:
                                    pair[0].latest_steer_msg_ids.pop(emp.id, None)
                    remaining.append(emp)
            else:
                remaining.append(emp)
        return steered, remaining

    def get_queued_turns(self, conv_id: str) -> list[dict[str, Any]]:
        with self._lock:
            q = list(self._queued_turns.get(conv_id, []))
        return [item.to_public_dict() for item in q]

    def enqueue_turn(
        self,
        conv_id: str,
        text: str,
        attachments: list[str],
        targets: list[Employee],
        sender_meta: str = "",
        *,
        voice_mode: bool = False,
    ) -> QueuedTurn:
        item = QueuedTurn(
            queue_id=new_id("q"),
            conversation_id=conv_id,
            text=text,
            attachments=list(attachments),
            target_ids=[t.id for t in targets],
            target_names=[t.name for t in targets],
            sender_meta=sender_meta,
            voice_mode=bool(voice_mode),
        )
        with self._lock:
            self._queued_turns.setdefault(conv_id, []).append(item)
            snapshot = [x.to_public_dict() for x in self._queued_turns.get(conv_id, [])]
        self.events.put(UIEvent("queue_updated", conv_id, {"queued": snapshot}))
        return item

    def pop_next_queued(self, conv_id: str) -> QueuedTurn | None:
        with self._lock:
            q = self._queued_turns.get(conv_id)
            if not q:
                return None
            item = q.pop(0)
            if not q:
                self._queued_turns.pop(conv_id, None)
            snapshot = [x.to_public_dict() for x in self._queued_turns.get(conv_id, [])]
        self.events.put(UIEvent("queue_updated", conv_id, {"queued": snapshot}))
        return item

    def pop_queued_by_id(self, conv_id: str, queue_id: str) -> QueuedTurn | None:
        with self._lock:
            q = self._queued_turns.get(conv_id)
            if not q:
                return None
            idx = next((i for i, x in enumerate(q) if x.queue_id == queue_id), -1)
            if idx < 0:
                return None
            item = q.pop(idx)
            if not q:
                self._queued_turns.pop(conv_id, None)
            snapshot = [x.to_public_dict() for x in self._queued_turns.get(conv_id, [])]
        self.events.put(UIEvent("queue_updated", conv_id, {"queued": snapshot}))
        return item

    def cancel_queued(self, conv_id: str, queue_id: str) -> bool:
        return self.pop_queued_by_id(conv_id, queue_id) is not None

    def stop_conversation(self, conv_id: str, *, clear_queue: bool = True) -> None:
        had_queue = False
        tokens_to_cancel: list[CancelToken] = []
        with self._lock:
            runs = list(self._active_runs.get(conv_id, []))
            for run in runs:
                tokens_to_cancel.append(run.token)
                tokens_to_cancel.extend(run.emp_tokens.values())
            if clear_queue and self._queued_turns.pop(conv_id, None):
                had_queue = True
        for tok in tokens_to_cancel:
            tok.cancel()
        if had_queue:
            self.events.put(UIEvent("queue_updated", conv_id, {"queued": []}))

    def stop_all(self) -> None:
        tokens_to_cancel: list[CancelToken] = []
        with self._lock:
            for group in self._active_runs.values():
                for run in group:
                    tokens_to_cancel.append(run.token)
                    tokens_to_cancel.extend(run.emp_tokens.values())
            self._queued_turns.clear()
        for tok in tokens_to_cancel:
            tok.cancel()

    @staticmethod
    def find_default_assistant(active_members: list[Employee]) -> Employee | None:
        """Return DeepSeek assistant employee when present and enabled."""
        for emp in active_members:
            if emp.id == "emp_deepseek":
                return emp
        for emp in active_members:
            if emp.engine == "deepseek":
                return emp
        return None

    @staticmethod
    def parse_mentions(text: str, members: list[Employee]) -> tuple[list[Employee], bool]:
        """Extract @mentioned employees in order of appearance (supports @Name, @Engine, @Short, @小助手)."""
        mention_all = bool(re.search(r"@(?:全体成员|所有人|全员|all)(?![A-Za-z0-9_])", text, flags=re.IGNORECASE))
        if mention_all:
            return list(members), True

        hits: list[tuple[int, Employee]] = []
        matched_ids: set[str] = set()

        # Pass 1: exact @Name match
        for emp in members:
            m = re.search(r"@" + re.escape(emp.name) + r"(?![A-Za-z0-9_])", text, flags=re.IGNORECASE)
            if m:
                hits.append((m.start(), emp))
                matched_ids.add(emp.id)

        # Pass 2: convenient shorthands (@codex / @ds / @小助手 / @claude / @agy)
        engine_counts: dict[str, int] = {}
        for emp in members:
            engine_counts[emp.engine] = engine_counts.get(emp.engine, 0) + 1
        for emp in members:
            if emp.id in matched_ids or engine_counts.get(emp.engine, 0) != 1:
                continue
            short = ENGINE_META.get(emp.engine, {}).get("short", "")
            aliases = [a for a in (emp.engine, short) if a]
            if emp.engine == "deepseek":
                aliases.append("小助手")
            for alias in aliases:
                m = re.search(r"@" + re.escape(alias) + r"(?![A-Za-z0-9_])", text, flags=re.IGNORECASE)
                if m:
                    hits.append((m.start(), emp))
                    matched_ids.add(emp.id)
                    break

        hits.sort(key=lambda pair: pair[0])
        return [emp for _, emp in hits], False

    def resolve_targets(
        self,
        text: str,
        project: Project,
        conversation: Conversation,
        active_members: list[Employee],
        *,
        prefer_running: bool = False,
    ) -> tuple[list[Employee], str]:
        """Return (targets, reason) where reason is 'mention' | 'running' | 'bound' | 'assistant' | 'sticky' | 'none'."""
        if not active_members:
            return [], "none"
        mentioned, mention_all = self.parse_mentions(text, active_members)
        if mention_all:
            return list(active_members), "mention"
        if mentioned:
            return mentioned, "mention"

        # When steering/queueing mid-turn without explicit @, target the currently active employee(s)
        if prefer_running:
            running_ids = self.get_running_employee_ids(conversation.id)
            if running_ids:
                running_emps = [e for e in active_members if e.id in running_ids]
                if running_emps:
                    return running_emps, "running"

        # Imported/bound native CLI/App conversations route to their bound employee by default
        if conversation.bound_employee_id:
            bound = next((e for e in active_members if e.id == conversation.bound_employee_id), None)
            if bound is not None:
                return [bound], "bound"

        # Default behavior: always continue with the last @'d employee;
        # on the very first turn before anyone has been @'d, do NOT invoke any model automatically.
        if conversation.last_employee_id:
            sticky = next((e for e in active_members if e.id == conversation.last_employee_id), None)
            if sticky is not None:
                return [sticky], "sticky"

        return [], "none"

    @staticmethod
    def build_prompt(
        employee: Employee,
        project: Project,
        conversation: Conversation,
        members: list[Employee],
        history: list[ChatMessage],
        settings: AppSettings,
        attachments: list[str],
        relay_sender: str = "",
        injected: bool = False,
        voice_mode: bool = False,
    ) -> str:
        """Assemble full project & conversation context (fresh session, stateless API, or resume fallback)."""
        valid = _filter_valid_history(history)
        lines: list[str] = []
        if project.name:
            lines.append(f"【项目名称】{project.name}")
        all_dirs = project.all_workdirs
        if all_dirs:
            lines.append(f"【项目主目录】{all_dirs[0]}")
            if len(all_dirs) > 1:
                lines.append("【项目附加目录】" + " ; ".join(all_dirs[1:]))
            lines.append("【工作文件约定】本项目产出的代码、数据、图表与文档请优先保存至「项目主目录」，以便同项目其他 AI 员工与用户直接访问。")
        if attachments:
            lines.append("【附加文件】" + " ; ".join(attachments))
        recent_images = _extract_local_images(valid[-2:], attachments, all_dirs, limit=4)
        if recent_images:
            if employee.engine in ("codex", "antigravity"):
                lines.append("【本轮附图（已随请求附带图像）】\n" + "\n".join(f"- {p}" for p in recent_images))
            else:
                lines.append("【本轮涉及的本地图片（如需看图请直接用读文件工具查看）】\n" + "\n".join(f"- {p}" for p in recent_images))
        lines.append(
            "【输出约定】若生成或引用本地文件/图片，请使用 Markdown 链接 [文件名](绝对路径) 以便客户端直接预览。"
        )
        if voice_mode:
            lines.append(VOICE_MODE_INSTRUCTION)
        if hint := _relay_hint(project, employee, members):
            lines.append(hint)

        lines.append("\n【近期对话】")
        lines.extend(_format_history_lines(valid, settings.user_name))

        if injected:
            lines.append("\n【中途插入指令】用户在你上一轮生成中途插入了最新消息，请立即按最新要求调整方向并回复：")
        elif relay_sender:
            lines.append(f"\n【本轮接力任务】\n{relay_sender}\n请在群内回复。")
        else:
            lines.append("\n请结合以上对话直接回复最新一条消息：")
        return "\n".join(lines)

    @staticmethod
    def build_incremental_prompt(
        employee: Employee,
        project: Project,
        conversation: Conversation,
        members: list[Employee],
        history: list[ChatMessage],
        settings: AppSettings,
        attachments: list[str],
        relay_sender: str = "",
        injected: bool = False,
        voice_mode: bool = False,
    ) -> tuple[str, list[str]]:
        """Build a lean incremental delta prompt for a resumed CLI session (no repeated history or self-echo).

        Returns (delta_prompt, delta_image_paths). Returns ("", []) when no valid anchor exists
        and the caller should send the full prompt instead.
        """
        valid = _filter_valid_history(history)
        if not valid:
            return "", []

        cursor_id = conversation.session_cursors.get(employee.id, "")
        anchor_idx = -1
        if cursor_id:
            for idx, m in enumerate(valid):
                if m.id == cursor_id:
                    anchor_idx = idx
                    break
        else:
            # Backward compatibility for existing CLI sessions saved before cursor tracking:
            # use this employee's last completed reply as the anchor.
            for idx in range(len(valid) - 1, -1, -1):
                m = valid[idx]
                if m.sender_type == "agent" and m.sender_id == employee.id and m.status == "done":
                    anchor_idx = idx
                    break

        if anchor_idx < 0:
            return "", []

        # Exclude this employee's own replies (already present inside its resumed CLI session)
        raw_delta = valid[anchor_idx + 1:]
        delta_msgs = [
            m for m in raw_delta if not (m.sender_type == "agent" and m.sender_id == employee.id)
        ]
        if not delta_msgs:
            # Guard against empty delta (e.g. manual retry): keep the newest non-self message
            fallback_msg = next(
                (m for m in reversed(valid) if not (m.sender_type == "agent" and m.sender_id == employee.id)),
                None,
            )
            if fallback_msg is None:
                return "", []
            delta_msgs = [fallback_msg]

        all_dirs = project.all_workdirs
        delta_images = _extract_local_images(delta_msgs, attachments, all_dirs, limit=4)
        delta_lines = _format_history_lines(delta_msgs, settings.user_name)
        lines: list[str] = []
        if all_dirs:
            lines.append(f"【项目主目录】{all_dirs[0]}")
            if len(all_dirs) > 1:
                lines.append("【项目附加目录】" + " ; ".join(all_dirs[1:]))
        if attachments:
            lines.append("【本轮附加文件】" + " ; ".join(attachments))
        if delta_images:
            if employee.engine in ("codex", "antigravity"):
                lines.append("【本轮附图（已随请求附带图像）】\n" + "\n".join(f"- {p}" for p in delta_images))
            else:
                lines.append("【本轮涉及的本地图片（如需看图请直接用读文件工具查看）】\n" + "\n".join(f"- {p}" for p in delta_images))
        if hint := _relay_hint(project, employee, members):
            lines.append(hint)

        if voice_mode:
            lines.append(VOICE_MODE_INSTRUCTION)
        else:
            # If the previous reply from this resumed CLI employee used voice-mode format,
            # explicitly tell it to return to normal formatting so tags don't linger.
            last_self = next(
                (m for m in reversed(valid) if m.sender_type == "agent" and m.sender_id == employee.id),
                None,
            )
            if last_self and ("[语音播报]" in last_self.content or "【语音播报】" in last_self.content):
                lines.append(VOICE_MODE_OFF_HINT)

        # Ultra-clean single-message follow-up when no peer messages arrived in between
        if len(delta_msgs) == 1 and delta_msgs[0].sender_type == "user" and not relay_sender:
            if injected:
                lines.append("【中途插入指令】用户在上一轮生成中途插入了最新消息，请立即按此要求调整并回复：")
            if lines:
                lines.append("")
            lines.extend(delta_lines)
            return "\n".join(lines), delta_images

        if lines:
            lines.append("")
        lines.append("【上次回复后的群内新消息】")
        lines.extend(delta_lines)
        if injected:
            lines.append("\n【中途插入指令】用户在上一轮生成中途插入了最新消息，请立即按最新要求调整并回复：")
        elif relay_sender:
            lines.append(f"\n【本轮接力任务】\n{relay_sender}\n请在群内回复。")
        else:
            lines.append("\n请结合以上新消息直接回复最新一条：")
        return "\n".join(lines), delta_images

    def dispatch(
        self,
        project: Project,
        conversation: Conversation,
        user_text: str,
        attachments: list[str],
        active_members: list[Employee],
        history_snapshot: list[ChatMessage],
        settings: AppSettings,
        explicit_targets: list[Employee] | None = None,
        *,
        steer: bool = False,
        voice_mode: bool = False,
    ) -> list[Employee]:
        if explicit_targets is not None:
            targets = list(explicit_targets)
        else:
            targets, _ = self.resolve_targets(
                user_text, project, conversation, active_members, prefer_running=steer
            )
        if not targets:
            return []

        target_id_set = {t.id for t in targets}
        is_parallel = project.dispatch_mode == "parallel" and len(targets) > 1
        init_active = set(target_id_set) if (is_parallel or len(targets) == 1) else {targets[0].id}
        init_pending = set() if (is_parallel or len(targets) == 1) else {t.id for t in targets[1:]}
        token = CancelToken()
        done_event = threading.Event()
        new_run = _ActiveRun(
            token=token,
            done_event=done_event,
            target_ids=init_active,
            pending_ids=init_pending,
            emp_tokens={t.id: CancelToken() for t in targets},
            emp_done_events={t.id: threading.Event() for t in targets},
        )

        wait_events: list[threading.Event] = []
        cancel_tokens: list[CancelToken] = []
        with self._lock:
            existing = list(self._active_runs.get(conversation.id, []))
            for old in existing:
                if old.superseded or old.token.cancelled:
                    continue
                # Cancel ONLY overlapping currently-running employee(s) via their per-employee token.
                # Unrelated employees running in the same or another batch continue completely undisturbed!
                active_overlap = (old.target_ids - old.superseded_eids) & target_id_set
                for eid in active_overlap:
                    old.superseded_eids.add(eid)
                    etok = old.emp_tokens.get(eid)
                    if etok is not None:
                        cancel_tokens.append(etok)
                    else:
                        cancel_tokens.append(old.token)
                    eev = old.emp_done_events.get(eid)
                    wait_events.append(eev if eev is not None else old.done_event)

                # If a sequential batch has an overlapping employee queued up later, skip it cleanly
                # without disturbing whichever other employee is currently executing in that batch.
                pending_overlap = old.pending_ids & target_id_set
                for eid in pending_overlap:
                    old.superseded_eids.add(eid)
                    old.pending_ids.discard(eid)
                    eev = old.emp_done_events.get(eid)
                    if eev is not None:
                        eev.set()

                # Mark the entire old run superseded only when NO other active/pending employees remain.
                remaining_others = (old.target_ids | old.pending_ids) - old.superseded_eids
                if active_overlap and not remaining_others:
                    old.superseded = True
                    cancel_tokens.append(old.token)

            self._active_runs.setdefault(conversation.id, []).append(new_run)

        for tok in cancel_tokens:
            tok.cancel()

        worker = threading.Thread(
            target=self._run_dispatch_loop,
            args=(
                project, conversation, user_text, attachments, active_members, targets,
                list(history_snapshot), settings, new_run, wait_events, steer, voice_mode,
            ),
            daemon=True,
        )
        worker.start()
        return targets

    def _run_dispatch_loop(
        self,
        project: Project,
        conversation: Conversation,
        user_text: str,
        attachments: list[str],
        active_members: list[Employee],
        targets: list[Employee],
        working_history: list[ChatMessage],
        settings: AppSettings,
        run: _ActiveRun,
        wait_events: list[threading.Event],
        injected: bool,
        voice_mode: bool = False,
    ) -> None:
        token = run.token
        try:
            # Wait briefly for superseded employee CLI subprocesses to exit cleanly before resuming their session
            for ev in wait_events:
                if token.cancelled:
                    return
                ev.wait(timeout=5.0)

            replies: list[ChatMessage] = []
            if project.dispatch_mode == "parallel" and len(targets) > 1:
                results_map: dict[str, ChatMessage] = {}
                threads: list[threading.Thread] = []

                def _one(emp: Employee) -> None:
                    with self._lock:
                        etok = run.emp_tokens.get(emp.id) or token
                    msg = self._execute_single(
                        project, conversation, emp, active_members, working_history,
                        user_text, attachments, settings, etok, run=run, injected=injected,
                        voice_mode=voice_mode,
                    )
                    if msg is not None:
                        results_map[emp.id] = msg

                for emp in targets:
                    t = threading.Thread(target=_one, args=(emp,), daemon=True)
                    threads.append(t)
                    t.start()
                for t in threads:
                    t.join()

                for emp in targets:
                    msg = results_map.get(emp.id)
                    if msg:
                        working_history.append(msg)
                        replies.append(msg)
            else:
                for emp in targets:
                    if token.cancelled:
                        break
                    with self._targets_changed:
                        run.pending_ids.discard(emp.id)
                        if emp.id in run.superseded_eids:
                            run.target_ids.discard(emp.id)
                            run.emp_tokens.pop(emp.id, None)
                            eev = run.emp_done_events.get(emp.id)
                            if eev is not None:
                                eev.set()
                            self._targets_changed.notify_all()
                            continue
                        run.target_ids.add(emp.id)
                        etok = run.emp_tokens.get(emp.id)
                        if etok is None:
                            etok = CancelToken()
                            run.emp_tokens[emp.id] = etok
                        if emp.id not in run.emp_done_events:
                            run.emp_done_events[emp.id] = threading.Event()
                    if etok.cancelled:
                        with self._targets_changed:
                            run.target_ids.discard(emp.id)
                            run.emp_tokens.pop(emp.id, None)
                            eev = run.emp_done_events.get(emp.id)
                            if eev is not None:
                                eev.set()
                            self._targets_changed.notify_all()
                        continue
                    msg = self._execute_single(
                        project, conversation, emp, active_members, working_history,
                        user_text, attachments, settings, etok, run=run, injected=injected,
                        voice_mode=voice_mode,
                    )
                    if msg is not None:
                        working_history.append(msg)
                        replies.append(msg)

            max_rounds = max(0, min(5, int(project.max_relay_rounds))) if project.auto_relay else 0
            with self._targets_changed:
                run.target_ids.clear()
                run.pending_ids.clear()
                self._targets_changed.notify_all()
            for round_number in range(1, max_rounds + 1):
                assignments: dict[str, list[str]] = {}
                for reply in replies:
                    for emp, task in _relay_requests(reply, active_members):
                        assignments.setdefault(emp.id, []).append(task)
                if not assignments or not project.auto_relay or token.cancelled:
                    break
                replies = []
                for eid, tasks in assignments.items():
                    emp = next(e for e in active_members if e.id == eid)
                    if not emp.enabled or eid in project.muted_members:
                        continue
                    with self._targets_changed:
                        while not token.cancelled and any(
                            eid in (other.target_ids - other.superseded_eids)
                            for other in self._active_runs.get(conversation.id, [])
                            if not other.superseded and not other.token.cancelled
                        ):
                            self._targets_changed.wait(timeout=0.25)
                        if token.cancelled or run.superseded or not project.auto_relay:
                            return
                        relay_tok = CancelToken()
                        run.superseded_eids.discard(eid)
                        run.target_ids.add(eid)
                        run.emp_tokens[eid] = relay_tok
                        run.emp_done_events[eid] = threading.Event()
                        run.latest_steer_msg_ids.pop(eid, None)
                    task_text = "\n".join(dict.fromkeys(tasks))
                    msg = self._execute_single(
                        project,
                        conversation,
                        emp,
                        active_members,
                        working_history,
                        task_text,
                        [],
                        settings,
                        relay_tok,
                        run=run,
                        relay_sender=task_text,
                        last_relay=round_number == max_rounds,
                        voice_mode=voice_mode,
                    )
                    if msg is not None:
                        working_history.append(msg)
                        replies.append(msg)
        finally:
            remaining_runs = 0
            has_queued = False
            with self._targets_changed:
                run.target_ids.clear()
                run.pending_ids.clear()
                run.emp_tokens.clear()
                for eev in run.emp_done_events.values():
                    eev.set()
                run.done_event.set()
                group = self._active_runs.get(conversation.id)
                if group and run in group:
                    group.remove(run)
                if group is not None and not group:
                    self._active_runs.pop(conversation.id, None)
                remaining_runs = len(self._active_runs.get(conversation.id, []))
                has_queued = bool(self._queued_turns.get(conversation.id))
                self._targets_changed.notify_all()

            if remaining_runs == 0 and not run.superseded:
                if has_queued and not token.cancelled:
                    self.events.put(UIEvent("dequeue_next", conversation.id, {}))
                else:
                    self.events.put(UIEvent("batch_done", conversation.id, {}))

    def _execute_single(
        self,
        project: Project,
        conversation: Conversation,
        emp: Employee,
        active_members: list[Employee],
        working_history: list[ChatMessage],
        latest_text: str,
        attachments: list[str],
        settings: AppSettings,
        token: CancelToken,
        *,
        run: _ActiveRun | None = None,
        relay_sender: str = "",
        last_relay: bool = False,
        injected: bool = False,
        voice_mode: bool = False,
    ) -> ChatMessage | None:
        slot_released = [False]

        def _release_emp_slot() -> None:
            if slot_released[0]:
                return
            slot_released[0] = True
            if run is not None:
                with self._targets_changed:
                    run.handles.pop(emp.id, None)
                    run.target_ids.discard(emp.id)
                    run.emp_tokens.pop(emp.id, None)
                    eev = run.emp_done_events.get(emp.id)
                    if eev is not None:
                        eev.set()
                    self._targets_changed.notify_all()

        if token.cancelled or (run is not None and run.token.cancelled):
            _release_emp_slot()
            return None

        live_handle = LiveTurnHandle()
        try:
            if run is not None:
                with self._lock:
                    run.handles[emp.id] = live_handle

            msg_id = new_id("msg")
            msg = ChatMessage(
                id=msg_id,
                conversation_id=conversation.id,
                sender_type="agent",
                sender_id=emp.id,
                sender_name=emp.name,
                engine=emp.engine,
                content="",
                timestamp=now_iso(),
                status="streaming",
                tool_events=[],
                timeline=[],
                simulated=settings.simulation_mode,
            )
            self.events.put(UIEvent("message_start", conversation.id, {"message": replace(msg, tool_events=[], timeline=[]), "employee": emp}))
            self.events.put(UIEvent("status", conversation.id, {"text": f"{emp.name} 正在输入…", "employee_id": emp.id}))

            prompt_members = [] if last_relay else active_members
            if last_relay:
                relay_sender += "\n已到本次接力轮数上限，请直接在群内交付结果。"
            full_prompt = self.build_prompt(
                emp, project, conversation, prompt_members, working_history, settings, attachments,
                relay_sender=relay_sender, injected=injected, voice_mode=voice_mode,
            )
            valid_hist = _filter_valid_history(working_history)
            synced_msg_id = valid_hist[-1].id if valid_hist else ""

            with self._lock:
                start_epoch = self._session_epochs.get(conversation.id, 0)
                existing_session = conversation.sessions.get(emp.id, "")
                agy_session = conversation.sessions.get("emp_agy", "")

            will_resume = bool(existing_session and _supports_session_resume(emp, settings))
            prompt_to_send = full_prompt
            fallback_prompt = ""
            image_paths = _extract_local_images(valid_hist[-2:], attachments, project.all_workdirs, limit=4)

            if will_resume:
                delta_prompt, delta_images = self.build_incremental_prompt(
                    emp, project, conversation, prompt_members, working_history, settings, attachments,
                    relay_sender=relay_sender, injected=injected, voice_mode=voice_mode,
                )
                if delta_prompt:
                    prompt_to_send = delta_prompt
                    fallback_prompt = full_prompt
                    image_paths = delta_images

            cwd = project.workdir or settings.default_workdir
            effective_extra_dirs = list(project.extra_workdirs)
            if emp.engine in ("codex", "claude", "deepseek") and agy_session:
                agy_brain = find_agy_brain_dir(agy_session)
                if agy_brain and agy_brain not in effective_extra_dirs:
                    effective_extra_dirs.append(agy_brain)
            project_binding = (project.external_bindings or {}).get(emp.engine, "")

            cur_msg = [msg]
            cur_synced_id = [synced_msg_id]
            did_split = [False]
            split_got_activity = [False]
            tl_lock = threading.Lock()

            def _finalize_timeline(tl: list[dict[str, Any]], final_status: str) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for seg in tl:
                    s = dict(seg)
                    if s.get("kind") == "thinking":
                        s["done"] = True
                    elif s.get("kind") == "tool" and s.get("status") == "running":
                        s["status"] = "error" if final_status == "error" else ("denied" if final_status == "stopped" else "done")
                    out.append(s)
                return out

            def on_delta(chunk: str) -> None:
                if chunk:
                    split_got_activity[0] = True
                    self.events.put(UIEvent("message_delta", conversation.id, {"message_id": cur_msg[0].id, "delta": chunk}))

            def on_tool(label: str) -> None:
                if label:
                    split_got_activity[0] = True
                    self.events.put(UIEvent("message_tool", conversation.id, {"message_id": cur_msg[0].id, "tool": label}))

            def on_timeline(ev_obj: dict[str, Any]) -> None:
                if not isinstance(ev_obj, dict):
                    return
                split_got_activity[0] = True
                with tl_lock:
                    mid = cur_msg[0].id
                    changed = apply_timeline_event(cur_msg[0].timeline, ev_obj)
                if changed:
                    self.events.put(UIEvent("message_timeline", conversation.id, {"message_id": mid, "event": dict(ev_obj)}))

            def on_interaction(req: InteractionRequest) -> InteractionResponse:
                handler = self._interaction_handler
                if handler is None or token.cancelled or (run is not None and run.token.cancelled):
                    return InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="拒绝")
                self.events.put(
                    UIEvent(
                        "status",
                        conversation.id,
                        {"text": f"{emp.name} 等待你确认：{req.title}", "employee_id": emp.id},
                    )
                )
                resp = handler(conversation.id, req, token)
                if not token.cancelled:
                    self.events.put(
                        UIEvent(
                            "status",
                            conversation.id,
                            {"text": f"{emp.name} 正在输入…", "employee_id": emp.id},
                        )
                    )
                return resp

            def on_turn_split(turn_text: str, turn_sid: str, turn_meta: str) -> None:
                """Finalize Turn 1's bubble cleanly and open a fresh streaming bubble BELOW the user's live-steer message."""
                did_split[0] = True
                split_got_activity[0] = False
                cleaned_turn = (turn_text or "").strip()
                has_real_reply = bool(cleaned_turn) and cleaned_turn not in _PLACEHOLDER_AGENT_CONTENTS
                with tl_lock:
                    prev = cur_msg[0]
                    prev.content = turn_text or "（已在处理中途接收实时插话）"
                    prev.status = "done"
                    prev.meta = turn_meta
                    prev.timeline = _finalize_timeline(prev.timeline, "done")
                    prev_tl_copy = [dict(x) for x in prev.timeline]
                if turn_sid:
                    with self._lock:
                        if self._session_epochs.get(conversation.id, 0) == start_epoch:
                            conversation.sessions[emp.id] = turn_sid
                            if has_real_reply and cur_synced_id[0]:
                                conversation.session_cursors[emp.id] = cur_synced_id[0]
                self.events.put(
                    UIEvent(
                        "message_done",
                        conversation.id,
                        {
                            "message_id": prev.id,
                            "content": prev.content,
                            "status": "done",
                            "meta": prev.meta,
                            "session_id": turn_sid,
                            "session_epoch": start_epoch,
                            "synced_msg_id": cur_synced_id[0] if has_real_reply else "",
                            "employee_id": emp.id,
                            "simulated": settings.simulation_mode,
                            "timeline": prev_tl_copy,
                        },
                    )
                )
                nxt = ChatMessage(
                    id=new_id("msg"),
                    conversation_id=conversation.id,
                    sender_type="agent",
                    sender_id=emp.id,
                    sender_name=emp.name,
                    engine=emp.engine,
                    content="",
                    timestamp=now_iso(),
                    status="streaming",
                    tool_events=["⚡ 已承接实时插话，正在执行…"],
                    timeline=[],
                    simulated=settings.simulation_mode,
                )
                with tl_lock:
                    cur_msg[0] = nxt
                if run is not None:
                    with self._lock:
                        steer_id = run.latest_steer_msg_ids.get(emp.id, "")
                        if steer_id:
                            cur_synced_id[0] = steer_id
                self.events.put(UIEvent("message_start", conversation.id, {"message": replace(nxt, tool_events=list(nxt.tool_events), timeline=[]), "employee": emp}))
                self.events.put(UIEvent("status", conversation.id, {"text": f"{emp.name} 正在处理实时插话…", "employee_id": emp.id}))

            try:
                result = run_employee_turn(
                    employee=emp,
                    settings=settings,
                    prompt=prompt_to_send,
                    user_latest=latest_text,
                    cwd=cwd,
                    extra_dirs=effective_extra_dirs,
                    session_id=existing_session,
                    cancel_token=token,
                    on_delta=on_delta,
                    on_tool=on_tool,
                    fallback_prompt=fallback_prompt,
                    image_paths=image_paths,
                    project_binding=project_binding,
                    live_handle=live_handle,
                    on_turn_split=on_turn_split,
                    on_timeline=on_timeline,
                    on_interaction=on_interaction,
                )
            finally:
                live_handle.detach()
                if run is not None:
                    with self._lock:
                        run.handles.pop(emp.id, None)

            final_msg = cur_msg[0]
            final_synced = cur_synced_id[0]
            if run is not None:
                with self._lock:
                    steer_id = run.latest_steer_msg_ids.get(emp.id, "")
                    if steer_id:
                        final_synced = steer_id

            if not result.text and not result.error and not result.stopped and did_split[0] and not split_got_activity[0]:
                final_msg.content = "（实时插话指令已并入上一轮处理完成）"
            else:
                final_msg.content = result.text or (f"⚠ {result.error}" if result.error else "（无回复内容）")
            final_msg.meta = result.meta
            final_msg.simulated = result.simulated
            if result.stopped:
                final_msg.status = "stopped"
                if not result.text:
                    final_msg.content = (
                        f"（已停止生成）\n\n⚠ 停止前检测到接口异常：{result.error}"
                        if result.error
                        else "（已停止生成）"
                    )
            elif result.error:
                final_msg.status = "error"
                if result.text:
                    final_msg.content = f"{result.text}\n\n⚠ {result.error}"
            else:
                final_msg.status = "done"

            with tl_lock:
                final_msg.timeline = _finalize_timeline(final_msg.timeline, final_msg.status)
                final_tl_copy = [dict(x) for x in final_msg.timeline]

            # Always retain a valid CLI session_id even on timeout/stop so the next message resumes
            # instead of restarting from scratch; advance session_cursors only when the turn succeeded.
            # Ignore late completions after a project directory change or conversation deletion.
            if result.session_id:
                with self._lock:
                    if self._session_epochs.get(conversation.id, 0) == start_epoch:
                        conversation.sessions[emp.id] = result.session_id
                        if (
                            final_msg.status == "done"
                            and final_synced
                            and final_msg.content.strip()
                            and final_msg.content.strip() not in _PLACEHOLDER_AGENT_CONTENTS
                        ):
                            conversation.session_cursors[emp.id] = final_synced

            # Release this employee's active slot BEFORE emitting message_done so UI/mobile immediately
            # sees only the remaining still-running employee(s) and switches finished employee B out of steer mode!
            _release_emp_slot()

            self.events.put(
                UIEvent(
                    "message_done",
                    conversation.id,
                    {
                        "message_id": final_msg.id,
                        "content": final_msg.content,
                        "status": final_msg.status,
                        "meta": final_msg.meta,
                        "session_id": result.session_id,
                        "session_epoch": start_epoch,
                        "synced_msg_id": final_synced,
                        "employee_id": emp.id,
                        "simulated": result.simulated,
                        "timeline": final_tl_copy,
                    },
                )
            )
            return final_msg
        finally:
            live_handle.detach()
            _release_emp_slot()
