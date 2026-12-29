"""SQLite-backed relational persistence for Projects, Conversations, Messages, Employees, and Settings."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .models import (
    BUILTIN_EMPLOYEE_IDS,
    LEGACY_BUILTIN_NAMES,
    AppSettings,
    ChatMessage,
    Conversation,
    Employee,
    Project,
    TrustedDevice,
    build_default_seed,
    default_employees,
    new_id,
    now_iso,
)
from .paths import get_app_dir, get_db_file, get_default_workspace_dir, get_legacy_state_file


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS employees (
    id TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '#4F46E5',
    initials TEXT NOT NULL DEFAULT 'AI',
    system_prompt TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    reasoning_effort TEXT NOT NULL DEFAULT '',
    codex_speed TEXT NOT NULL DEFAULT '',
    permission_mode TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    extra_args TEXT NOT NULL DEFAULT '',
    avatar_path TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    workdir TEXT NOT NULL,
    extra_workdirs TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    dispatch_mode TEXT NOT NULL DEFAULT 'sequential',
    default_target TEXT NOT NULL DEFAULT 'sticky_last',
    auto_relay INTEGER NOT NULL DEFAULT 1,
    max_relay_rounds INTEGER NOT NULL DEFAULT 2,
    pinned INTEGER NOT NULL DEFAULT 0,
    collapsed INTEGER NOT NULL DEFAULT 0,
    muted_members TEXT NOT NULL DEFAULT '[]',
    external_bindings TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    title TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    unread INTEGER NOT NULL DEFAULT 0,
    last_employee_id TEXT NOT NULL DEFAULT '',
    bound_employee_id TEXT NOT NULL DEFAULT '',
    external_source TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_sessions (
    conversation_id TEXT NOT NULL,
    employee_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    last_seen_msg_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (conversation_id, employee_id),
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    conversation_id TEXT NOT NULL,
    sender_type TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    engine TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    timestamp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'done',
    tool_events TEXT NOT NULL DEFAULT '[]',
    timeline TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '',
    simulated INTEGER NOT NULL DEFAULT 0,
    attachments TEXT NOT NULL DEFAULT '[]',
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_conv_project ON conversations(project_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, seq ASC);

CREATE TABLE IF NOT EXISTS trusted_devices (
    device_id TEXT PRIMARY KEY,
    android_id TEXT NOT NULL DEFAULT '',
    device_name TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    manufacturer TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    os_version TEXT NOT NULL DEFAULT '',
    sdk_int INTEGER NOT NULL DEFAULT 0,
    abi TEXT NOT NULL DEFAULT '',
    app_version TEXT NOT NULL DEFAULT '',
    public_key_pem TEXT NOT NULL DEFAULT '',
    key_fingerprint TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'trusted',
    last_ip TEXT NOT NULL DEFAULT '',
    paired_at TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
"""


class WorkspaceStore:
    """SQLite database store (WAL mode) managing Projects, Conversations, Messages, Employees, and Settings."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_db_file()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_workdir = str(get_default_workspace_dir())

        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.executescript(SCHEMA_SQL)
        self._ensure_schema_migrations()
        self.conn.commit()

        self.settings: AppSettings = AppSettings(default_workdir=self.default_workdir)
        self.employees: list[Employee] = []
        self.projects: list[Project] = []
        self.conversations: list[Conversation] = []
        self.trusted_devices: list[TrustedDevice] = []
        self._messages_cache: dict[str, list[ChatMessage]] = {}

        self._bootstrap_or_load()

    def _ensure_schema_migrations(self) -> None:
        """Add new columns safely on existing SQLite databases."""
        emp_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(employees)").fetchall()}
        if "reasoning_effort" not in emp_cols:
            self.conn.execute("ALTER TABLE employees ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT ''")
        if "codex_speed" not in emp_cols:
            self.conn.execute("ALTER TABLE employees ADD COLUMN codex_speed TEXT NOT NULL DEFAULT ''")

        proj_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(projects)").fetchall()}
        if "extra_workdirs" not in proj_cols:
            self.conn.execute("ALTER TABLE projects ADD COLUMN extra_workdirs TEXT NOT NULL DEFAULT '[]'")
        if "external_bindings" not in proj_cols:
            self.conn.execute("ALTER TABLE projects ADD COLUMN external_bindings TEXT NOT NULL DEFAULT '{}'")

        conv_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(conversations)").fetchall()}
        if "bound_employee_id" not in conv_cols:
            self.conn.execute("ALTER TABLE conversations ADD COLUMN bound_employee_id TEXT NOT NULL DEFAULT ''")
        if "external_source" not in conv_cols:
            self.conn.execute("ALTER TABLE conversations ADD COLUMN external_source TEXT NOT NULL DEFAULT ''")
        if "external_id" not in conv_cols:
            self.conn.execute("ALTER TABLE conversations ADD COLUMN external_id TEXT NOT NULL DEFAULT ''")

        sess_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(conversation_sessions)").fetchall()}
        if "last_seen_msg_id" not in sess_cols:
            self.conn.execute("ALTER TABLE conversation_sessions ADD COLUMN last_seen_msg_id TEXT NOT NULL DEFAULT ''")

        msg_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "timeline" not in msg_cols:
            self.conn.execute("ALTER TABLE messages ADD COLUMN timeline TEXT NOT NULL DEFAULT '[]'")

    def close(self) -> None:
        try:
            self.conn.commit()
            self.conn.close()
        except Exception:
            pass

    def _bootstrap_or_load(self) -> None:
        emp_count = self.conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        proj_count = self.conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]

        if emp_count == 0 and proj_count == 0:
            legacy = get_legacy_state_file()
            if self.db_path == get_db_file() and legacy.is_file():
                if not self._migrate_legacy_json(legacy):
                    self._seed_defaults()
            else:
                self._seed_defaults()

        self.reload_all()
        self._migrate_existing_records_v5()

        # Guarantee built-in employees, at least one project and one conversation exist
        existing_ids = {e.id for e in self.employees}
        missing_builtins = [e for e in default_employees() if e.id not in existing_ids]
        if missing_builtins:
            for emp in missing_builtins:
                self.upsert_employee(emp)
            self.reload_all()

        if not self.projects:
            proj = self.create_project("通用工作台", self.default_workdir, pinned=True)
            self.create_conversation(proj.id, "日常协作对话")
        elif not self.conversations:
            self.create_conversation(self.projects[0].id, "新对话")

    def _migrate_existing_records_v5(self) -> None:
        """Upgrade legacy v4 built-in role-suffixed names/system prompts and 'all' routing cleanly."""
        changed = False
        for emp in self.employees:
            emp_dirty = False
            if emp.id in LEGACY_BUILTIN_NAMES:
                old_name, new_name = LEGACY_BUILTIN_NAMES[emp.id]
                if emp.name == old_name:
                    emp.name = new_name
                    emp.role = ""
                    emp.system_prompt = ""
                    emp_dirty = True
                elif emp.role or emp.system_prompt:
                    emp.role = ""
                    emp.system_prompt = ""
                    emp_dirty = True
            # Migrate legacy DeepSeek API model/effort values to DeepSeek Harness CLI defaults
            if emp.engine == "deepseek":
                if emp.model in ("deepseek-chat", "deepseek-reasoner"):
                    emp.model = ""
                    emp_dirty = True
                if emp.reasoning_effort == "standard":
                    emp.reasoning_effort = ""
                    emp_dirty = True
                elif emp.reasoning_effort == "reasoner":
                    emp.reasoning_effort = "high"
                    emp_dirty = True
            if emp_dirty:
                self.upsert_employee(emp)
                changed = True
        for proj in self.projects:
            if proj.default_target != "sticky_last":
                proj.default_target = "sticky_last"
                self.update_project(proj)
                changed = True
        if changed:
            self.reload_all()

    def _seed_defaults(self) -> None:
        settings, employees, projects, conversations, messages = build_default_seed(self.default_workdir)
        self.settings = settings
        self.save_settings()
        for idx, emp in enumerate(employees):
            self.upsert_employee(emp, sort_order=idx)
        for proj in projects:
            self._insert_project_row(proj)
        for conv in conversations:
            self._insert_conversation_row(conv)
        for cid, msg_list in messages.items():
            for msg in msg_list:
                self._insert_message_row(msg)
        self.conn.commit()

    def _migrate_legacy_json(self, legacy_path: Path) -> bool:
        """One-time migration from legacy workspace_state.json into SQLite."""
        try:
            raw: dict[str, Any] = json.loads(legacy_path.read_text(encoding="utf-8"))
        except Exception:
            return False

        app_root_str = str(get_app_dir())
        settings = AppSettings.from_dict(raw.get("settings", {}), self.default_workdir)
        if Path(settings.default_workdir).resolve() == Path(app_root_str).resolve():
            settings.default_workdir = self.default_workdir
        self.settings = settings
        self.save_settings()

        for idx, emp in enumerate(default_employees()):
            self.upsert_employee(emp, sort_order=idx)

        ts = now_iso()
        proj = Project(
            id="proj_general",
            name="通用工作台",
            workdir=self.default_workdir,
            extra_workdirs=[],
            default_target="sticky_last",
            pinned=True,
            created_at=ts,
            updated_at=ts,
        )
        self._insert_project_row(proj)

        raw_rooms = raw.get("rooms", [])
        raw_msgs = raw.get("messages", {})
        created_any = False
        for r in raw_rooms:
            rid = r.get("id", "")
            r_msgs = raw_msgs.get(rid, [])
            if not r_msgs:
                continue
            conv = Conversation(
                id=new_id("conv"),
                project_id=proj.id,
                title=r.get("name") or "迁移对话",
                pinned=bool(r.get("pinned", False)),
                created_at=ts,
                updated_at=r_msgs[-1].get("timestamp", ts),
            )
            self._insert_conversation_row(conv)
            for m in r_msgs:
                cm = ChatMessage.from_dict({**m, "conversation_id": conv.id})
                self._insert_message_row(cm)
            created_any = True

        if not created_any:
            conv = Conversation(
                id="conv_welcome",
                project_id=proj.id,
                title="日常协作对话",
                created_at=ts,
                updated_at=ts,
            )
            self._insert_conversation_row(conv)
            self._insert_message_row(
                ChatMessage(
                    id=new_id("msg"),
                    conversation_id=conv.id,
                    sender_type="system",
                    sender_id="system",
                    sender_name="系统",
                    content="点击输入栏头像或键入 @ 指定 AI 员工 · 后续不 @ 将自动延续上次 @ 的员工",
                    timestamp=ts,
                )
            )
        self.conn.commit()
        try:
            legacy_path.replace(legacy_path.with_suffix(".legacy.json"))
        except OSError:
            pass
        return True

    def reload_all(self) -> None:
        # Settings
        row = self.conn.execute("SELECT value FROM settings WHERE key='app_settings'").fetchone()
        if row:
            raw_settings = json.loads(row["value"])
            need_save = not bool(raw_settings.get("claude_interactive_migrated"))
            self.settings = AppSettings.from_dict(raw_settings, self.default_workdir)
            if need_save:
                self.save_settings()
        else:
            self.settings = AppSettings(default_workdir=self.default_workdir)
            self.settings.ensure_defaults(self.default_workdir)

        # Employees
        self.employees = []
        for r in self.conn.execute("SELECT * FROM employees ORDER BY sort_order ASC, rowid ASC"):
            keys = r.keys()
            self.employees.append(
                Employee(
                    id=r["id"],
                    name=r["name"],
                    role=r["role"],
                    engine=r["engine"],
                    color=r["color"],
                    initials=r["initials"],
                    system_prompt=r["system_prompt"],
                    model=r["model"],
                    reasoning_effort=r["reasoning_effort"] if "reasoning_effort" in keys else "",
                    codex_speed=r["codex_speed"],
                    permission_mode=r["permission_mode"],
                    enabled=bool(r["enabled"]),
                    extra_args=r["extra_args"],
                    avatar_path=r["avatar_path"],
                )
            )

        # Projects
        self.projects = []
        for r in self.conn.execute("SELECT * FROM projects ORDER BY pinned DESC, updated_at DESC"):
            keys = r.keys()
            raw_extra = r["extra_workdirs"] if "extra_workdirs" in keys else "[]"
            try:
                extra_dirs = [str(p) for p in json.loads(raw_extra or "[]") if p]
            except Exception:
                extra_dirs = []
            raw_bind = r["external_bindings"] if "external_bindings" in keys else "{}"
            try:
                ext_bindings = {str(k): str(v) for k, v in (json.loads(raw_bind or "{}") or {}).items() if v}
            except Exception:
                ext_bindings = {}
            self.projects.append(
                Project(
                    id=r["id"],
                    name=r["name"],
                    workdir=r["workdir"],
                    extra_workdirs=extra_dirs,
                    description=r["description"],
                    dispatch_mode=r["dispatch_mode"],
                    default_target=r["default_target"],
                    auto_relay=bool(r["auto_relay"]),
                    max_relay_rounds=int(r["max_relay_rounds"]),
                    pinned=bool(r["pinned"]),
                    collapsed=bool(r["collapsed"]),
                    muted_members=json.loads(r["muted_members"] or "[]"),
                    external_bindings=ext_bindings,
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                )
            )

        # Sessions & incremental sync cursors map
        sess_map: dict[str, dict[str, str]] = {}
        cursor_map: dict[str, dict[str, str]] = {}
        for r in self.conn.execute(
            "SELECT conversation_id, employee_id, session_id, last_seen_msg_id FROM conversation_sessions"
        ):
            sess_map.setdefault(r["conversation_id"], {})[r["employee_id"]] = r["session_id"]
            if r["last_seen_msg_id"]:
                cursor_map.setdefault(r["conversation_id"], {})[r["employee_id"]] = r["last_seen_msg_id"]

        # Conversations
        self.conversations = []
        for r in self.conn.execute("SELECT * FROM conversations ORDER BY pinned DESC, updated_at DESC"):
            cid = r["id"]
            ckeys = r.keys()
            self.conversations.append(
                Conversation(
                    id=cid,
                    project_id=r["project_id"],
                    title=r["title"],
                    pinned=bool(r["pinned"]),
                    unread=int(r["unread"]),
                    last_employee_id=r["last_employee_id"] or "",
                    bound_employee_id=(r["bound_employee_id"] or "") if "bound_employee_id" in ckeys else "",
                    external_source=(r["external_source"] or "") if "external_source" in ckeys else "",
                    external_id=(r["external_id"] or "") if "external_id" in ckeys else "",
                    sessions=sess_map.get(cid, {}),
                    session_cursors=cursor_map.get(cid, {}),
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                )
            )

        # Trusted mobile devices
        self.trusted_devices = []
        for r in self.conn.execute("SELECT * FROM trusted_devices ORDER BY status DESC, last_seen DESC"):
            self.trusted_devices.append(
                TrustedDevice(
                    device_id=r["device_id"],
                    android_id=r["android_id"] or "",
                    device_name=r["device_name"] or "",
                    brand=r["brand"] or "",
                    manufacturer=r["manufacturer"] or "",
                    model=r["model"] or "",
                    os_version=r["os_version"] or "",
                    sdk_int=int(r["sdk_int"] or 0),
                    abi=r["abi"] or "",
                    app_version=r["app_version"] or "",
                    public_key_pem=r["public_key_pem"] or "",
                    key_fingerprint=r["key_fingerprint"] or "",
                    status=r["status"] or "trusted",
                    last_ip=r["last_ip"] or "",
                    paired_at=r["paired_at"] or "",
                    last_seen=r["last_seen"] or "",
                )
            )

    # ------------------------------------------------------------------
    # Trusted Mobile Devices
    # ------------------------------------------------------------------
    def get_trusted_device(self, device_id: str) -> TrustedDevice | None:
        return next((d for d in self.trusted_devices if d.device_id == device_id), None)

    def upsert_trusted_device(self, dev: TrustedDevice) -> None:
        self.conn.execute(
            """
            INSERT INTO trusted_devices(
                device_id, android_id, device_name, brand, manufacturer, model, os_version, sdk_int,
                abi, app_version, public_key_pem, key_fingerprint, status, last_ip, paired_at, last_seen
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                android_id=excluded.android_id, device_name=excluded.device_name,
                brand=excluded.brand, manufacturer=excluded.manufacturer, model=excluded.model,
                os_version=excluded.os_version, sdk_int=excluded.sdk_int, abi=excluded.abi,
                app_version=excluded.app_version, public_key_pem=excluded.public_key_pem,
                key_fingerprint=excluded.key_fingerprint, status=excluded.status,
                last_ip=excluded.last_ip, last_seen=excluded.last_seen
            """,
            (
                dev.device_id, dev.android_id, dev.device_name, dev.brand, dev.manufacturer, dev.model,
                dev.os_version, int(dev.sdk_int), dev.abi, dev.app_version, dev.public_key_pem,
                dev.key_fingerprint, dev.status, dev.last_ip, dev.paired_at, dev.last_seen,
            ),
        )
        self.conn.commit()
        found = next((i for i, d in enumerate(self.trusted_devices) if d.device_id == dev.device_id), None)
        if found is not None:
            self.trusted_devices[found] = dev
        else:
            self.trusted_devices.insert(0, dev)

    def touch_trusted_device(self, device_id: str, ip: str = "") -> None:
        ts = now_iso()
        dev = self.get_trusted_device(device_id)
        if dev is not None:
            dev.last_seen = ts
            if ip:
                dev.last_ip = ip
        if ip:
            self.conn.execute(
                "UPDATE trusted_devices SET last_seen=?, last_ip=? WHERE device_id=?",
                (ts, ip, device_id),
            )
        else:
            self.conn.execute(
                "UPDATE trusted_devices SET last_seen=? WHERE device_id=?",
                (ts, device_id),
            )
        self.conn.commit()

    def rename_trusted_device(self, device_id: str, new_name: str) -> None:
        cleaned = new_name.strip()
        if not cleaned:
            return
        dev = self.get_trusted_device(device_id)
        if dev is not None:
            dev.device_name = cleaned
        self.conn.execute("UPDATE trusted_devices SET device_name=? WHERE device_id=?", (cleaned, device_id))
        self.conn.commit()

    def revoke_trusted_device(self, device_id: str) -> None:
        dev = self.get_trusted_device(device_id)
        if dev is not None:
            dev.status = "revoked"
        self.conn.execute("UPDATE trusted_devices SET status='revoked' WHERE device_id=?", (device_id,))
        self.conn.commit()

    def delete_trusted_device(self, device_id: str) -> None:
        self.conn.execute("DELETE FROM trusted_devices WHERE device_id=?", (device_id,))
        self.conn.commit()
        self.trusted_devices = [d for d in self.trusted_devices if d.device_id != device_id]

    # ------------------------------------------------------------------
    # Settings & Employees
    # ------------------------------------------------------------------
    def save_settings(self) -> None:
        payload = json.dumps(self.settings.to_dict(), ensure_ascii=False)
        self.conn.execute(
            "INSERT INTO settings(key, value) VALUES('app_settings', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (payload,),
        )
        self.conn.commit()

    def get_employee(self, emp_id: str) -> Employee | None:
        return next((e for e in self.employees if e.id == emp_id), None)

    def upsert_employee(self, emp: Employee, sort_order: int | None = None) -> None:
        if sort_order is None:
            existing_idx = next((i for i, e in enumerate(self.employees) if e.id == emp.id), None)
            sort_order = existing_idx if existing_idx is not None else len(self.employees)
        self.conn.execute(
            """
            INSERT INTO employees(id, sort_order, name, role, engine, color, initials, system_prompt,
                                  model, reasoning_effort, permission_mode, enabled, extra_args, avatar_path, codex_speed)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, role=excluded.role, engine=excluded.engine, color=excluded.color,
                initials=excluded.initials, system_prompt=excluded.system_prompt, model=excluded.model,
                reasoning_effort=excluded.reasoning_effort, permission_mode=excluded.permission_mode,
                codex_speed=excluded.codex_speed,
                enabled=excluded.enabled, extra_args=excluded.extra_args, avatar_path=excluded.avatar_path
            """,
            (
                emp.id, sort_order, emp.name, emp.role, emp.engine, emp.color, emp.initials,
                emp.system_prompt, emp.model, emp.reasoning_effort, emp.permission_mode,
                int(emp.enabled), emp.extra_args, emp.avatar_path, emp.codex_speed,
            ),
        )
        self.conn.commit()
        found = next((i for i, e in enumerate(self.employees) if e.id == emp.id), None)
        if found is not None:
            self.employees[found] = emp
        else:
            self.employees.append(emp)

    def delete_employee(self, emp_id: str) -> bool:
        """Delete a custom employee. Built-in 4 employees are protected and cannot be deleted."""
        if emp_id in BUILTIN_EMPLOYEE_IDS:
            return False
        self.conn.execute("DELETE FROM employees WHERE id=?", (emp_id,))
        self.conn.commit()
        self.employees = [e for e in self.employees if e.id != emp_id]
        return True

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------
    def _insert_project_row(self, p: Project) -> None:
        self.conn.execute(
            """
            INSERT INTO projects(id, name, workdir, extra_workdirs, description, dispatch_mode, default_target,
                                 auto_relay, max_relay_rounds, pinned, collapsed, muted_members,
                                 external_bindings, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p.id, p.name, p.workdir, json.dumps(p.extra_workdirs, ensure_ascii=False),
                p.description, p.dispatch_mode, p.default_target,
                int(p.auto_relay), int(p.max_relay_rounds), int(p.pinned), int(p.collapsed),
                json.dumps(p.muted_members, ensure_ascii=False),
                json.dumps(p.external_bindings, ensure_ascii=False),
                p.created_at, p.updated_at,
            ),
        )

    def get_project(self, project_id: str) -> Project | None:
        return next((p for p in self.projects if p.id == project_id), None)

    def find_project_by_workdir(self, workdir: str) -> Project | None:
        raw = (workdir or "").strip()
        if not raw:
            return None
        try:
            key = str(Path(raw).resolve()).lower()
        except OSError:
            key = raw.replace("/", "\\").rstrip("\\").lower()
        for p in self.projects:
            try:
                pk = str(Path(p.workdir).resolve()).lower()
            except OSError:
                pk = (p.workdir or "").replace("/", "\\").rstrip("\\").lower()
            if pk == key:
                return p
        return None

    def create_project(
        self,
        name: str,
        workdir: str,
        *,
        extra_workdirs: list[str] | None = None,
        description: str = "",
        dispatch_mode: str = "sequential",
        default_target: str = "sticky_last",
        pinned: bool = False,
        external_bindings: dict[str, str] | None = None,
    ) -> Project:
        ts = now_iso()
        cleaned_extra = [p.strip() for p in (extra_workdirs or []) if p and p.strip() and p.strip() != workdir.strip()]
        proj = Project(
            id=new_id("proj"),
            name=name.strip(),
            workdir=workdir.strip(),
            extra_workdirs=cleaned_extra,
            description=description.strip(),
            dispatch_mode=dispatch_mode,
            default_target=default_target,
            pinned=pinned,
            external_bindings=dict(external_bindings or {}),
            created_at=ts,
            updated_at=ts,
        )
        self._insert_project_row(proj)
        self.conn.commit()
        self.projects.insert(0, proj)
        return proj

    def update_project(self, proj: Project, touch: bool = False) -> None:
        if touch:
            proj.updated_at = now_iso()
        self.conn.execute(
            """
            UPDATE projects SET
                name=?, workdir=?, extra_workdirs=?, description=?, dispatch_mode=?, default_target=?,
                auto_relay=?, max_relay_rounds=?, pinned=?, collapsed=?, muted_members=?, external_bindings=?, updated_at=?
            WHERE id=?
            """,
            (
                proj.name, proj.workdir, json.dumps(proj.extra_workdirs, ensure_ascii=False),
                proj.description, proj.dispatch_mode, proj.default_target,
                int(proj.auto_relay), int(proj.max_relay_rounds), int(proj.pinned), int(proj.collapsed),
                json.dumps(proj.muted_members, ensure_ascii=False),
                json.dumps(proj.external_bindings, ensure_ascii=False),
                proj.updated_at, proj.id,
            ),
        )
        self.conn.commit()

    def delete_project(self, project_id: str) -> None:
        """Delete project and its DB conversations/messages (never touches external files on disk)."""
        conv_ids = [c.id for c in self.conversations if c.project_id == project_id]
        for cid in conv_ids:
            self._messages_cache.pop(cid, None)
        self.conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
        self.conn.commit()
        self.projects = [p for p in self.projects if p.id != project_id]
        self.conversations = [c for c in self.conversations if c.project_id != project_id]

    # ------------------------------------------------------------------
    # Conversations & CLI Sessions
    # ------------------------------------------------------------------
    def _insert_conversation_row(self, c: Conversation) -> None:
        self.conn.execute(
            """
            INSERT INTO conversations(id, project_id, title, pinned, unread, last_employee_id,
                                      bound_employee_id, external_source, external_id, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                c.id, c.project_id, c.title, int(c.pinned), int(c.unread), c.last_employee_id,
                c.bound_employee_id, c.external_source, c.external_id, c.created_at, c.updated_at,
            ),
        )

    def get_conversation(self, conv_id: str) -> Conversation | None:
        return next((c for c in self.conversations if c.id == conv_id), None)

    def find_conversation_by_external(self, external_id: str, external_source: str = "") -> Conversation | None:
        eid = (external_id or "").strip()
        if not eid:
            return None
        for c in self.conversations:
            if c.external_id == eid and (not external_source or c.external_source == external_source):
                return c
        # Also match conversations whose CLI session is already linked to this external ID
        for c in self.conversations:
            if eid in c.sessions.values():
                return c
        return None

    def get_project_conversations(self, project_id: str) -> list[Conversation]:
        items = [c for c in self.conversations if c.project_id == project_id]
        items.sort(key=lambda c: (not c.pinned, _invert_ts(c.updated_at)))
        return items

    def create_conversation(
        self,
        project_id: str,
        title: str = "新对话",
        *,
        bound_employee_id: str = "",
        external_source: str = "",
        external_id: str = "",
    ) -> Conversation:
        ts = now_iso()
        conv = Conversation(
            id=new_id("conv"),
            project_id=project_id,
            title=title.strip() or "新对话",
            last_employee_id=bound_employee_id,
            bound_employee_id=bound_employee_id,
            external_source=external_source,
            external_id=external_id,
            created_at=ts,
            updated_at=ts,
        )
        self._insert_conversation_row(conv)
        proj = self.get_project(project_id)
        if proj is not None:
            proj.updated_at = ts
            proj.collapsed = False
            self.conn.execute("UPDATE projects SET collapsed=0, updated_at=? WHERE id=?", (ts, proj.id))
        self.conn.commit()
        self.conversations.insert(0, conv)
        self._messages_cache[conv.id] = []
        return conv

    def update_conversation(self, conv: Conversation, touch: bool = False) -> None:
        if touch:
            conv.updated_at = now_iso()
        self.conn.execute(
            """
            UPDATE conversations SET
                title=?, pinned=?, unread=?, last_employee_id=?,
                bound_employee_id=?, external_source=?, external_id=?, updated_at=?
            WHERE id=?
            """,
            (
                conv.title, int(conv.pinned), int(conv.unread), conv.last_employee_id,
                conv.bound_employee_id, conv.external_source, conv.external_id, conv.updated_at, conv.id,
            ),
        )
        self.conn.commit()

    def set_session_id(
        self,
        conv_id: str,
        employee_id: str,
        session_id: str,
        last_seen_msg_id: str = "",
    ) -> None:
        if not session_id:
            return
        conv = self.get_conversation(conv_id)
        if conv is not None:
            conv.sessions[employee_id] = session_id
            if last_seen_msg_id:
                conv.session_cursors[employee_id] = last_seen_msg_id
        self.conn.execute(
            """
            INSERT INTO conversation_sessions(conversation_id, employee_id, session_id, last_seen_msg_id, updated_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id, employee_id) DO UPDATE SET
                session_id=excluded.session_id,
                last_seen_msg_id=CASE WHEN excluded.last_seen_msg_id <> '' THEN excluded.last_seen_msg_id ELSE conversation_sessions.last_seen_msg_id END,
                updated_at=excluded.updated_at
            """,
            (conv_id, employee_id, session_id, last_seen_msg_id, now_iso()),
        )
        self.conn.commit()

    def delete_conversation(self, conv_id: str) -> None:
        self._messages_cache.pop(conv_id, None)
        self.conn.execute("DELETE FROM conversations WHERE id=?", (conv_id,))
        self.conn.commit()
        self.conversations = [c for c in self.conversations if c.id != conv_id]

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    def _insert_message_row(self, msg: ChatMessage) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO messages(id, conversation_id, sender_type, sender_id, sender_name,
                                            engine, content, timestamp, status, tool_events, timeline, meta,
                                            simulated, attachments)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg.id, msg.conversation_id, msg.sender_type, msg.sender_id, msg.sender_name,
                msg.engine, msg.content, msg.timestamp, msg.status,
                json.dumps(msg.tool_events, ensure_ascii=False),
                json.dumps(msg.timeline, ensure_ascii=False),
                msg.meta,
                int(msg.simulated), json.dumps(msg.attachments, ensure_ascii=False),
            ),
        )

    def get_messages(self, conv_id: str) -> list[ChatMessage]:
        if conv_id in self._messages_cache:
            return self._messages_cache[conv_id]
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY seq ASC",
            (conv_id,),
        ).fetchall()
        items = []
        for r in rows:
            status = r["status"]
            if status == "streaming":
                status = "stopped"
            rkeys = r.keys()
            raw_tl = r["timeline"] if "timeline" in rkeys else "[]"
            try:
                tl = json.loads(raw_tl or "[]")
                if not isinstance(tl, list):
                    tl = []
            except Exception:
                tl = []
            items.append(
                ChatMessage(
                    id=r["id"],
                    conversation_id=r["conversation_id"],
                    sender_type=r["sender_type"],
                    sender_id=r["sender_id"],
                    sender_name=r["sender_name"],
                    engine=r["engine"],
                    content=r["content"],
                    timestamp=r["timestamp"],
                    status=status,
                    tool_events=json.loads(r["tool_events"] or "[]"),
                    timeline=tl,
                    meta=r["meta"],
                    simulated=bool(r["simulated"]),
                    attachments=json.loads(r["attachments"] or "[]"),
                )
            )
        self._messages_cache[conv_id] = items
        return items

    def get_message_seq(self, msg_id: str) -> int:
        if not msg_id:
            return 0
        r = self.conn.execute("SELECT seq FROM messages WHERE id=? LIMIT 1", (msg_id,)).fetchone()
        return int(r["seq"]) if r else 0

    def get_conversation_mobile_summary(self, conv_id: str) -> dict[str, Any]:
        """Fast summary of latest message + recent completed agent seqs for mobile home list & unread badges."""
        last_r = self.conn.execute(
            "SELECT seq, id, sender_type, sender_id, sender_name, content, timestamp, status "
            "FROM messages WHERE conversation_id=? ORDER BY seq DESC LIMIT 1",
            (conv_id,),
        ).fetchone()
        done_rows = self.conn.execute(
            "SELECT seq, id, timestamp FROM messages "
            "WHERE conversation_id=? AND sender_type='agent' AND status IN ('done','error') "
            "AND content NOT IN ('（已在处理中途接收实时插话）','（无回复内容）','（已停止生成）','No response requested.') "
            "ORDER BY seq DESC LIMIT 50",
            (conv_id,),
        ).fetchall()
        done_seqs = [int(r["seq"]) for r in reversed(done_rows)]
        last_done_seq = done_seqs[-1] if done_seqs else 0
        last_done_id = str(done_rows[0]["id"]) if done_rows else ""
        if not last_r:
            return {
                "preview": "",
                "last_ts": "",
                "last_seq": 0,
                "last_sender_type": "",
                "last_sender_id": "",
                "last_sender_name": "",
                "last_done_agent_seq": last_done_seq,
                "last_done_agent_id": last_done_id,
                "done_agent_seqs": done_seqs,
            }
        clean_body = _clean_preview_text(str(last_r["content"] or ""))
        if not clean_body:
            clean_body = "…" if str(last_r["status"] or "") == "streaming" else "[附件]"
        prefix = "" if last_r["sender_type"] == "system" else f"{last_r['sender_name']}: "
        return {
            "preview": (prefix + clean_body)[:160],
            "last_ts": str(last_r["timestamp"] or ""),
            "last_seq": int(last_r["seq"]),
            "last_sender_type": str(last_r["sender_type"] or ""),
            "last_sender_id": str(last_r["sender_id"] or ""),
            "last_sender_name": str(last_r["sender_name"] or ""),
            "last_done_agent_seq": last_done_seq,
            "last_done_agent_id": last_done_id,
            "done_agent_seqs": done_seqs,
        }

    def get_last_message_preview(self, conv_id: str) -> tuple[str, str]:
        """Fast lookup of (preview_text, timestamp) for sidebar list without loading all messages."""
        if conv_id in self._messages_cache:
            msgs = self._messages_cache[conv_id]
            if not msgs:
                return "", ""
            last = msgs[-1]
            prefix = "" if last.sender_type == "system" else f"{last.sender_name}: "
            return prefix + (last.content.replace("\n", " ").strip() or "…"), last.timestamp
        r = self.conn.execute(
            "SELECT sender_type, sender_name, content, timestamp FROM messages "
            "WHERE conversation_id=? ORDER BY seq DESC LIMIT 1",
            (conv_id,),
        ).fetchone()
        if not r:
            return "", ""
        prefix = "" if r["sender_type"] == "system" else f"{r['sender_name']}: "
        return prefix + (str(r["content"]).replace("\n", " ").strip() or "…"), r["timestamp"]

    def append_message(self, msg: ChatMessage) -> None:
        self._insert_message_row(msg)
        conv = self.get_conversation(msg.conversation_id)
        if conv is not None:
            conv.updated_at = msg.timestamp
            self.conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (msg.timestamp, conv.id))
            proj = self.get_project(conv.project_id)
            if proj is not None:
                proj.updated_at = msg.timestamp
                self.conn.execute("UPDATE projects SET updated_at=? WHERE id=?", (msg.timestamp, proj.id))
        self.conn.commit()
        self.get_messages(msg.conversation_id).append(msg)

    def update_message_row(self, msg: ChatMessage) -> None:
        self.conn.execute(
            """
            UPDATE messages SET content=?, status=?, tool_events=?, timeline=?, meta=?, simulated=?
            WHERE id=?
            """,
            (
                msg.content, msg.status,
                json.dumps(msg.tool_events, ensure_ascii=False),
                json.dumps(msg.timeline, ensure_ascii=False),
                msg.meta, int(msg.simulated), msg.id,
            ),
        )
        self.conn.commit()


def _clean_preview_text(raw: str) -> str:
    """Turn raw Markdown / dual-track voice text into a crisp single-line notification/list preview."""
    s = (raw or "").strip()
    if not s:
        return ""
    m_full = re.search(r"(?m)^\s*(?:\*\*)?[\[【]\s*完整回复\s*[\]】](?:\*\*)?\s*[:：]?\s*", s)
    if m_full:
        after = s[m_full.end():].strip()
        if after:
            s = after
    else:
        s = re.sub(r"^\s*(?:\*\*)?[\[【]\s*语音播报\s*[\]】](?:\*\*)?\s*[:：]?\s*", "", s)
    s = re.sub(r"```[\s\S]*?```", " [代码] ", s)
    s = re.sub(r"!?\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[#*_~>`]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _invert_ts(ts: str) -> str:
    if not ts:
        return "9999"
    return "".join(chr(122 - ord(ch)) if ch.isdigit() else ch for ch in ts)
