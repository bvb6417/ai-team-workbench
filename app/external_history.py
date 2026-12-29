"""Read-only discovery & transcript loader for local Codex, Antigravity, and Claude App/CLI sessions."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from .models import short_time


_CACHE_LOCK = threading.Lock()
_CACHE_TTL_SECONDS = 12.0
_CACHE_TS = 0.0
_CACHE_ITEMS: list["ExternalConversation"] = []


def _norm_win_path(raw: str) -> str:
    """Normalize local folder path (strip \\\\?\\ prefix, file:// URI, trailing slashes)."""
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    if s.startswith("\\\\?\\UNC\\"):
        s = "\\\\" + s[8:]
    elif s.startswith("\\\\?\\"):
        s = s[4:]
    if s.lower().startswith("file://"):
        parsed = urlsplit(s)
        p = unquote(parsed.path or "")
        if len(p) >= 3 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        s = p
    else:
        s = unquote(s) if ("%3A" in s or "%E" in s or "%20" in s) else s
    s = s.replace("/", "\\")
    while len(s) > 3 and s.endswith("\\"):
        s = s[:-1]
    if len(s) >= 2 and s[1] == ":":
        s = s[0].upper() + s[1:]
    return s


def _path_key(path_str: str) -> str:
    norm = _norm_win_path(path_str)
    return os.path.normcase(norm) if norm else ""


def _fmt_ts(ts_sec: float | int | None) -> tuple[str, float]:
    if not ts_sec:
        return "", 0.0
    val = float(ts_sec)
    if val > 1e15:  # nanoseconds
        val /= 1e9
    elif val > 1e12:  # milliseconds
        val /= 1e3
    if val <= 0:
        return "", 0.0
    try:
        dt = datetime.fromtimestamp(val)
        return dt.strftime("%Y-%m-%d %H:%M:%S"), val
    except (OSError, OverflowError, ValueError):
        return "", 0.0


def _parse_iso_ts(raw: str) -> tuple[str, float]:
    s = (raw or "").strip()
    if not s or s.startswith("0001-01-01"):
        return "", 0.0
    try:
        clean = s.replace("Z", "+00:00")
        # Truncate >6 fractional digits (Go/RFC3339 nanoseconds) for Python fromisoformat
        clean = re.sub(r"(\.\d{6})\d+", r"\1", clean)
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M:%S"), dt.timestamp()
    except Exception:
        return "", 0.0


def _clean_prompt_title(raw: str, fallback: str = "未命名对话") -> str:
    """Extract a clean short display title, stripping AI员工群/system prompt wrappers if present."""
    text = (raw or "").strip()
    if not text:
        return fallback
    text = re.sub(r"^<USER_REQUEST>\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*</USER_REQUEST>\s*$", "", text, flags=re.IGNORECASE)
    # If this session originated from AI员工群 prompt template, extract the actual user message
    if "【近期对话】" in text:
        tail = text.split("【近期对话】", 1)[1]
        picked = ""
        for ln in tail.splitlines():
            s = ln.strip()
            if not s or s.startswith("（更早的") or s.startswith("请结合以上") or s.startswith("请针对"):
                continue
            m = re.match(r"^\[[^\]]+\]\s*([^:：]+)[:：]\s*(.+)$", s)
            if m:
                body = m.group(2).strip()
                if body in ("（已停止生成）", "（无回复内容）") or body.startswith("⚠"):
                    continue
                if m.group(1).strip() in ("我", "User", "用户"):
                    picked = body
                    break
                if not picked:
                    picked = body
        if picked:
            text = picked
    elif text.startswith("【项目主目录】") or text.startswith("【项目名称】"):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("【")]
        text = lines[0] if lines else fallback
    text = " ".join(text.splitlines()).strip()
    if not text or text in ("（已停止生成）", "（无回复内容）"):
        return fallback
    return text[:60] + ("…" if len(text) > 60 else "")


def _clean_user_message_body(raw: str) -> str:
    """Clean wrapper tags from stored user input without losing real content."""
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("<USER_REQUEST>"):
        s = re.sub(r"^<USER_REQUEST>\s*", "", s)
        s = re.sub(r"\s*</USER_REQUEST>\s*$", "", s)
    return s.strip()


def _is_codex_system_injection(text: str) -> bool:
    """Skip Codex developer/system boilerplate wrapped as user input_text in rollout files."""
    t = (text or "").lstrip()
    prefixes = (
        "# AGENTS.md",
        "<INSTRUCTIONS>",
        "<environment_context>",
        "<skills_instructions>",
        "<permissions instructions>",
        "<multi_agent_role>",
        "<collaboration_mode>",
        "<turn_aborted>",
    )
    return any(t.startswith(p) for p in prefixes)


def _open_ro_sqlite(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


@dataclass
class ExternalConversation:
    source: str  # codex_app | codex_cli | antigravity_app | antigravity_cli | claude_app | claude_cli
    engine: str  # codex | antigravity | claude
    source_label: str
    external_id: str
    title: str
    preview: str = ""
    project_id: str = ""
    project_name: str = ""
    workdir: str = ""
    extra_workdirs: list[str] = field(default_factory=list)
    updated_at: str = ""
    updated_ts: float = 0.0
    message_count: int = 0
    native_resumable: bool = True
    model: str = ""
    rollout_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["time_short"] = short_time(self.updated_at)
        d.pop("rollout_path", None)
        return d


# ------------------------------------------------------------------
# 1. Codex App / CLI Scanner (~/.codex)
# ------------------------------------------------------------------
def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))


def _load_codex_project_maps() -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
    """Return (proj_by_id, proj_id_by_root_key, thread_to_proj_id) from state_5.sqlite & global state."""
    ch = _codex_home()
    proj_by_id: dict[str, dict[str, Any]] = {}
    proj_by_root: dict[str, str] = {}
    thread_to_proj: dict[str, str] = {}
    thread_titles: dict[str, str] = {}

    conn = _open_ro_sqlite(ch / "state_5.sqlite")
    if conn is not None:
        try:
            for r in conn.execute("SELECT id, name FROM projects"):
                pid = str(r["id"] or "")
                if pid:
                    proj_by_id[pid] = {"id": pid, "name": str(r["name"] or ""), "roots": []}
            for r in conn.execute("SELECT project_id, path FROM project_roots ORDER BY position ASC"):
                pid = str(r["project_id"] or "")
                p = _norm_win_path(str(r["path"] or ""))
                if pid in proj_by_id and p:
                    if p not in proj_by_id[pid]["roots"]:
                        proj_by_id[pid]["roots"].append(p)
                    rk = _path_key(p)
                    if rk and rk not in proj_by_root:
                        proj_by_root[rk] = pid
        except Exception:
            pass
        finally:
            conn.close()

    gstate = ch / ".codex-global-state.json"
    if gstate.is_file():
        try:
            data = json.loads(gstate.read_text(encoding="utf-8", errors="replace"))
            local_projs = data.get("local-projects") or {}
            if isinstance(local_projs, dict):
                for pid, info in local_projs.items():
                    if not isinstance(info, dict):
                        continue
                    roots = [_norm_win_path(str(x)) for x in (info.get("rootPaths") or []) if x]
                    name = str(info.get("name") or (Path(roots[0]).name if roots else "")).strip()
                    if pid not in proj_by_id:
                        proj_by_id[pid] = {"id": pid, "name": name, "roots": roots}
                    else:
                        if not proj_by_id[pid]["name"]:
                            proj_by_id[pid]["name"] = name
                        for rt in roots:
                            if rt not in proj_by_id[pid]["roots"]:
                                proj_by_id[pid]["roots"].append(rt)
                    for rt in roots:
                        rk = _path_key(rt)
                        if rk and rk not in proj_by_root:
                            proj_by_root[rk] = pid
            tpa = data.get("thread-project-assignments") or {}
            if isinstance(tpa, dict):
                for tid, info in tpa.items():
                    if isinstance(info, dict) and info.get("projectId"):
                        thread_to_proj[str(tid)] = str(info["projectId"])
            tt = data.get("thread-titles") or {}
            if isinstance(tt, dict):
                titles_map = tt.get("titles") if isinstance(tt.get("titles"), dict) else tt
                for tid, tval in titles_map.items():
                    if isinstance(tval, str) and tval.strip():
                        thread_titles[str(tid)] = tval.strip()
        except Exception:
            pass

    return proj_by_id, proj_by_root, thread_to_proj, thread_titles  # type: ignore[return-value]


def _scan_codex(limit: int = 120) -> list[ExternalConversation]:
    ch = _codex_home()
    if not ch.is_dir():
        return []
    proj_by_id, proj_by_root, thread_to_proj, thread_titles = _load_codex_project_maps()  # type: ignore[misc]
    items: list[ExternalConversation] = []
    conn = _open_ro_sqlite(ch / "state_5.sqlite")
    if conn is not None:
        try:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
            sel_cols = ["id", "rollout_path", "updated_at", "source", "cwd", "title", "archived"]
            for opt in ("first_user_message", "preview", "name", "project_id", "model"):
                if opt in cols:
                    sel_cols.append(opt)
            sql = (
                f"SELECT {', '.join(sel_cols)} FROM threads "
                "WHERE archived = 0 AND source NOT LIKE '%subagent%' "
                "ORDER BY updated_at DESC LIMIT ?"
            )
            for r in conn.execute(sql, (limit,)):
                tid = str(r["id"] or "").strip()
                if not tid:
                    continue
                raw_src = str(r["source"] or "").lower()
                is_cli = raw_src in ("exec", "cli", "tui")
                source = "codex_cli" if is_cli else "codex_app"
                source_label = "Codex CLI" if is_cli else "Codex App"
                cwd = _norm_win_path(str(r["cwd"] or ""))
                pid = str(r["project_id"] or "") if "project_id" in cols else ""
                if not pid:
                    pid = thread_to_proj.get(tid, "")
                if not pid and cwd:
                    pid = proj_by_root.get(_path_key(cwd), "")
                pinfo = proj_by_id.get(pid) if pid else None
                pname = (pinfo.get("name") if pinfo else "") or (Path(cwd).name if cwd else "Codex 默认")
                extra_dirs: list[str] = []
                if pinfo:
                    for rt in pinfo.get("roots") or []:
                        if rt and _path_key(rt) != _path_key(cwd):
                            extra_dirs.append(rt)

                raw_name = str(r["name"] or "").strip() if "name" in cols else ""
                raw_title = thread_titles.get(tid) or raw_name or str(r["title"] or "").strip()
                raw_first = str(r["first_user_message"] or "").strip() if "first_user_message" in cols else ""
                raw_prev = str(r["preview"] or "").strip() if "preview" in cols else ""
                title = _clean_prompt_title(raw_title or raw_first or raw_prev, fallback=f"Codex {tid[:8]}")
                preview = _clean_prompt_title(raw_prev or raw_first or raw_title, fallback="")
                ts_str, ts_val = _fmt_ts(r["updated_at"])
                items.append(
                    ExternalConversation(
                        source=source,
                        engine="codex",
                        source_label=source_label,
                        external_id=tid,
                        title=title,
                        preview=preview,
                        project_id=pid,
                        project_name=pname,
                        workdir=cwd,
                        extra_workdirs=extra_dirs,
                        updated_at=ts_str,
                        updated_ts=ts_val,
                        native_resumable=True,
                        model=str(r["model"] or "") if "model" in cols else "",
                        rollout_path=str(r["rollout_path"] or ""),
                    )
                )
        except Exception:
            pass
        finally:
            conn.close()
    return items


# ------------------------------------------------------------------
# 2. Claude App (Claude Code) & Claude CLI Scanner (~/.claude)
# ------------------------------------------------------------------
def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def _scan_claude(limit: int = 120) -> list[ExternalConversation]:
    ch = _claude_home()
    if not ch.is_dir():
        return []

    # 1. Load Claude Desktop local claude-code-sessions metadata
    desktop_meta: dict[str, dict[str, Any]] = {}
    app_sessions = Path(os.environ.get("APPDATA", "")) / "Claude" / "claude-code-sessions"
    if app_sessions.is_dir():
        try:
            for jf in app_sessions.rglob("*.json"):
                if not jf.name.startswith("local_"):
                    continue
                try:
                    obj = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
                    cli_sid = str(obj.get("cliSessionId") or "").strip()
                    if not cli_sid:
                        continue
                    cwd = _norm_win_path(str(obj.get("cwd") or obj.get("originCwd") or ""))
                    title = str(obj.get("title") or obj.get("name") or "").strip()
                    act = obj.get("lastActivityAt") or obj.get("lastFocusedAt") or obj.get("createdAt") or 0
                    desktop_meta[cli_sid] = {"cwd": cwd, "title": title, "ts": act}
                except Exception:
                    continue
        except OSError:
            pass

    # 2. Load ~/.claude/history.jsonl for quick titles & project paths
    hist_meta: dict[str, dict[str, Any]] = {}
    hist_file = ch / "history.jsonl"
    if hist_file.is_file():
        try:
            for line in hist_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                sid = str(obj.get("sessionId") or "").strip()
                if not sid:
                    continue
                disp = str(obj.get("display") or "").strip()
                proj = _norm_win_path(str(obj.get("project") or ""))
                ts = obj.get("timestamp") or 0
                cur = hist_meta.get(sid)
                if cur is None:
                    hist_meta[sid] = {
                        "title": "" if disp.startswith("/") else disp,
                        "preview": "" if disp.startswith("/") else disp,
                        "cwd": proj,
                        "ts": ts,
                    }
                else:
                    if not cur["title"] and disp and not disp.startswith("/"):
                        cur["title"] = disp
                    if disp and not disp.startswith("/"):
                        cur["preview"] = disp
                    if proj and not cur["cwd"]:
                        cur["cwd"] = proj
                    if ts and ts > (cur["ts"] or 0):
                        cur["ts"] = ts
        except OSError:
            pass

    # 3. Scan ~/.claude/projects/*/*.jsonl ordered by mtime
    pdir = ch / "projects"
    if not pdir.is_dir():
        return []

    candidates: list[tuple[float, Path]] = []
    try:
        for proj_folder in pdir.iterdir():
            if not proj_folder.is_dir():
                continue
            for jf in proj_folder.glob("*.jsonl"):
                try:
                    st = jf.stat()
                    if st.st_size < 120:
                        continue
                    candidates.append((st.st_mtime, jf))
                except OSError:
                    continue
    except OSError:
        return []

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    items: list[ExternalConversation] = []
    seen: set[str] = set()

    for mtime, jf in candidates[: limit * 2]:
        sid = jf.stem
        if not sid or sid in seen:
            continue
        seen.add(sid)

        dm = desktop_meta.get(sid)
        hm = hist_meta.get(sid)
        cwd = (dm["cwd"] if dm and dm.get("cwd") else "") or (hm["cwd"] if hm and hm.get("cwd") else "")
        title = (dm["title"] if dm and dm.get("title") else "") or (hm["title"] if hm and hm.get("title") else "")
        preview = hm["preview"] if hm and hm.get("preview") else ""
        model = ""

        # Peek head of JSONL to fill missing cwd / title / model fast
        if not cwd or not title:
            try:
                with jf.open("r", encoding="utf-8", errors="replace") as fh:
                    for _ in range(32):
                        ln = fh.readline()
                        if not ln:
                            break
                        if not ln.strip():
                            continue
                        try:
                            obj = json.loads(ln)
                        except Exception:
                            continue
                        if not cwd:
                            att = obj.get("attachment")
                            if isinstance(att, dict) and isinstance(att.get("snapshot"), dict):
                                wd = att["snapshot"].get("workingDirectory")
                                if wd:
                                    cwd = _norm_win_path(str(wd))
                            elif obj.get("cwd"):
                                cwd = _norm_win_path(str(obj["cwd"]))
                        if not model:
                            att = obj.get("attachment")
                            if isinstance(att, dict) and att.get("type") == "model":
                                ident = att.get("identity") or {}
                                model = str(ident.get("modelId") or "")
                        if not title and obj.get("type") == "user" and not obj.get("isMeta"):
                            msg = obj.get("message") or {}
                            txt = _extract_claude_content_text(msg.get("content"))
                            if txt and not txt.startswith("<command-"):
                                title = txt
                        if cwd and title:
                            break
            except OSError:
                pass

        if not title and not preview:
            continue

        # Skip pure scratch/empty temp dirs with no real work
        if "\\scratch-workspaces\\" in cwd.lower() and not dm:
            continue

        is_desktop = dm is not None
        ts_str, ts_val = _fmt_ts(max(mtime, (dm["ts"] / 1000.0 if dm and dm.get("ts") and dm["ts"] > 1e12 else 0)))
        pname = Path(cwd).name if cwd else jf.parent.name
        items.append(
            ExternalConversation(
                source="claude_app" if is_desktop else "claude_cli",
                engine="claude",
                source_label="Claude App" if is_desktop else "Claude CLI",
                external_id=sid,
                title=_clean_prompt_title(title or preview, fallback=f"Claude {sid[:8]}"),
                preview=_clean_prompt_title(preview or title, fallback=""),
                project_id=jf.parent.name,
                project_name=pname,
                workdir=cwd,
                updated_at=ts_str,
                updated_ts=ts_val,
                native_resumable=True,
                model=model,
                rollout_path=str(jf),
            )
        )
        if len(items) >= limit:
            break

    return items


def _extract_claude_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str) and blk.strip():
                parts.append(blk.strip())
            elif isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                parts.append(str(blk["text"]).strip())
        return "\n".join(p for p in parts if p).strip()
    return ""


# ------------------------------------------------------------------
# 3. Antigravity App & CLI Scanner (~/.gemini/antigravity & antigravity-cli)
# ------------------------------------------------------------------
def _decode_workspace_uris(raw_uris: str) -> list[str]:
    s = (raw_uris or "").strip()
    if not s:
        return []
    out: list[str] = []
    try:
        arr = json.loads(s)
        if isinstance(arr, list):
            for u in arr:
                p = _norm_win_path(str(u or ""))
                if p and p not in out:
                    out.append(p)
            return out
    except Exception:
        pass
    p = _norm_win_path(s)
    return [p] if p else []


def _scan_one_agy_db(
    db_path: Path,
    source: str,
    source_label: str,
    native_resumable: bool,
    limit: int,
) -> list[ExternalConversation]:
    conn = _open_ro_sqlite(db_path)
    if conn is None:
        return []
    items: list[ExternalConversation] = []
    try:
        # Build project_name, archived & first user_body map from conversations_fts_content
        fts_meta: dict[str, tuple[str, str, int]] = {}
        fts_first_user: dict[str, str] = {}
        try:
            for r in conn.execute(
                "SELECT c0, c7, c10, c12 FROM conversations_fts_content WHERE c1 = -1"
            ):
                cid = str(r["c0"] or "")
                if cid:
                    fts_meta[cid] = (
                        str(r["c10"] or ""),
                        str(r["c12"] or ""),
                        int(r["c7"] or 0),
                    )
            for r in conn.execute(
                "SELECT c0, c13 FROM conversations_fts_content WHERE c1 = 0"
            ):
                cid = str(r["c0"] or "")
                if cid and r["c13"]:
                    fts_first_user[cid] = str(r["c13"])[:1200]
        except Exception:
            pass

        sql = (
            "SELECT conversation_id, title, preview, step_count, last_modified_time, "
            "workspace_uris, project_id, parent_conversation_id, app_data_dir "
            "FROM conversation_summaries "
            "WHERE (parent_conversation_id = '' OR parent_conversation_id IS NULL) "
            "AND step_count > 0 "
            "ORDER BY last_modified_time DESC LIMIT ?"
        )
        for r in conn.execute(sql, (limit * 2,)):
            cid = str(r["conversation_id"] or "").strip()
            if not cid:
                continue
            ftitle, fproj, archived = fts_meta.get(cid, ("", "", 0))
            if archived:
                continue
            uris = _decode_workspace_uris(str(r["workspace_uris"] or ""))
            workdir = uris[0] if uris else ""
            extra_dirs = uris[1:] if len(uris) > 1 else []
            pid = str(r["project_id"] or "").strip()
            pname = fproj.strip() if fproj and fproj != "CLI Project" else ""
            if not pname:
                if workdir:
                    pname = Path(workdir).name or workdir
                elif pid in ("", "outside-of-project", "default-cli-project"):
                    pname = "Antigravity 独立对话"
                else:
                    pname = pid[:12]

            raw_title = str(r["title"] or "").strip() or ftitle.strip()
            raw_prev = str(r["preview"] or "").strip()
            raw_u0 = fts_first_user.get(cid, "")
            if (not raw_title or raw_title.startswith("【项目主目录】")) and raw_u0:
                title = _clean_prompt_title(raw_u0, fallback=_clean_prompt_title(raw_title or raw_prev, fallback=f"Antigravity {cid[:8]}"))
            else:
                title = _clean_prompt_title(raw_title or raw_prev or raw_u0, fallback=f"Antigravity {cid[:8]}")
            preview = _clean_prompt_title(raw_prev or raw_u0 or raw_title, fallback="")
            ts_str, ts_val = _parse_iso_ts(str(r["last_modified_time"] or ""))
            if not ts_str:
                # Fallback to conversation db mtime
                cdb = db_path.parent / "conversations" / f"{cid}.db"
                if cdb.is_file():
                    try:
                        ts_str, ts_val = _fmt_ts(cdb.stat().st_mtime)
                    except OSError:
                        pass

            items.append(
                ExternalConversation(
                    source=source,
                    engine="antigravity",
                    source_label=source_label,
                    external_id=cid,
                    title=title,
                    preview=preview,
                    project_id="" if pid in ("default-cli-project", "outside-of-project") else pid,
                    project_name=pname,
                    workdir=workdir,
                    extra_workdirs=extra_dirs,
                    updated_at=ts_str,
                    updated_ts=ts_val,
                    message_count=int(r["step_count"] or 0),
                    native_resumable=native_resumable,
                )
            )
            if len(items) >= limit:
                break
    except Exception:
        pass
    finally:
        conn.close()
    return items


def _scan_antigravity(limit: int = 120) -> list[ExternalConversation]:
    home = Path.home()
    cli_root = home / ".gemini" / "antigravity-cli"
    app_root = home / ".gemini" / "antigravity"

    cli_conv_ids = {p.stem for p in (cli_root / "conversations").glob("*.db")} if (cli_root / "conversations").is_dir() else set()
    cli_items = _scan_one_agy_db(
        cli_root / "conversation_summaries.db",
        source="antigravity_cli",
        source_label="Antigravity CLI",
        native_resumable=True,
        limit=limit,
    )
    seen = {it.external_id for it in cli_items}

    app_items = _scan_one_agy_db(
        app_root / "conversation_summaries.db",
        source="antigravity_app",
        source_label="Antigravity App",
        native_resumable=False,
        limit=limit,
    )

    merged = list(cli_items)
    for it in app_items:
        if it.external_id in seen:
            continue
        if it.external_id in cli_conv_ids:
            it.source = "antigravity_cli"
            it.source_label = "Antigravity CLI"
            it.native_resumable = True
        merged.append(it)
    merged.sort(key=lambda x: x.updated_ts, reverse=True)
    return merged[:limit]


# ------------------------------------------------------------------
# Unified Discovery & Project Binding Helpers
# ------------------------------------------------------------------
def list_external_conversations(
    *,
    engine: str = "all",
    query: str = "",
    limit: int = 100,
    force_refresh: bool = False,
) -> list[ExternalConversation]:
    """Return recent local conversations across Codex, Antigravity, and Claude (cached)."""
    global _CACHE_TS, _CACHE_ITEMS
    now = time.monotonic()
    with _CACHE_LOCK:
        stale = force_refresh or not _CACHE_ITEMS or (now - _CACHE_TS) > _CACHE_TTL_SECONDS
        cached = list(_CACHE_ITEMS)

    if stale:
        combined: list[ExternalConversation] = []
        for fn in (_scan_codex, _scan_antigravity, _scan_claude):
            try:
                combined.extend(fn(limit=90))
            except Exception:
                pass
        combined.sort(key=lambda x: x.updated_ts, reverse=True)
        with _CACHE_LOCK:
            _CACHE_ITEMS = combined
            _CACHE_TS = time.monotonic()
        cached = combined

    eng = (engine or "all").strip().lower()
    q = (query or "").strip().lower()
    out: list[ExternalConversation] = []
    for it in cached:
        if eng and eng != "all" and it.engine != eng and it.source != eng:
            continue
        if q:
            hay = f"{it.title} {it.project_name} {it.workdir} {it.preview} {it.source_label}".lower()
            if q not in hay:
                continue
        out.append(it)
        if len(out) >= limit:
            break
    return out


def group_external_by_project(items: list[ExternalConversation]) -> list[dict[str, Any]]:
    """Group external conversations into project buckets sorted by newest activity."""
    groups: dict[str, dict[str, Any]] = {}
    for it in items:
        wk = _path_key(it.workdir)
        gkey = f"{it.engine}|{wk or it.project_id or it.project_name}"
        grp = groups.get(gkey)
        if grp is None:
            grp = {
                "key": gkey,
                "engine": it.engine,
                "project_id": it.project_id,
                "name": it.project_name or (Path(it.workdir).name if it.workdir else "未分组项目"),
                "workdir": it.workdir,
                "extra_workdirs": list(it.extra_workdirs),
                "latest_ts": it.updated_ts,
                "conversations": [],
            }
            groups[gkey] = grp
        else:
            if it.updated_ts > grp["latest_ts"]:
                grp["latest_ts"] = it.updated_ts
            if not grp["project_id"] and it.project_id:
                grp["project_id"] = it.project_id
        grp["conversations"].append(it.to_dict())

    ordered = sorted(groups.values(), key=lambda g: g["latest_ts"], reverse=True)
    for g in ordered:
        g.pop("latest_ts", None)
    return ordered


def detect_project_bindings(workdir: str) -> dict[str, str]:
    """Auto-detect matching native Codex / Antigravity / Claude project identifiers for a folder."""
    target_key = _path_key(workdir)
    if not target_key:
        return {}
    bindings: dict[str, str] = {}

    # 1. Codex project binding by normalized project_roots path
    try:
        proj_by_id, proj_by_root, _, _ = _load_codex_project_maps()  # type: ignore[misc]
        pid = proj_by_root.get(target_key)
        if pid:
            bindings["codex"] = pid
    except Exception:
        pass

    # 2. Antigravity project binding by workspace_uris in App summaries DB
    try:
        app_db = Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"
        conn = _open_ro_sqlite(app_db)
        if conn is not None:
            try:
                rows = conn.execute(
                    "SELECT project_id, workspace_uris FROM conversation_summaries "
                    "WHERE project_id <> '' AND project_id NOT IN ('default-cli-project', 'outside-of-project') "
                    "AND workspace_uris <> '' ORDER BY last_modified_time DESC LIMIT 300"
                ).fetchall()
                for r in rows:
                    uris = _decode_workspace_uris(str(r["workspace_uris"] or ""))
                    if any(_path_key(u) == target_key for u in uris):
                        bindings["antigravity"] = str(r["project_id"])
                        break
            finally:
                conn.close()
    except Exception:
        pass

    # 3. Claude Code project folder binding
    try:
        for it in list_external_conversations(engine="claude", limit=120):
            if _path_key(it.workdir) == target_key and it.project_id:
                bindings["claude"] = it.project_id
                break
    except Exception:
        pass

    return bindings


def find_agy_brain_dir(session_id: str) -> str:
    """Return existing Antigravity CLI/App brain directory for a conversation ID, or empty string."""
    sid = (session_id or "").strip()
    if not sid:
        return ""
    home = Path.home()
    for root in (home / ".gemini" / "antigravity-cli" / "brain", home / ".gemini" / "antigravity" / "brain"):
        cand = root / sid
        if cand.is_dir():
            return str(cand)
    return ""


# ------------------------------------------------------------------
# Native Transcript Loaders (for importing history when resuming)
# ------------------------------------------------------------------
def load_external_messages(
    source: str,
    external_id: str,
    *,
    workdir: str = "",
    limit: int = 80,
) -> list[dict[str, str]]:
    """Load chronological [{sender_type, content, timestamp}] from a native CLI/App session."""
    src = (source or "").lower()
    if src.startswith("codex"):
        return _load_codex_messages(external_id, limit=limit)
    if src.startswith("claude"):
        return _load_claude_messages(external_id, limit=limit)
    if src.startswith("antigravity"):
        return _load_antigravity_messages(external_id, prefer_cli=(src == "antigravity_cli"), limit=limit)
    return []


def _load_codex_messages(thread_id: str, limit: int = 80) -> list[dict[str, str]]:
    ch = _codex_home()
    rollout: Path | None = None
    conn = _open_ro_sqlite(ch / "state_5.sqlite")
    if conn is not None:
        try:
            row = conn.execute("SELECT rollout_path FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row and row["rollout_path"]:
                cand = Path(_norm_win_path(str(row["rollout_path"])))
                if cand.is_file():
                    rollout = cand
        except Exception:
            pass
        finally:
            conn.close()

    if rollout is None:
        sd = ch / "sessions"
        if sd.is_dir():
            for cand in sd.rglob(f"*{thread_id}*.jsonl"):
                if cand.is_file():
                    rollout = cand
                    break
    if rollout is None:
        return []

    msgs: list[dict[str, str]] = []
    try:
        with rollout.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                otype = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                ts_str, _ = _parse_iso_ts(str(obj.get("timestamp") or ""))
                if otype == "response_item" and payload.get("type") == "message":
                    role = str(payload.get("role") or "")
                    if role not in ("user", "assistant"):
                        continue
                    parts: list[str] = []
                    for blk in (payload.get("content") or []):
                        if isinstance(blk, dict) and blk.get("type") in ("input_text", "output_text", "text"):
                            t = str(blk.get("text") or "").strip()
                            if t:
                                parts.append(t)
                    text = "\n".join(parts).strip()
                    if not text:
                        continue
                    if role == "user" and _is_codex_system_injection(text):
                        continue
                    msgs.append({
                        "sender_type": "user" if role == "user" else "agent",
                        "content": _clean_user_message_body(text) if role == "user" else text,
                        "timestamp": ts_str,
                    })
    except OSError:
        return []

    # Collapse consecutive assistant fragments from the same turn if needed & trim to limit
    return msgs[-limit:] if len(msgs) > limit else msgs


def _load_claude_messages(session_id: str, limit: int = 80) -> list[dict[str, str]]:
    pdir = _claude_home() / "projects"
    target: Path | None = None
    if pdir.is_dir():
        for cand in pdir.rglob(f"{session_id}.jsonl"):
            if cand.is_file():
                target = cand
                break
    if target is None:
        return []

    msgs: list[dict[str, str]] = []
    try:
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                otype = obj.get("type")
                if otype not in ("user", "assistant") or obj.get("isMeta") or obj.get("isSidechain"):
                    continue
                msg = obj.get("message") or {}
                if not isinstance(msg, dict):
                    continue
                if otype == "assistant" and msg.get("model") == "<synthetic>" and not obj.get("isApiErrorMessage"):
                    continue
                text = _extract_claude_content_text(msg.get("content"))
                if not text:
                    continue
                if otype == "assistant" and text.strip() == "No response requested.":
                    continue
                if otype == "user" and (text.startswith("<command-") or text.startswith("<local-command-")):
                    continue
                ts_str, _ = _parse_iso_ts(str(obj.get("timestamp") or ""))
                sender = "user" if otype == "user" else "agent"
                # Merge consecutive assistant text blocks from multi-step tool turns
                if sender == "agent" and msgs and msgs[-1]["sender_type"] == "agent":
                    if text != msgs[-1]["content"]:
                        msgs[-1]["content"] = (msgs[-1]["content"] + "\n\n" + text).strip()
                        if ts_str:
                            msgs[-1]["timestamp"] = ts_str
                else:
                    msgs.append({"sender_type": sender, "content": text, "timestamp": ts_str})
    except OSError:
        return []

    return msgs[-limit:] if len(msgs) > limit else msgs


def _load_antigravity_messages(
    conv_id: str,
    *,
    prefer_cli: bool = False,
    limit: int = 80,
) -> list[dict[str, str]]:
    home = Path.home()
    roots = (
        [home / ".gemini" / "antigravity-cli", home / ".gemini" / "antigravity"]
        if prefer_cli
        else [home / ".gemini" / "antigravity", home / ".gemini" / "antigravity-cli"]
    )
    transcript: Path | None = None
    for root in roots:
        for fname in ("transcript_full.jsonl", "transcript.jsonl"):
            cand = root / "brain" / conv_id / ".system_generated" / "logs" / fname
            if cand.is_file() and cand.stat().st_size > 0:
                transcript = cand
                break
        if transcript is not None:
            break

    msgs: list[dict[str, str]] = []
    if transcript is not None:
        try:
            with transcript.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    otype = obj.get("type")
                    ts_str, _ = _parse_iso_ts(str(obj.get("created_at") or ""))
                    if otype == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                        txt = _clean_user_message_body(str(obj.get("content") or ""))
                        if txt:
                            msgs.append({"sender_type": "user", "content": txt, "timestamp": ts_str})
                    elif otype == "PLANNER_RESPONSE":
                        txt = str(obj.get("content") or "").strip()
                        if txt:
                            if msgs and msgs[-1]["sender_type"] == "agent":
                                msgs[-1]["content"] = (msgs[-1]["content"] + "\n\n" + txt).strip()
                                if ts_str:
                                    msgs[-1]["timestamp"] = ts_str
                            else:
                                msgs.append({"sender_type": "agent", "content": txt, "timestamp": ts_str})
        except OSError:
            pass

    if msgs:
        return msgs[-limit:] if len(msgs) > limit else msgs

    # Fallback: read FTS chunks from conversation_summaries.db when transcript jsonl is absent
    for root in roots:
        conn = _open_ro_sqlite(root / "conversation_summaries.db")
        if conn is None:
            continue
        try:
            rows = conn.execute(
                "SELECT c13, c14 FROM conversations_fts_content WHERE c0 = ? AND c1 >= 0 ORDER BY c1 ASC",
                (conv_id,),
            ).fetchall()
            for r in rows:
                u = _clean_user_message_body(str(r["c13"] or ""))
                a = str(r["c14"] or "").strip()
                if u:
                    msgs.append({"sender_type": "user", "content": u, "timestamp": ""})
                if a:
                    msgs.append({"sender_type": "agent", "content": a, "timestamp": ""})
            if msgs:
                break
        except Exception:
            pass
        finally:
            conn.close()

    return msgs[-limit:] if len(msgs) > limit else msgs
