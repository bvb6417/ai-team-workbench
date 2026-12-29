"""Data models for Projects, Conversations, Messages, AI Employees, and Engine Settings."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote
import uuid


IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
READ_TOOLS = frozenset({"read", "read_file", "readfile", "view_file", "view_image", "imageview", "image_view", "read_image"})


def read_image_path(step: dict[str, Any]) -> str:
    """Only explicit, successful file reads qualify. Ignore command text and tool output."""
    if (step.get("kind") != "tool" or step.get("status") != "done"
            or str(step.get("name") or "").lower() not in READ_TOOLS):
        return ""
    path = str(step.get("detail") or "").partition("\n")[0].strip().strip("<>\"'")
    if path.lower().startswith("file:///"):
        path = path[8:]
    local = unquote(path).replace("\\", "/")
    if not local or any(c in local for c in ("\0", "\n", "\r", "://")) or local.startswith("//"):
        return ""
    return path if Path(path).suffix.lower() in IMAGE_EXTS else ""


BUILTIN_EMPLOYEE_IDS = frozenset({"emp_agy", "emp_codex", "emp_claude", "emp_deepseek"})

LEGACY_BUILTIN_NAMES: dict[str, tuple[str, str]] = {
    "emp_agy": ("AGY架构师", "Antigravity"),
    "emp_codex": ("Codex开发", "Codex"),
    "emp_claude": ("Claude审查", "Claude"),
    "emp_deepseek": ("DeepSeek助手", "DeepSeek"),
}

ENGINE_META: dict[str, dict[str, str]] = {
    "antigravity": {
        "label": "Antigravity",
        "short": "AGY",
        "color": "#4F46E5",
        "tint": "#EEF2FF",
        "default_cmd": "agy",
        "install_cmd": "irm https://antigravity.google/cli/install.ps1 | iex",
        "install_hint": "Antigravity App 为桌面端 GUI，请安装官方 agy CLI 或 google-antigravity SDK 以支持自动流式调用",
    },
    "codex": {
        "label": "Codex",
        "short": "CDX",
        "color": "#0F766E",
        "tint": "#CCFBF1",
        "default_cmd": "codex",
        "install_cmd": "npm install -g @openai/codex",
        "install_hint": "支持自动识别已安装的 Codex App（MSIX 内置 codex.exe）或独立 Codex CLI",
    },
    "claude": {
        "label": "Claude Code",
        "short": "CLD",
        "color": "#C26D1F",
        "tint": "#FEF3C7",
        "default_cmd": "claude",
        "install_cmd": "winget install Anthropic.ClaudeCode",
        "install_hint": "支持自动识别本机 Claude Code CLI（claude.exe / claude.cmd）",
    },
    "deepseek": {
        "label": "DeepSeek Harness",
        "short": "DS",
        "color": "#2563EB",
        "tint": "#DBEAFE",
        "default_cmd": "dsh",
        "install_cmd": "",
        "install_hint": "支持自动识别本机 DeepSeek Harness（dsh CLI / DeepSeek Harness.exe），请先在 DeepSeek Harness 中完成登录或配置凭证",
    },
    "custom": {
        "label": "自定义 CLI",
        "short": "CLI",
        "color": "#475569",
        "tint": "#F1F5F9",
        "default_cmd": "",
        "install_cmd": "",
        "install_hint": "填写自定义命令模板，支持 {prompt} / {cwd} / {model}",
    },
}

DEEPSEEK_MODELS = ["deepseek-flash", "deepseek-v4-pro"]


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def short_time(ts: str) -> str:
    if not ts:
        return ""
    if len(ts) >= 16:
        today = datetime.now().strftime("%Y-%m-%d")
        if ts[:10] == today:
            return ts[11:16]
        return ts[5:10]
    return ts


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


@dataclass
class EngineConfig:
    engine: str
    executable: str = ""
    backend: str = "cli"  # "cli" | "sdk" | "api" | "template"
    default_model: str = ""
    permission_mode: str = "default"  # default | accept_edit | full_auto | plan
    extra_args: str = ""
    custom_template: str = ""
    api_key: str = ""
    base_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EngineConfig":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class Employee:
    id: str
    name: str
    role: str = ""
    engine: str = "codex"  # antigravity | codex | claude | deepseek | custom
    color: str = "#4F46E5"
    initials: str = "AI"
    system_prompt: str = ""
    model: str = ""  # empty = follow local CLI config default
    reasoning_effort: str = ""  # empty = follow local CLI config default
    permission_mode: str = ""  # empty = inherit engine default
    enabled: bool = True
    extra_args: str = ""
    avatar_path: str = ""
    codex_speed: str = ""  # "" inherits Codex settings, "default" forces standard, "fast" requests priority

    @property
    def is_builtin(self) -> bool:
        return self.id in BUILTIN_EMPLOYEE_IDS

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Employee":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class Project:
    """A workspace project bound to one or more local folders, containing conversations."""

    id: str
    name: str
    workdir: str
    extra_workdirs: list[str] = field(default_factory=list)
    description: str = ""
    dispatch_mode: str = "sequential"  # "sequential" | "parallel"
    default_target: str = "sticky_last"  # fixed sticky_last (first message without @ does not invoke any model)
    auto_relay: bool = True
    max_relay_rounds: int = 2
    pinned: bool = False
    collapsed: bool = False
    muted_members: list[str] = field(default_factory=list)
    external_bindings: dict[str, str] = field(default_factory=dict)  # engine -> native project_id
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    @property
    def all_workdirs(self) -> list[str]:
        out: list[str] = []
        for p in [self.workdir, *self.extra_workdirs]:
            s = (p or "").strip()
            if s and s not in out:
                out.append(s)
        return out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Conversation:
    """A single chat thread inside a Project with isolated CLI session IDs."""

    id: str
    project_id: str
    title: str
    pinned: bool = False
    unread: int = 0
    last_employee_id: str = ""
    bound_employee_id: str = ""  # native employee for imported local CLI/App sessions
    external_source: str = ""  # codex_app | codex_cli | antigravity_app | antigravity_cli | claude_app | claude_cli
    external_id: str = ""  # native thread/conversation/session ID
    sessions: dict[str, str] = field(default_factory=dict)  # employee_id -> cli session_id
    session_cursors: dict[str, str] = field(default_factory=dict)  # employee_id -> last synced message id
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChatMessage:
    id: str
    conversation_id: str
    sender_type: str  # "user" | "agent" | "system"
    sender_id: str
    sender_name: str
    engine: str = ""
    content: str = ""
    timestamp: str = field(default_factory=now_iso)
    status: str = "done"  # "streaming" | "done" | "error" | "stopped"
    tool_events: list[str] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    meta: str = ""
    simulated: bool = False
    attachments: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChatMessage":
        d = dict(data)
        if "conversation_id" not in d and "room_id" in d:
            d["conversation_id"] = d.pop("room_id")
        valid = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        msg = cls(**valid)
        if msg.status == "streaming":
            msg.status = "stopped"
        return msg


@dataclass
class TrustedDevice:
    """A hardware-bound mobile device trusted to remotely control this desktop workbench."""

    device_id: str  # SHA-256 hex binding Android hardware ID + ECDSA public key
    android_id: str = ""
    device_name: str = ""
    brand: str = ""
    manufacturer: str = ""
    model: str = ""
    os_version: str = ""
    sdk_int: int = 0
    abi: str = ""
    app_version: str = ""
    public_key_pem: str = ""
    key_fingerprint: str = ""  # colon-separated short SHA-256 fingerprint
    status: str = "trusted"  # "trusted" | "revoked"
    last_ip: str = ""
    paired_at: str = field(default_factory=now_iso)
    last_seen: str = field(default_factory=now_iso)

    @property
    def hardware_summary(self) -> str:
        parts = []
        hw = f"{self.brand} {self.model}".strip() if self.brand.lower() not in self.model.lower() else self.model
        if hw:
            parts.append(hw)
        if self.os_version:
            sdk_part = f" (SDK {self.sdk_int})" if self.sdk_int else ""
            parts.append(f"Android {self.os_version}{sdk_part}")
        if self.abi:
            parts.append(self.abi)
        return " · ".join(parts) or "Android 设备"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AppSettings:
    user_name: str = "我"
    user_avatar_path: str = ""
    default_workdir: str = ""
    timeout_seconds: int = 0
    use_session_resume: bool = True
    desktop_notify: bool = True
    simulation_mode: bool = False
    proxy_url: str = ""  # optional explicit proxy URL; empty = use system network environment
    remote_enabled: bool = False
    remote_port: int = 18765
    remote_prefix: str = ""
    remote_custom_url: str = ""
    remote_ssh_target: str = ""
    remote_ssh_key: str = ""
    remote_ssh_remote_port: int = 18765
    composer_height: int = 168
    claude_interactive_migrated: bool = False
    engines: dict[str, EngineConfig] = field(default_factory=dict)

    def ensure_defaults(self, fallback_workdir: str) -> None:
        if not self.default_workdir:
            self.default_workdir = fallback_workdir
        defaults = {
            "antigravity": EngineConfig(
                engine="antigravity",
                executable="",
                backend="cli",
                default_model="",
                permission_mode="full_auto",
            ),
            "codex": EngineConfig(
                engine="codex",
                executable="",
                backend="cli",
                default_model="",
                permission_mode="full_auto",
            ),
            "claude": EngineConfig(
                engine="claude",
                executable="",
                backend="interactive",
                default_model="",
                permission_mode="accept_edit",
            ),
            "deepseek": EngineConfig(
                engine="deepseek",
                executable="",
                backend="cli",
                default_model="",
                permission_mode="full_auto",
            ),
            "custom": EngineConfig(
                engine="custom",
                executable="",
                backend="template",
                default_model="",
                permission_mode="default",
                custom_template="",
            ),
        }
        for key, cfg in defaults.items():
            if key not in self.engines:
                self.engines[key] = cfg
        ds = self.engines["deepseek"]
        ds.backend = "cli"
        if ds.default_model in ("deepseek-chat", "deepseek-reasoner"):
            ds.default_model = ""
        if not ds.permission_mode or ds.permission_mode == "default":
            ds.permission_mode = "full_auto"
        cl = self.engines["claude"]
        if not self.claude_interactive_migrated:
            if cl.backend in ("", "cli"):
                cl.backend = "interactive"
            self.claude_interactive_migrated = True
        if cl.backend not in ("interactive", "cli"):
            cl.backend = "interactive"
        self.composer_height = max(112, min(520, int(self.composer_height or 168)))
        self.remote_ssh_remote_port = max(1, min(65535, int(self.remote_ssh_remote_port or 18765)))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["engines"] = {k: v.to_dict() for k, v in self.engines.items()}
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any], fallback_workdir: str) -> "AppSettings":
        raw_engines = data.get("engines", {})
        engines = {k: EngineConfig.from_dict(v) for k, v in raw_engines.items() if isinstance(v, dict)}
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k != "engines"}
        settings = cls(**valid, engines=engines)
        settings.ensure_defaults(fallback_workdir)
        return settings


def default_employees() -> list[Employee]:
    """Four built-in direct AI employees without artificial role labels or system prompts."""
    return [
        Employee(
            id="emp_agy",
            name="Antigravity",
            role="",
            engine="antigravity",
            color="#4F46E5",
            initials="AG",
            system_prompt="",
        ),
        Employee(
            id="emp_codex",
            name="Codex",
            role="",
            engine="codex",
            color="#0F766E",
            initials="CX",
            system_prompt="",
        ),
        Employee(
            id="emp_claude",
            name="Claude",
            role="",
            engine="claude",
            color="#C26D1F",
            initials="CC",
            system_prompt="",
        ),
        Employee(
            id="emp_deepseek",
            name="DeepSeek",
            role="",
            engine="deepseek",
            color="#2563EB",
            initials="DS",
            system_prompt="",
        ),
    ]


def build_default_seed(
    default_workdir: str,
) -> tuple[AppSettings, list[Employee], list[Project], list[Conversation], dict[str, list[ChatMessage]]]:
    """Create initial settings, 4 built-in employees, starter project, and starter conversation."""
    settings = AppSettings(default_workdir=default_workdir)
    settings.ensure_defaults(default_workdir)
    employees = default_employees()
    ts = now_iso()

    proj = Project(
        id="proj_general",
        name="通用工作台",
        workdir=default_workdir,
        extra_workdirs=[],
        description="",
        dispatch_mode="sequential",
        default_target="sticky_last",
        auto_relay=True,
        max_relay_rounds=2,
        pinned=True,
        created_at=ts,
        updated_at=ts,
    )
    conv = Conversation(
        id="conv_welcome",
        project_id=proj.id,
        title="日常协作对话",
        pinned=False,
        unread=0,
        last_employee_id="",
        created_at=ts,
        updated_at=ts,
    )
    msgs = {
        conv.id: [
            ChatMessage(
                id=new_id("msg"),
                conversation_id=conv.id,
                sender_type="system",
                sender_id="system",
                sender_name="系统",
                content="点击输入栏头像或键入 @ 呼叫 Antigravity / Codex / Claude / DeepSeek · 后续不 @ 将自动延续上次 @ 的员工",
                timestamp=ts,
            ),
        ]
    }
    return settings, employees, [proj], [conv], msgs
