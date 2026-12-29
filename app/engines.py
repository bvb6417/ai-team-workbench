"""CLI/App/config auto-detection and streaming execution adapters for Antigravity, Codex, Claude Code, and DeepSeek Harness CLI."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field, replace
import http.server
import importlib.util
import json
import mimetypes
import os
from pathlib import Path
import re
import shlex
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
import uuid

from .models import DEEPSEEK_MODELS, ENGINE_META, READ_TOOLS, AppSettings, Employee, EngineConfig


CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

DEFAULT_EFFORT_LEVELS = ["low", "medium", "high", "xhigh", "max"]
DEEPSEEK_EFFORT_LEVELS = ["off", "low", "high", "max"]

EFFORT_LABELS: dict[str, str] = {
    "off": "关闭 (off)",
    "low": "低 (low)",
    "medium": "中 (medium)",
    "high": "高 (high)",
    "xhigh": "超高 (xhigh)",
    "max": "极限 (max)",
    "ultra": "极致 (ultra)",
    "persistent": "持续 (persistent)",
    "standard": "标准对话",
    "reasoner": "深度思考",
}


def format_effort_label(level: str) -> str:
    lv = (level or "").strip().lower()
    return EFFORT_LABELS.get(lv, lv)


@dataclass
class LocalEngineProfile:
    """Auto-detected local CLI configuration: default model, effort level, and dropdown options."""

    engine: str
    default_model: str = ""
    default_effort: str = ""
    models: list[str] = field(default_factory=list)
    efforts: list[str] = field(default_factory=list)
    model_efforts: dict[str, list[str]] = field(default_factory=dict)
    config_source: str = ""
    default_service_tier: str = ""
    model_fast_support: dict[str, bool] = field(default_factory=dict)

    def efforts_for_model(self, model: str) -> list[str]:
        m = (model or "").strip() or self.default_model
        if m and m in self.model_efforts:
            return list(self.model_efforts[m])
        return list(self.efforts)

    def supports_fast(self, model: str) -> bool | None:
        """A missing catalog entry leaves support unknown, especially with a custom CLI."""
        return self.model_fast_support.get(model or self.default_model)


@dataclass
class DetectionResult:
    engine: str
    available: bool
    path: str = ""
    version: str = ""
    backend: str = "cli"
    note: str = ""
    app_detected: bool = False
    app_path: str = ""
    source_label: str = ""  # e.g. "Codex App" | "CLI" | "API" | "App GUI"
    profile: LocalEngineProfile | None = None


@dataclass
class ExecutionResult:
    text: str
    session_id: str = ""
    meta: str = ""
    error: str = ""
    stopped: bool = False
    simulated: bool = False


class WorkdirUnavailableError(RuntimeError):
    """Raised when the bound project working directory does not exist or is inaccessible."""


def _validate_workdir(cwd: str) -> str:
    """Validate that `cwd` is an existing directory; never silently fall back to `os.getcwd()`."""
    path = (cwd or "").strip()
    if not path or not os.path.isdir(path):
        shown = path or "（未设置）"
        raise WorkdirUnavailableError(f"当前项目工作目录不存在或暂不可访问：{shown}。请重新选择工作目录后再继续。")
    return path


def _has_winpty() -> bool:
    try:
        return importlib.util.find_spec("winpty") is not None
    except Exception:
        return False


@dataclass
class InteractionRequest:
    """Interactive mid-turn user approval or clarifying-question request emitted by an engine."""

    request_id: str
    kind: str  # "approval" | "question"
    employee_name: str
    engine: str
    title: str
    tool_name: str = ""
    summary: str = ""
    detail: str = ""
    options: list[dict[str, Any]] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class InteractionResponse:
    """User decision returned to a blocked engine handler."""

    cancelled: bool = False
    option_id: str = ""
    kind: str = ""  # "allow" | "allow_session" | "deny" | "cancel"
    label: str = ""
    answers: dict[str, list[str]] = field(default_factory=dict)
    by_question: dict[str, str] = field(default_factory=dict)


def _ask_interaction(
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None,
    req: InteractionRequest,
    waiting_counter: list[int],
    last_activity: list[float],
) -> InteractionResponse:
    if on_interaction is None:
        return InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="拒绝")
    waiting_counter[0] += 1
    last_activity[0] = time.monotonic()
    try:
        resp = on_interaction(req)
        return resp if isinstance(resp, InteractionResponse) else InteractionResponse(cancelled=True, option_id="deny", kind="deny")
    except Exception:
        return InteractionResponse(cancelled=True, option_id="deny", kind="deny", label="拒绝")
    finally:
        waiting_counter[0] = max(0, waiting_counter[0] - 1)
        last_activity[0] = time.monotonic()


def format_tool_step(tool_name: str, tool_input: object = None, fallback_title: str = "") -> tuple[str, str]:
    """Format an engine tool invocation into a clean `(compact_title, expandable_detail)` pair."""
    name = (tool_name or "tool").strip()
    low = name.lower()
    if low in READ_TOOLS and isinstance(tool_input, str) and tool_input.lstrip().startswith("{"):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            pass
    inp = tool_input if isinstance(tool_input, dict) else {}

    def _first_str(*keys: str) -> str:
        for k in keys:
            v = inp.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    cmd = _first_str("command", "CommandLine", "cmd", "script")
    fpath = _first_str(
        "file_path", "filePath", "Path", "TargetFile", "AbsolutePath",
        "path", "image_path", "imagePath", "DirectoryPath", "SearchPath", "notebook_path", "target_file",
    )
    pattern = _first_str("pattern", "Pattern", "glob", "regex")
    query = _first_str("query", "Query", "search_query", "q")
    url = _first_str("url", "Url", "uri")
    desc = _first_str("description", "toolSummary", "summary", "title")

    def _short_path(p: str) -> str:
        s = p.replace("\\", "/").rstrip("/")
        parts = [x for x in s.split("/") if x]
        if len(parts) >= 2:
            short = f"{parts[-2]}/{parts[-1]}"
        else:
            short = parts[-1] if parts else p
        return short[:64] + ("…" if len(short) > 64 else "")

    def _compact_detail(raw_obj: object) -> str:
        if isinstance(raw_obj, str):
            return raw_obj.strip()[:2000]
        if isinstance(raw_obj, dict) and raw_obj:
            try:
                return json.dumps(raw_obj, ensure_ascii=False, indent=2)[:2000]
            except Exception:
                return str(raw_obj)[:2000]
        return ""

    if low in READ_TOOLS or low in ("view_file_outline", "view_code_item", "notebookread"):
        target = _short_path(fpath) if fpath else (desc or name)
        detail_lines = [fpath] if fpath else []
        off = inp.get("offset") or inp.get("StartLine")
        lim = inp.get("limit") or inp.get("EndLine")
        if off is not None or lim is not None:
            detail_lines.append(f"行范围: {off or 1} ~ {lim or ''}".strip())
        return f"读取  {target}", "\n".join(detail_lines)

    if low in ("edit", "multiedit", "edit_file", "replace_file_content", "multi_replace_file_content", "notebookedit", "apply_patch"):
        target = _short_path(fpath) if fpath else (desc or name)
        return f"编辑  {target}", fpath or _compact_detail(tool_input)

    if low in ("write", "write_file", "write_to_file"):
        target = _short_path(fpath) if fpath else (desc or name)
        return f"写入  {target}", fpath or _compact_detail(tool_input)

    if low in ("bash", "run_command", "shell", "powershell", "commandexecution", "command_execution", "terminal"):
        one = (cmd.splitlines()[0] if cmd else (desc or name)).strip()
        if len(one) > 66:
            one = one[:65] + "…"
        return f"命令  {one}", cmd or _compact_detail(tool_input)

    if low in ("glob", "find_by_name", "list_dir", "ls"):
        tgt = pattern or (_short_path(fpath) if fpath else (desc or name))
        det = "\n".join(x for x in (fpath, pattern) if x)
        verb = "浏览" if low in ("list_dir", "ls") else "查找"
        return f"{verb}  {tgt[:64]}", det

    if low in ("grep", "grep_search", "ripgrep", "search"):
        tgt = pattern or query or (_short_path(fpath) if fpath else name)
        det = "\n".join(x for x in (f"模式: {pattern}" if pattern else "", f"路径: {fpath}" if fpath else "") if x)
        return f"检索  {tgt[:64]}", det or _compact_detail(tool_input)

    if low in ("websearch", "web_search", "search_web", "web_search_call"):
        tgt = query or desc or name
        return f"搜索  {tgt[:64]}", query or _compact_detail(tool_input)

    if low in ("webfetch", "read_url_content", "fetch"):
        tgt = url or desc or name
        return f"抓取  {tgt[:64]}", url or _compact_detail(tool_input)

    if low in ("agent", "task", "invoke_subagent"):
        tgt = desc or _first_str("prompt", "Role") or name
        if len(tgt) > 60:
            tgt = tgt[:59] + "…"
        return f"子代理  {tgt}", _first_str("prompt") or _compact_detail(tool_input)

    if low in ("askuserquestion", "ask_question", "ask_user_question", "request_user_input"):
        qs = inp.get("questions") if isinstance(inp.get("questions"), list) else []
        first_q = ""
        if qs and isinstance(qs[0], dict):
            first_q = str(qs[0].get("question") or qs[0].get("header") or "").strip()
        tgt = (first_q or desc or "等待用户确认")[:56]
        return f"询问用户  {tgt}", _compact_detail(tool_input)

    if cmd:
        one = cmd.splitlines()[0].strip()
        return f"命令  {one[:66]}", cmd
    if fpath:
        return f"{name}  {_short_path(fpath)}", fpath
    if query or pattern:
        val = query or pattern
        return f"{name}  {val[:60]}", val
    if url:
        return f"{name}  {url[:60]}", url
    if fallback_title and fallback_title.strip() and fallback_title.strip() != name:
        return f"{name}  {fallback_title.strip()[:60]}", _compact_detail(tool_input)
    if desc:
        return f"{name}  {desc[:60]}", _compact_detail(tool_input)
    if isinstance(tool_input, str) and tool_input.strip():
        one = tool_input.strip().splitlines()[0]
        return f"{name}  {one[:60]}", tool_input.strip()[:2000]
    return name, _compact_detail(tool_input)


def _codex_image_event(item: dict[str, Any], iid: str, started: bool) -> dict[str, Any]:
    title, path = format_tool_step("view_image", item)
    if not path and not started:
        title = ""  # Some completion notifications only provide the ID.
    failed = item.get("error") or item.get("status") in ("failed", "declined", "error")
    return {
        "op": "tool_start" if started else "tool_update", "id": iid, "name": "view_image",
        "title": title, "detail": path, "status": "running" if started else ("error" if failed else "done"),
    }


def apply_timeline_event(timeline: list[dict[str, Any]], ev: dict[str, Any]) -> bool:
    """Apply one incremental chronological timeline event to `ChatMessage.timeline` in place.

    Segment schemas stored in `timeline`:
      - `{"kind": "thinking", "id": str, "text": str, "done": bool}`
      - `{"kind": "tool", "id": str, "name": str, "title": str, "detail": str, "status": str, "output": str}`
      - `{"kind": "text", "id": str, "text": str}`
    """
    if not isinstance(ev, dict):
        return False
    op = str(ev.get("op") or "").strip()
    if not op:
        return False

    if op == "thinking_delta":
        delta = str(ev.get("delta") or "")
        if not delta:
            return False
        seg_id = str(ev.get("id") or "")
        # Merge into matching thinking segment or trailing open thinking segment
        target: dict[str, Any] | None = None
        if seg_id:
            for seg in reversed(timeline):
                if seg.get("kind") == "thinking" and seg.get("id") == seg_id:
                    target = seg
                    break
        if target is None and timeline and timeline[-1].get("kind") == "thinking" and not timeline[-1].get("done"):
            if not seg_id or not timeline[-1].get("id"):
                target = timeline[-1]
        if target is not None:
            target["text"] = str(target.get("text") or "") + delta
            if seg_id and not target.get("id"):
                target["id"] = seg_id
            return True
        timeline.append({"kind": "thinking", "id": seg_id or f"th_{len(timeline)}", "text": delta, "done": False})
        return True

    if op == "thinking_done":
        seg_id = str(ev.get("id") or "")
        changed = False
        for seg in reversed(timeline):
            if seg.get("kind") == "thinking":
                if not seg_id or seg.get("id") == seg_id:
                    if not seg.get("done"):
                        seg["done"] = True
                        changed = True
                    if seg_id:
                        break
        return changed

    if op == "tool_start":
        # Close any open thinking block before starting a tool step
        if timeline and timeline[-1].get("kind") == "thinking" and not timeline[-1].get("done"):
            timeline[-1]["done"] = True
        tid = str(ev.get("id") or f"tool_{len(timeline)}")
        title = str(ev.get("title") or ev.get("name") or "执行步骤").strip()
        name = str(ev.get("name") or "").strip()
        detail = str(ev.get("detail") or "").strip()
        status = str(ev.get("status") or "running").strip()
        for seg in reversed(timeline):
            if seg.get("kind") == "tool" and seg.get("id") == tid:
                if title and (len(title) > len(str(seg.get("title") or "")) or seg.get("title") == seg.get("name")):
                    seg["title"] = title
                if detail and not seg.get("detail"):
                    seg["detail"] = detail
                if name and not seg.get("name"):
                    seg["name"] = name
                return True
        timeline.append({
            "kind": "tool",
            "id": tid,
            "name": name,
            "title": title,
            "detail": detail,
            "status": status,
            "output": "",
        })
        return True

    if op == "tool_update":
        tid = str(ev.get("id") or "")
        target = None
        if tid:
            for seg in reversed(timeline):
                if seg.get("kind") == "tool" and seg.get("id") == tid:
                    target = seg
                    break
        if target is None and not ev.get("name"):
            for seg in reversed(timeline):
                if seg.get("kind") == "tool" and seg.get("status") == "running":
                    target = seg
                    break
        if target is None:
            if not ev.get("title"):
                return False
            target = {
                "kind": "tool",
                "id": tid or f"tool_{len(timeline)}",
                "name": str(ev.get("name") or ""),
                "title": str(ev.get("title") or "执行步骤"),
                "detail": str(ev.get("detail") or ""),
                "status": str(ev.get("status") or "done"),
                "output": str(ev.get("output") or ""),
            }
            timeline.append(target)
            return True
        if ev.get("title"):
            target["title"] = str(ev["title"])
        if ev.get("detail"):
            target["detail"] = str(ev["detail"])
        if ev.get("status"):
            target["status"] = str(ev["status"])
        if ev.get("output"):
            out_s = str(ev["output"]).strip()
            if out_s:
                target["output"] = out_s[:1600]
        return True

    if op == "text_delta":
        delta = str(ev.get("delta") or "")
        if not delta:
            return False
        # Close any open thinking block when assistant text starts arriving
        if timeline and timeline[-1].get("kind") == "thinking" and not timeline[-1].get("done"):
            timeline[-1]["done"] = True
        seg_id = str(ev.get("id") or "")
        if timeline and timeline[-1].get("kind") == "text":
            prev_id = str(timeline[-1].get("id") or "")
            if not seg_id or not prev_id or prev_id == seg_id:
                timeline[-1]["text"] = str(timeline[-1].get("text") or "") + delta
                return True
            # Two consecutive text segments with different IDs: merge with paragraph break to keep clean flow
            prev_txt = str(timeline[-1].get("text") or "")
            sep = "\n\n" if (prev_txt and not prev_txt.endswith("\n") and not delta.startswith("\n")) else ""
            timeline[-1]["text"] = prev_txt + sep + delta
            timeline[-1]["id"] = seg_id
            return True
        timeline.append({"kind": "text", "id": seg_id or f"txt_{len(timeline)}", "text": delta})
        return True

    return False


class LiveTurnHandle:
    """Thread-safe live mid-turn steering channel bound to an active streaming CLI turn."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._injector: Callable[[str, list[str]], bool] | None = None
        self._mode_label: str = ""  # codex_steer | claude_stream | agy_acp

    @property
    def supports_live_steer(self) -> bool:
        with self._lock:
            return self._injector is not None

    @property
    def mode_label(self) -> str:
        with self._lock:
            return self._mode_label

    def attach(self, injector: Callable[[str, list[str]], bool], mode_label: str = "live") -> None:
        with self._lock:
            self._injector = injector
            self._mode_label = mode_label

    def detach(self) -> None:
        with self._lock:
            self._injector = None

    def inject(self, text: str, image_paths: list[str] | None = None) -> bool:
        with self._lock:
            fn = self._injector
        if fn is None:
            return False
        try:
            return bool(fn(text, list(image_paths or [])))
        except Exception:
            return False


class CancelToken:
    """Thread-safe cancellation token linked to active subprocesses and HTTP streams."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._procs: list[subprocess.Popen] = []
        self._closers: list[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def register_process(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.append(proc)
        if self._event.is_set():
            self._kill_proc(proc)

    def unregister_process(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if proc in self._procs:
                self._procs.remove(proc)

    def register_closer(self, fn: Callable[[], None]) -> None:
        with self._lock:
            self._closers.append(fn)
        if self._event.is_set():
            try:
                fn()
            except Exception:
                pass

    def unregister_closer(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if fn in self._closers:
                self._closers.remove(fn)

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            procs = list(self._procs)
            closers = list(self._closers)
        for fn in closers:
            try:
                fn()
            except Exception:
                pass
        for proc in procs:
            self._kill_proc(proc)

    @staticmethod
    def _kill_proc(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=3,
                    check=True,
                )
            else:
                proc.terminate()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _safe_exists(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_read_json(path: Path) -> dict:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _dedup(seq: list[str]) -> list[str]:
    out: list[str] = []
    for item in seq:
        s = (item or "").strip()
        if s and s not in out:
            out.append(s)
    return out


# ------------------------------------------------------------------
# Local CLI Config Auto-Detection (Models + Reasoning Effort)
# ------------------------------------------------------------------
def _detect_codex_profile() -> LocalEngineProfile:
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    default_model = ""
    default_effort = ""
    default_service_tier = ""
    sources: list[str] = []

    cfg_path = codex_home / "config.toml"
    if _safe_exists(cfg_path):
        sources.append(str(cfg_path))
        try:
            raw_bytes = cfg_path.read_bytes()
            if tomllib is not None:
                parsed = tomllib.loads(raw_bytes.decode("utf-8", errors="replace"))
                if isinstance(parsed.get("model"), str):
                    default_model = parsed["model"].strip()
                if isinstance(parsed.get("model_reasoning_effort"), str):
                    default_effort = parsed["model_reasoning_effort"].strip()
                if isinstance(parsed.get("service_tier"), str):
                    default_service_tier = parsed["service_tier"].strip()
        except Exception:
            try:
                txt = cfg_path.read_text(encoding="utf-8", errors="replace")
                m_mod = re.search(r'^\s*model\s*=\s*"([^"]+)"', txt, flags=re.MULTILINE)
                if m_mod:
                    default_model = m_mod.group(1).strip()
                m_eff = re.search(r'^\s*model_reasoning_effort\s*=\s*"([^"]+)"', txt, flags=re.MULTILINE)
                if m_eff:
                    default_effort = m_eff.group(1).strip()
            except Exception:
                pass

    models: list[str] = []
    model_efforts: dict[str, list[str]] = {}
    fast_support: dict[str, bool] = {}
    all_efforts: list[str] = []

    for fname in ("models_cache.json", "model_catalog.json"):
        data = _safe_read_json(codex_home / fname)
        raw_models = data.get("models")
        if not isinstance(raw_models, list):
            continue
        if str(codex_home / fname) not in sources:
            sources.append(fname)
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            slug = str(item.get("slug") or item.get("id") or "").strip()
            if not slug:
                continue
            if slug not in models:
                models.append(slug)
            tiers = item.get("service_tiers")
            speeds = item.get("additional_speed_tiers")
            if slug not in fast_support and (isinstance(tiers, list) or isinstance(speeds, list)):
                available = list(speeds) if isinstance(speeds, list) else []
                if isinstance(tiers, list):
                    available.extend(t.get("id") if isinstance(t, dict) else t for t in tiers)
                fast_support[slug] = "priority" in available or "fast" in available
            levels_raw = item.get("supported_reasoning_levels") or []
            levels: list[str] = []
            for lv in levels_raw:
                if isinstance(lv, dict) and lv.get("effort"):
                    levels.append(str(lv["effort"]).strip())
                elif isinstance(lv, str) and lv.strip():
                    levels.append(lv.strip())
            if levels and slug not in model_efforts:
                model_efforts[slug] = _dedup(levels)
                all_efforts.extend(levels)
            if not default_effort and slug == default_model and item.get("default_reasoning_level"):
                default_effort = str(item["default_reasoning_level"]).strip()

    if default_model:
        models = _dedup([default_model, *models])
    if not models:
        models = ["gpt-5.4", "gpt-5.3-codex", "o3"]
    efforts = _dedup(all_efforts) or ["low", "medium", "high", "xhigh", "max"]
    return LocalEngineProfile(
        engine="codex",
        default_model=default_model,
        default_effort=default_effort,
        models=models,
        efforts=efforts,
        model_efforts=model_efforts,
        default_service_tier=default_service_tier,
        model_fast_support=fast_support,
        config_source=" · ".join(sources[:2]),
    )


def _detect_claude_profile() -> LocalEngineProfile:
    """Read Claude Code local settings & cached model catalog from disk (never invokes claude CLI)."""
    claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    default_model = ""
    default_effort = ""
    sources: list[str] = []

    settings_path = claude_home / "settings.json"
    sdata = _safe_read_json(settings_path)
    if sdata:
        sources.append("~/.claude/settings.json")
        if isinstance(sdata.get("model"), str):
            default_model = sdata["model"].strip()
        if isinstance(sdata.get("effortLevel"), str):
            default_effort = sdata["effortLevel"].strip()
        ms = sdata.get("modelSettings")
        if isinstance(ms, dict):
            if default_model and isinstance(ms.get(default_model), dict):
                eff = ms[default_model].get("effortLevel")
                if isinstance(eff, str) and eff.strip() and not default_effort:
                    default_effort = eff.strip()
            else:
                for m_id, m_cfg in ms.items():
                    if isinstance(m_id, str) and m_id.strip():
                        if not default_model:
                            default_model = m_id.strip()
                        if isinstance(m_cfg, dict) and isinstance(m_cfg.get("effortLevel"), str) and not default_effort:
                            default_effort = m_cfg["effortLevel"].strip()
                        break

    models: list[str] = []
    model_efforts: dict[str, list[str]] = {}
    all_efforts: list[str] = []

    mc_dir = claude_home / "cache" / "model-catalog"
    try:
        if mc_dir.is_dir():
            # Prefer -cc.json (Claude Code CLI catalog), then newest -ccd.json
            cc_files = sorted(mc_dir.glob("*-cc.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            ccd_files = sorted(mc_dir.glob("*-ccd.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for mf in [*cc_files[:1], *ccd_files[:1]]:
                cdata = _safe_read_json(mf)
                raw_models = (((cdata.get("catalog") or {}).get("config") or {}).get("models")) or []
                if not isinstance(raw_models, list):
                    continue
                sources.append("model-catalog")
                for item in raw_models:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or "").strip()
                    if not mid:
                        continue
                    if mid not in models:
                        models.append(mid)
                    rt = item.get("runtime") or {}
                    levels_raw = rt.get("effort_levels")
                    if not levels_raw and isinstance(item.get("thinking"), dict):
                        levels_raw = [
                            opt.get("id")
                            for opt in (item["thinking"].get("effort_options") or [])
                            if isinstance(opt, dict) and opt.get("id")
                        ]
                    if isinstance(levels_raw, list):
                        clean_lv = _dedup([str(x) for x in levels_raw if x])
                        if mid not in model_efforts:
                            model_efforts[mid] = clean_lv
                            all_efforts.extend(clean_lv)
                    elif mid not in model_efforts:
                        model_efforts[mid] = []
                    if not default_effort and mid == default_model and isinstance(rt.get("default_effort"), str):
                        default_effort = rt["default_effort"].strip()
                if models:
                    break
    except OSError:
        pass

    if default_model:
        models = _dedup([default_model, *models])
    if not models:
        models = ["claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5-20251001"]
    efforts = _dedup(all_efforts) or list(DEFAULT_EFFORT_LEVELS)
    return LocalEngineProfile(
        engine="claude",
        default_model=default_model,
        default_effort=default_effort,
        models=models,
        efforts=efforts,
        model_efforts=model_efforts,
        config_source=" · ".join(_dedup(sources)),
    )


def _detect_antigravity_profile() -> LocalEngineProfile:
    home = Path.home()
    default_model = ""
    default_effort = ""
    sources: list[str] = []

    for cand in (
        home / ".gemini" / "antigravity-cli" / "settings.json",
        home / ".gemini" / "settings.json",
    ):
        data = _safe_read_json(cand)
        if not data:
            continue
        if isinstance(data.get("model"), str) and data["model"].strip():
            default_model = data["model"].strip()
            sources.append(cand.name)
            m_eff = re.search(r"\((low|medium|high|xhigh|max)\)\s*$", default_model, flags=re.IGNORECASE)
            if m_eff and not default_effort:
                default_effort = m_eff.group(1).lower()
        if isinstance(data.get("effort"), str) and data["effort"].strip():
            default_effort = data["effort"].strip().lower()
            sources.append(cand.name)

    curated = [
        "Gemini 3.8 Pro",
        "Gemini 3.8 Flash",
        "Gemini 3.5 Pro",
        "Claude Opus 5.5",
        "Claude Sonnet 5.5",
    ]
    models = _dedup([default_model, *curated]) if default_model else curated
    return LocalEngineProfile(
        engine="antigravity",
        default_model=default_model,
        default_effort=default_effort,
        models=models,
        efforts=list(DEFAULT_EFFORT_LEVELS),
        model_efforts={},
        config_source=" · ".join(_dedup(sources)),
    )


def _dsh_home() -> Path:
    return Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))


def _read_dsh_desktop_model_defaults() -> tuple[str, str, str, str]:
    """Read (provider, model, reasoningEffort, source_path) from DeepSeek Harness profile patch YAML."""
    home = _dsh_home()
    for prof_name in ("desktop", "headless"):
        patch_file = home / "profiles" / prof_name / "cordis.patch.yml"
        if not _safe_exists(patch_file):
            continue
        try:
            txt = patch_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.search(
            r"^\s*-\s+id:\s*agent-default-model\b(.*?)(?=^\s*-\s+id:|\Z)",
            txt,
            flags=re.MULTILINE | re.DOTALL,
        )
        if not m:
            continue
        block = m.group(1)
        prov_m = re.search(r"^\s+provider:\s*[\"']?([^\s\"'#]+)[\"']?", block, flags=re.MULTILINE)
        mod_m = re.search(r"^\s+model:\s*[\"']?([^\s\"'#]+)[\"']?", block, flags=re.MULTILINE)
        eff_m = re.search(r"^\s+reasoningEffort:\s*[\"']?([^\s\"'#]+)[\"']?", block, flags=re.MULTILINE)
        provider = prov_m.group(1).strip() if prov_m else "deepseek-official"
        model = mod_m.group(1).strip() if mod_m else ""
        effort = eff_m.group(1).strip().lower() if eff_m else ""
        if model or effort:
            return provider, model, effort, str(patch_file)
    return "deepseek-official", "", "", ""


def _detect_deepseek_profile(cfg: EngineConfig | None = None, extra_models: list[str] | None = None) -> LocalEngineProfile:
    _prov, local_model, local_effort, src = _read_dsh_desktop_model_defaults()
    cfg_model = (cfg.default_model or "").strip() if cfg else ""
    if cfg_model in ("deepseek-chat", "deepseek-reasoner"):
        cfg_model = ""
    default_model = local_model or cfg_model or "deepseek-flash"
    default_effort = local_effort if local_effort in DEEPSEEK_EFFORT_LEVELS else ""
    models = _dedup([default_model, *DEEPSEEK_MODELS, *(extra_models or [])])
    return LocalEngineProfile(
        engine="deepseek",
        default_model=default_model,
        default_effort=default_effort,
        models=models,
        efforts=list(DEEPSEEK_EFFORT_LEVELS),
        model_efforts={m: list(DEEPSEEK_EFFORT_LEVELS) for m in models},
        config_source=src or "DeepSeek Harness",
    )


def detect_local_cli_profile(engine: str, cfg: EngineConfig | None = None) -> LocalEngineProfile:
    if engine == "codex":
        return _detect_codex_profile()
    if engine == "claude":
        return _detect_claude_profile()
    if engine == "antigravity":
        return _detect_antigravity_profile()
    if engine == "deepseek":
        return _detect_deepseek_profile(cfg)
    return LocalEngineProfile(engine=engine, models=[], efforts=[])


def detect_all_local_profiles(settings: AppSettings) -> dict[str, LocalEngineProfile]:
    return {
        key: detect_local_cli_profile(key, settings.engines.get(key))
        for key in ("antigravity", "codex", "claude", "deepseek", "custom")
    }


# ------------------------------------------------------------------
# Executable & App Discovery
# ------------------------------------------------------------------
def find_codex_app_exe(allow_powershell: bool = False) -> str:
    """Locate bundled codex.exe inside the Microsoft Store OpenAI Codex Desktop App."""
    if sys.platform != "win32":
        return ""

    # 1. Fast zero-subprocess lookup via Windows AppModel package registry
    try:
        import winreg

        reg_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        found_pkgs: list[tuple[str, Path]] = []
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as root_key:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(root_key, idx)
                    idx += 1
                except OSError:
                    break
                if not sub.startswith("OpenAI.Codex_"):
                    continue
                try:
                    with winreg.OpenKey(root_key, sub) as pk:
                        pkg_root, _ = winreg.QueryValueEx(pk, "PackageRootFolder")
                    cand = Path(str(pkg_root)) / "app" / "resources" / "codex.exe"
                    if _safe_exists(cand):
                        found_pkgs.append((sub, cand))
                except OSError:
                    continue
        if found_pkgs:
            found_pkgs.sort(key=lambda pair: pair[0], reverse=True)
            return str(found_pkgs[0][1])
    except Exception:
        pass

    # 2. Direct WindowsApps directory scan
    try:
        winapps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        if winapps.is_dir():
            matches = sorted(winapps.glob("OpenAI.Codex_*"), reverse=True)
            for pkg in matches:
                cand = pkg / "app" / "resources" / "codex.exe"
                if _safe_exists(cand):
                    return str(cand)
    except OSError:
        pass

    # 3. PowerShell Get-AppxPackage fallback
    if allow_powershell:
        try:
            ps_cmd = (
                "Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue "
                "| Sort-Object Version -Descending | Select-Object -First 1 -ExpandProperty InstallLocation"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
                timeout=6,
                check=False,
            )
            loc = (proc.stdout or "").strip().splitlines()
            if loc:
                cand = Path(loc[0].strip()) / "app" / "resources" / "codex.exe"
                if _safe_exists(cand):
                    return str(cand)
        except Exception:
            pass

    return ""


def find_antigravity_app() -> tuple[str, str]:
    """Locate the installed Antigravity Desktop App (Antigravity.exe) and its version if present."""
    if sys.platform != "win32":
        return "", ""
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    prog = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    candidates = [
        local / "Programs" / "antigravity" / "Antigravity.exe",
        prog / "Antigravity" / "Antigravity.exe",
    ]
    for exe in candidates:
        if _safe_exists(exe):
            ver = ""
            ver_file = exe.parent / "version"
            if _safe_exists(ver_file):
                try:
                    ver = ver_file.read_text(encoding="utf-8", errors="ignore").strip()[:40]
                except OSError:
                    pass
            return str(exe), ver
    return "", ""


def resolve_effective_proxy(settings: AppSettings | None, engine: str = "") -> str:
    """Resolve optional explicit proxy URL from settings for CLI subprocesses."""
    _ = engine
    return (getattr(settings, "proxy_url", "") or "").strip() if settings is not None else ""


def _proxy_env(proxy_url: str) -> dict[str, str]:
    p = (proxy_url or "").strip()
    if not p:
        return {}
    return {
        "HTTP_PROXY": p,
        "HTTPS_PROXY": p,
        "ALL_PROXY": p,
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "http_proxy": p,
        "https_proxy": p,
        "all_proxy": p,
        "no_proxy": "localhost,127.0.0.1,::1",
    }


def _candidate_paths(engine: str) -> list[Path]:
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    winget = local / "Microsoft" / "WinGet" / "Packages"
    candidates: list[Path] = []

    if engine == "claude":
        try:
            if winget.is_dir():
                for pkg in winget.glob("Anthropic.ClaudeCode*"):
                    candidates.append(pkg / "claude.exe")
        except OSError:
            pass
        candidates.extend([
            home / ".local" / "bin" / "claude.exe",
            appdata / "npm" / "claude.cmd",
            local / "pnpm" / "claude.cmd",
        ])
    elif engine == "codex":
        try:
            if winget.is_dir():
                for pkg in winget.glob("*Codex*"):
                    candidates.append(pkg / "codex.exe")
        except OSError:
            pass
        candidates.extend([
            local / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe",
            appdata / "npm" / "codex.cmd",
            local / "pnpm" / "codex.cmd",
            home / ".bun" / "bin" / "codex.exe",
            home / ".cargo" / "bin" / "codex.exe",
            home / ".local" / "bin" / "codex.exe",
        ])
    elif engine == "antigravity":
        candidates.extend([
            local / "agy" / "bin" / "agy.exe",
            local / "agy" / "bin" / "agy.cmd",
            appdata / "Antigravity" / "bin" / "agy.exe",
            appdata / "Antigravity" / "bin" / "agy.cmd",
            home / ".gemini" / "antigravity" / "bin" / "agy.exe",
            home / ".gemini" / "antigravity" / "bin" / "agy.cmd",
            local / "Programs" / "antigravity" / "bin" / "agy.exe",
            home / ".local" / "bin" / "agy.exe",
            appdata / "npm" / "agy.cmd",
        ])
    elif engine == "deepseek":
        for root_dir in (
            local / "Programs" / "DeepSeek Harness",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "DeepSeek Harness",
        ):
            candidates.append(root_dir / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd")
            candidates.append(root_dir / "DeepSeek Harness.exe")
        candidates.extend([
            appdata / "npm" / "dsh.cmd",
            local / "pnpm" / "dsh.cmd",
            home / ".local" / "bin" / "dsh.exe",
        ])
    return candidates


def find_deepseek_harness() -> tuple[str, str, str]:
    """Locate DeepSeek Harness CLI (`dsh.cmd` / `DeepSeek Harness.exe`) and its version with zero subprocesses."""
    reg_ver = ""
    reg_install_dir = ""
    reg_cmd_dir = ""

    if sys.platform == "win32":
        try:
            import winreg

            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\DeepSeekHarness\Command") as k:
                    d_val, _ = winreg.QueryValueEx(k, "Directory")
                    if d_val:
                        reg_cmd_dir = str(d_val).strip()
            except OSError:
                pass

            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                uninst = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
                try:
                    with winreg.OpenKey(hive, uninst) as root_k:
                        idx = 0
                        while True:
                            try:
                                sub = winreg.EnumKey(root_k, idx)
                                idx += 1
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(root_k, sub) as sk:
                                    dname, _ = winreg.QueryValueEx(sk, "DisplayName")
                                    if "deepseek harness" not in str(dname).lower():
                                        continue
                                    try:
                                        reg_install_dir = str(winreg.QueryValueEx(sk, "InstallLocation")[0]).strip()
                                    except OSError:
                                        pass
                                    try:
                                        reg_ver = str(winreg.QueryValueEx(sk, "DisplayVersion")[0]).strip()
                                    except OSError:
                                        pass
                                    break
                            except OSError:
                                continue
                except OSError:
                    continue
                if reg_install_dir:
                    break
        except Exception:
            pass

    # 1. PATH lookup
    for name in ("dsh.cmd", "dsh.exe", "dsh"):
        found = shutil.which(name)
        if found:
            if sys.platform == "win32" and found.lower().endswith(".ps1"):
                sib = Path(found).with_suffix(".cmd")
                if _safe_exists(sib):
                    return str(sib), "DeepSeek Harness", reg_ver
            return found, "DeepSeek Harness", reg_ver

    # 2. Registry command directory
    if reg_cmd_dir:
        cand = Path(reg_cmd_dir) / "dsh.cmd"
        if _safe_exists(cand):
            return str(cand), "DeepSeek Harness", reg_ver

    # 3. Registry install location
    if reg_install_dir:
        inst = Path(reg_install_dir)
        for rel in (
            Path("resources") / "runtime" / "cli" / "bin" / "dsh.cmd",
            Path("DeepSeek Harness.exe"),
        ):
            cand = inst / rel
            if _safe_exists(cand):
                return str(cand), "DeepSeek Harness", reg_ver

    # 4. Well-known install locations
    for cand in _candidate_paths("deepseek"):
        if _safe_exists(cand):
            return str(cand), "DeepSeek Harness", reg_ver

    return "", "", ""


def _build_dsh_command(executable: str, args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Build direct Electron-as-Node command for DeepSeek Harness CLI to avoid cmd.exe quoting quirks."""
    p = Path(executable)
    harness_root: Path | None = None
    low = p.name.lower()
    if low == "deepseek harness.exe":
        harness_root = p.parent
    elif low in ("dsh.cmd", "dsh.bat"):
        # Standard layout: <root>\resources\runtime\cli\bin\dsh.cmd
        try:
            cand_root = p.resolve().parents[4]
            if _safe_exists(cand_root / "DeepSeek Harness.exe"):
                harness_root = cand_root
        except (IndexError, OSError):
            pass

    if harness_root is not None:
        exe_bin = harness_root / "DeepSeek Harness.exe"
        asar_file = harness_root / "resources" / "app.asar"
        if _safe_exists(exe_bin) and _safe_exists(asar_file):
            cli_js = (
                asar_file
                / "dsh"
                / "node_modules"
                / "@deepseek-ai"
                / "dsh-desktop-host"
                / "lib"
                / "cli.js"
            )
            return [str(exe_bin), "--expose-internals", str(cli_js), *args], {"ELECTRON_RUN_AS_NODE": "1"}

    return _wrap_command(executable, args), {}


def _dsh_has_local_credentials(cfg: EngineConfig | None = None) -> bool:
    cred_file = _dsh_home() / ".credentials.yaml"
    try:
        if cred_file.is_file() and cred_file.stat().st_size > 16:
            return True
    except OSError:
        pass
    if os.environ.get("DEEPSEEK_API_KEY", "").strip():
        return True
    if cfg is not None and (cfg.api_key or "").strip():
        return True
    return False


def resolve_executable(engine: str, configured: str = "", *, allow_powershell: bool = False) -> tuple[str, str]:
    """Resolve (executable_path, source_label) for an engine on Windows/POSIX."""
    configured = (configured or "").strip().strip('"')
    if configured:
        p = Path(configured)
        if _safe_exists(p):
            src = "Codex App" if ("OpenAI.Codex_" in str(p) and engine == "codex") else "自定义路径"
            return str(p), src
        found = shutil.which(configured)
        if found:
            return found, "自定义路径"

    names_map = {
        "claude": ["claude.exe", "claude.cmd", "claude"],
        "codex": ["codex.exe", "codex.cmd", "codex"],
        "antigravity": ["agy.exe", "agy.cmd", "agy"],
        "deepseek": ["dsh.cmd", "dsh.exe", "dsh"],
    }

    if engine == "deepseek":
        dsh_exe, dsh_src, _ver = find_deepseek_harness()
        if dsh_exe:
            return dsh_exe, dsh_src
        return "", ""

    if sys.platform == "win32":
        for cand in _candidate_paths(engine):
            if cand.suffix.lower() == ".exe" and _safe_exists(cand):
                return str(cand), "CLI"

    for name in names_map.get(engine, []):
        found = shutil.which(name)
        if found:
            if sys.platform == "win32" and found.lower().endswith(".ps1"):
                sibling_cmd = Path(found).with_suffix(".cmd")
                if _safe_exists(sibling_cmd):
                    return str(sibling_cmd), "CLI"
            return found, "CLI"

    for cand in _candidate_paths(engine):
        if _safe_exists(cand):
            return str(cand), "CLI"

    if engine == "codex":
        app_exe = find_codex_app_exe(allow_powershell=allow_powershell)
        if app_exe:
            return app_exe, "Codex App"

    return "", ""


def _wrap_command(executable: str, args: list[str]) -> list[str]:
    lower = executable.lower()
    if sys.platform == "win32" and lower.endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", executable, *args]
    if sys.platform == "win32" and lower.endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", executable, *args]
    return [executable, *args]


def probe_version(executable: str) -> str:
    if not executable:
        return ""
    try:
        proc = subprocess.run(
            _wrap_command(executable, ["--version"]),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=6,
            check=False,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip() and not ln.strip().startswith("WARNING")]
        return lines[0][:80] if lines else ""
    except Exception:
        return ""


def probe_dsh_version(executable: str) -> str:
    if not executable:
        return ""
    try:
        cmd, extra = _build_dsh_command(executable, ["--version"])
        env = os.environ.copy()
        env.update(extra)
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
            timeout=8,
            check=False,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip() and not ln.strip().startswith("WARNING")]
        return lines[0][:80] if lines else ""
    except Exception:
        return ""


def probe_agy_models(executable: str, proxy_url: str = "") -> list[str]:
    """Fetch live model IDs from `agy models` using the effective proxy environment."""
    if not executable:
        return []
    env = os.environ.copy()
    env.update(_proxy_env(proxy_url))
    env["NO_COLOR"] = "1"
    try:
        proc = subprocess.run(
            _wrap_command(executable, ["models"]),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
            check=False,
        )
        models: list[str] = []
        for raw in (proc.stdout or "").splitlines():
            line = raw.strip()
            if not line or line.lower().startswith(("fetching", "warning", "error")):
                continue
            slug = line.split("\t", 1)[0].split()[0].strip()
            if slug and slug not in models and re.match(r"^[A-Za-z0-9._-]+$", slug):
                models.append(slug)
        return models
    except Exception:
        return []


def detect_engine(
    engine: str,
    cfg: EngineConfig,
    probe: bool = False,
    settings: AppSettings | None = None,
) -> DetectionResult:
    """Detect availability + local CLI model/effort configuration of an AI engine."""
    profile = detect_local_cli_profile(engine, cfg)

    if engine == "deepseek":
        exe, src = resolve_executable("deepseek", cfg.executable, allow_powershell=probe)
        _, _, reg_ver = find_deepseek_harness()
        if exe:
            ver = reg_ver or (probe_dsh_version(exe) if probe else "")
            has_cred = _dsh_has_local_credentials(cfg)
            ver_txt = f"dsh {ver}" if ver and not ver.lower().startswith("dsh") else (ver or "dsh CLI 已就绪")
            cred_note = "" if has_cred else "（未检测到本地凭证，请先在 DeepSeek Harness 中配置）"
            return DetectionResult(
                engine="deepseek",
                available=True,
                path=exe,
                version=ver_txt,
                backend="cli",
                app_detected=True,
                app_path=exe,
                source_label=src or "DeepSeek Harness",
                note=f"{ver_txt}{cred_note}",
                profile=profile,
            )
        return DetectionResult(
            engine="deepseek",
            available=False,
            path="",
            backend="cli",
            source_label="DeepSeek Harness",
            note=ENGINE_META["deepseek"]["install_hint"],
            profile=profile,
        )

    if engine == "custom":
        has_tpl = bool((cfg.custom_template or "").strip() or (cfg.executable or "").strip())
        return DetectionResult(
            engine=engine,
            available=has_tpl,
            path=cfg.executable or cfg.custom_template,
            backend="template",
            source_label="自定义",
            note="已配置自定义命令" if has_tpl else "未配置命令模板",
            profile=profile,
        )

    if engine == "antigravity":
        app_exe, app_ver = find_antigravity_app()
        if cfg.backend == "sdk":
            has_sdk = importlib.util.find_spec("google.antigravity") is not None
            return DetectionResult(
                engine=engine,
                available=has_sdk,
                path="google.antigravity (Python SDK)" if has_sdk else "",
                backend="sdk",
                app_detected=bool(app_exe),
                app_path=app_exe,
                source_label="SDK",
                note="Python SDK 可用" if has_sdk else "未安装 google-antigravity (pip install google-antigravity)",
                profile=profile,
            )

        exe, src = resolve_executable(engine, cfg.executable, allow_powershell=probe)
        if exe:
            ver = probe_version(exe) if probe else ""
            eff_proxy = resolve_effective_proxy(settings, "antigravity")
            if probe:
                live_models = probe_agy_models(exe, eff_proxy)
                if live_models:
                    merged = _dedup(([profile.default_model] if profile.default_model else []) + live_models)
                    profile.models = merged
                    if not profile.default_model:
                        profile.default_model = merged[0]
            px_note = f" · 代理 {eff_proxy}" if eff_proxy else ""
            return DetectionResult(
                engine=engine,
                available=True,
                path=exe,
                version=f"agy {ver}" if ver and not ver.lower().startswith("agy") else ver,
                backend="cli",
                app_detected=bool(app_exe),
                app_path=app_exe,
                source_label=src or "agy CLI",
                note=(f"agy {ver}{px_note}" if ver else f"agy CLI 已就绪{px_note}"),
                profile=profile,
            )

        if importlib.util.find_spec("google.antigravity") is not None:
            return DetectionResult(
                engine=engine,
                available=True,
                path="google.antigravity (Python SDK)",
                backend="sdk",
                app_detected=bool(app_exe),
                app_path=app_exe,
                source_label="SDK",
                note="检测到 Python SDK，可切换为 SDK 后端",
                profile=profile,
            )

        if app_exe:
            v_str = f" v{app_ver}" if app_ver else ""
            return DetectionResult(
                engine=engine,
                available=False,
                path="",
                backend="cli",
                app_detected=True,
                app_path=app_exe,
                source_label="Antigravity App",
                note=f"已识别 Antigravity App{v_str}（桌面 GUI，请安装官方 agy CLI 以支持自动调用）",
                profile=profile,
            )

        return DetectionResult(
            engine=engine,
            available=False,
            path="",
            backend=cfg.backend,
            note=ENGINE_META["antigravity"]["install_hint"],
            profile=profile,
        )

    # Codex & Claude Code (never invoke claude.exe during detection)
    exe, src = resolve_executable(engine, cfg.executable, allow_powershell=probe)
    if exe:
        ver = probe_version(exe) if (probe and engine != "claude") else ""
        prefix = f"[{src}] " if src == "Codex App" else ""
        eff_backend = "cli"
        note_str = f"{prefix}{ver}".strip() if ver else f"{src or 'CLI'} 已就绪"
        if engine == "claude":
            want_int = (cfg.backend or "interactive") != "cli"
            if want_int and _has_winpty():
                eff_backend = "interactive"
                note_str = "交互模式已就绪 (ConPTY + Hooks)"
            elif want_int:
                eff_backend = "cli"
                note_str = "未检测到 pywinpty，自动使用流式 JSON 模式"
            else:
                eff_backend = "cli"
                note_str = "流式 JSON 模式已就绪"
        return DetectionResult(
            engine=engine,
            available=True,
            path=exe,
            version=f"{prefix}{ver}".strip() if ver else ("Codex App 内置 CLI" if src == "Codex App" else ("交互模式" if eff_backend == "interactive" else "CLI 已就绪")),
            backend=eff_backend,
            app_detected=(src == "Codex App"),
            app_path=exe if src == "Codex App" else "",
            source_label=src or ("交互模式" if eff_backend == "interactive" else "CLI"),
            note=note_str,
            profile=profile,
        )

    return DetectionResult(
        engine=engine,
        available=False,
        path="",
        backend=cfg.backend,
        note=ENGINE_META.get(engine, {}).get("install_hint", "未检测到可执行文件"),
        profile=profile,
    )


def detect_all_engines(settings: AppSettings, probe: bool = False) -> dict[str, DetectionResult]:
    return {
        key: detect_engine(key, settings.engines[key], probe=probe, settings=settings)
        for key in ("antigravity", "codex", "claude", "deepseek", "custom")
        if key in settings.engines
    }


# ------------------------------------------------------------------
# Streaming Execution Adapters
# ------------------------------------------------------------------
def _split_extra_args(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=(sys.platform != "win32"))
    except ValueError:
        return text.split()


def _extract_generic_text(obj: object) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        parts = [_extract_generic_text(x) for x in obj]
        return "".join(p for p in parts if p)
    if isinstance(obj, dict):
        if obj.get("type") == "text" and isinstance(obj.get("text"), str):
            return obj["text"]
        for key in ("delta", "text", "result", "content", "output"):
            val = obj.get(key)
            if isinstance(val, str):
                return val
            if isinstance(val, (dict, list)) and key in ("delta", "content"):
                extracted = _extract_generic_text(val)
                if extracted:
                    return extracted
    return ""


_IMAGEGEN_HINT_RE = re.compile(
    r"(?:生图|画图|出图|海报|配图|插画|封面|重画|改图|作图|logo|图标|imagegen|image_generation|poster)",
    re.IGNORECASE,
)


def _run_subprocess_stream(
    cmd: list[str],
    prompt_stdin: str,
    cwd: str,
    timeout: int,
    cancel_token: CancelToken,
    on_line: Callable[[str], None],
    extra_env: dict[str, str | None] | None = None,
    is_tool_active: Callable[[], bool] | None = None,
    tool_idle_limit: int = 0,
    is_waiting_interaction: Callable[[], bool] | None = None,
) -> tuple[int, str, bool]:
    env = os.environ.copy()
    if extra_env:
        for k, v in extra_env.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    work_path = _validate_workdir(cwd)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=work_path,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    cancel_token.register_process(proc)

    stderr_chunks: list[str] = []
    last_activity = [time.monotonic()]
    stop_watch = threading.Event()
    idle_limit = 0 if timeout <= 0 else max(15, int(timeout))

    def _read_stderr() -> None:
        assert proc.stderr is not None
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                if not chunk:
                    break
                last_activity[0] = time.monotonic()
                stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
        except Exception:
            pass

    err_thread = threading.Thread(target=_read_stderr, daemon=True)
    err_thread.start()

    timed_out = False

    def _watchdog() -> None:
        nonlocal timed_out
        if idle_limit <= 0:
            return
        while not stop_watch.wait(1.0):
            if cancel_token.cancelled:
                return
            if is_waiting_interaction is not None and is_waiting_interaction():
                last_activity[0] = time.monotonic()
                continue
            eff_limit = idle_limit
            if is_tool_active is not None and is_tool_active() and tool_idle_limit > eff_limit:
                eff_limit = tool_idle_limit
            if time.monotonic() - last_activity[0] >= eff_limit:
                timed_out = True
                CancelToken._kill_proc(proc)
                return

    watch_thread = threading.Thread(target=_watchdog, daemon=True)
    watch_thread.start()

    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(prompt_stdin.encode("utf-8"))
                proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        assert proc.stdout is not None
        for raw_line in iter(proc.stdout.readline, b""):
            last_activity[0] = time.monotonic()
            if cancel_token.cancelled:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                on_line(line)

        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        CancelToken._kill_proc(proc)
    finally:
        stop_watch.set()
        cancel_token.unregister_process(proc)
        err_thread.join(timeout=2)
        watch_thread.join(timeout=1)

    stderr_text = "".join(stderr_chunks).strip()
    return proc.returncode if proc.returncode is not None else -1, stderr_text, timed_out


class _BiStreamCtrl:
    """Thread-safe stdin controller for bidirectional NDJSON CLI processes."""

    def __init__(
        self,
        proc: subprocess.Popen,
        last_activity: list[float],
        live_handle: LiveTurnHandle | None,
    ) -> None:
        self._proc = proc
        self._last_activity = last_activity
        self._live_handle = live_handle
        self._lock = threading.Lock()
        self._closed = False
        self._close_timer: threading.Timer | None = None
        self.pending_steers = 0

    def mark_activity(self) -> None:
        self._last_activity[0] = time.monotonic()

    def write_line(self, line: str, *, is_steer: bool = False) -> bool:
        with self._lock:
            if self._closed or self._proc.poll() is not None or self._proc.stdin is None:
                return False
            try:
                self._proc.stdin.write((line.rstrip("\r\n") + "\n").encode("utf-8"))
                self._proc.stdin.flush()
                self._last_activity[0] = time.monotonic()
                if is_steer:
                    self.pending_steers += 1
                    if self._close_timer is not None:
                        self._close_timer.cancel()
                        self._close_timer = None
                return True
            except Exception:
                return False

    def cancel_scheduled_close(self) -> None:
        with self._lock:
            if self._close_timer is not None:
                self._close_timer.cancel()
                self._close_timer = None

    def schedule_close_if_idle(self, delay: float = 2.8) -> None:
        with self._lock:
            if self._closed:
                return
            if self._close_timer is not None:
                self._close_timer.cancel()
            t = threading.Timer(delay, self.close_stdin)
            t.daemon = True
            self._close_timer = t
            t.start()

    def close_stdin(self) -> None:
        with self._lock:
            if self._close_timer is not None:
                self._close_timer.cancel()
                self._close_timer = None
            if self._closed:
                return
            self._closed = True
            if self._live_handle is not None:
                self._live_handle.detach()
            stdin = self._proc.stdin
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass


def _run_bidirectional_stream(
    cmd: list[str],
    initial_line: str,
    cwd: str,
    timeout: int,
    cancel_token: CancelToken,
    on_line: Callable[[str, _BiStreamCtrl], None],
    *,
    extra_env: dict[str, str] | None = None,
    is_tool_active: Callable[[], bool] | None = None,
    tool_idle_limit: int = 0,
    is_waiting_interaction: Callable[[], bool] | None = None,
    live_handle: LiveTurnHandle | None = None,
    steer_formatter: Callable[[str, list[str]], str] | None = None,
    on_steer_sent: Callable[[str], None] | None = None,
    mode_label: str = "live",
    pre_initial_lines: list[str] | None = None,
) -> tuple[int, str, bool]:
    """Run a bidirectional NDJSON CLI process keeping stdin open for live mid-turn steering."""
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    work_path = _validate_workdir(cwd)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=work_path,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    cancel_token.register_process(proc)

    stderr_chunks: list[str] = []
    last_activity = [time.monotonic()]
    stop_watch = threading.Event()
    idle_limit = 0 if timeout <= 0 else max(15, int(timeout))
    ctrl = _BiStreamCtrl(proc, last_activity, live_handle)

    if live_handle is not None and steer_formatter is not None:
        def _do_inject(text: str, imgs: list[str]) -> bool:
            if cancel_token.cancelled:
                return False
            payload_line = steer_formatter(text, imgs)
            if not payload_line:
                return False
            ok = ctrl.write_line(payload_line, is_steer=True)
            if ok and on_steer_sent is not None:
                on_steer_sent(text)
            return ok

        live_handle.attach(_do_inject, mode_label=mode_label)

    def _read_stderr() -> None:
        assert proc.stderr is not None
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                if not chunk:
                    break
                last_activity[0] = time.monotonic()
                stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
        except Exception:
            pass

    err_thread = threading.Thread(target=_read_stderr, daemon=True)
    err_thread.start()

    timed_out = False

    def _watchdog() -> None:
        nonlocal timed_out
        if idle_limit <= 0:
            return
        while not stop_watch.wait(1.0):
            if cancel_token.cancelled:
                return
            if is_waiting_interaction is not None and is_waiting_interaction():
                last_activity[0] = time.monotonic()
                continue
            eff_limit = idle_limit
            if is_tool_active is not None and is_tool_active() and tool_idle_limit > eff_limit:
                eff_limit = tool_idle_limit
            if time.monotonic() - last_activity[0] >= eff_limit:
                timed_out = True
                ctrl.close_stdin()
                CancelToken._kill_proc(proc)
                return

    watch_thread = threading.Thread(target=_watchdog, daemon=True)
    watch_thread.start()

    try:
        for pre_ln in (pre_initial_lines or []):
            if pre_ln:
                ctrl.write_line(pre_ln, is_steer=False)
        if initial_line:
            ctrl.write_line(initial_line, is_steer=False)

        assert proc.stdout is not None
        for raw_line in iter(proc.stdout.readline, b""):
            last_activity[0] = time.monotonic()
            if cancel_token.cancelled:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                on_line(line, ctrl)

        ctrl.close_stdin()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        CancelToken._kill_proc(proc)
    finally:
        stop_watch.set()
        ctrl.close_stdin()
        cancel_token.unregister_process(proc)
        err_thread.join(timeout=2)
        watch_thread.join(timeout=1)

    stderr_text = "".join(stderr_chunks).strip()
    return proc.returncode if proc.returncode is not None else -1, stderr_text, timed_out


def _format_dsh_tool_call(tool_name: str, tool_input: object) -> str:
    name = (tool_name or "tool").strip()
    detail = ""
    if isinstance(tool_input, dict):
        for key in ("command", "cmd", "path", "file_path", "filePath", "pattern", "query", "url", "description"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                detail = val.strip().splitlines()[0]
                break
    elif isinstance(tool_input, str) and tool_input.strip():
        detail = tool_input.strip().splitlines()[0]
    if detail:
        if len(detail) > 60:
            detail = detail[:59] + "…"
        return f"{name}: {detail}"
    return f"调用工具 {name}"


def _run_deepseek(
    exe: str,
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    extra_dirs: list[str],
    session_id: str,
    use_resume: bool,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    *,
    extra_env: dict[str, str] | None = None,
    fallback_prompt: str = "",
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult:
    """Run DeepSeek Harness CLI (`dsh --profile headless --json`) with local credentials, streaming, session resume, and interactive question/approval modal bridge."""
    def_provider, def_model, def_effort, _src = _read_dsh_desktop_model_defaults()

    raw_model = (employee.model or cfg.default_model or "").strip()
    if raw_model in ("deepseek-chat", "deepseek-reasoner"):
        raw_model = ""
    model = raw_model or def_model or "deepseek-flash"

    raw_effort = (employee.reasoning_effort or "").strip().lower()
    if raw_effort == "standard":
        raw_effort = ""
    elif raw_effort == "reasoner":
        raw_effort = "high"
    effort = raw_effort if raw_effort in DEEPSEEK_EFFORT_LEVELS else (def_effort if def_effort in DEEPSEEK_EFFORT_LEVELS else "")

    perm = (employee.permission_mode or cfg.permission_mode or "full_auto").strip().lower()
    dsh_perm = {
        "plan": "read-only",
        "accept_edit": "workspace-write",
        "full_auto": "danger-full-access",
        "default": "workspace-write",
    }.get(perm, "workspace-write")

    # Optional local HTTP bridge so DeepSeek Harness `ask_user_question` & approval prompts
    # pop up natively on both desktop and mobile clients via Cordis `--patch`!
    hook_srv: http.server.ThreadingHTTPServer | None = None
    hook_thread: threading.Thread | None = None
    hook_url = ""
    hook_token = uuid.uuid4().hex
    waiting_interaction = [0]
    last_activity = [time.monotonic()]
    bridge_plugin_path = Path(__file__).resolve().parent / "dsh_bridge.mjs"
    use_dsh_bridge = bool(on_interaction is not None and bridge_plugin_path.is_file())

    def _emit_tl_top(ev_obj: dict[str, Any]) -> None:
        if on_timeline is not None:
            on_timeline(ev_obj)

    if use_dsh_bridge:
        class _DshBridgeHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if (self.headers.get("X-Bridge-Token") or "").strip() != hook_token:
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
                try:
                    payload = json.loads(raw_body)
                except Exception:
                    payload = {}
                raw_qs = payload.get("questions") if isinstance(payload, dict) else None
                if not isinstance(raw_qs, list) or not raw_qs:
                    resp_bytes = json.dumps({"cancelled": True}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(resp_bytes)))
                    self.end_headers()
                    self.wfile.write(resp_bytes)
                    return

                first_q = raw_qs[0] if isinstance(raw_qs[0], dict) else {}
                intent = first_q.get("intent") if isinstance(first_q.get("intent"), dict) else {}
                resp_obj: dict[str, Any]
                if len(raw_qs) == 1 and str(intent.get("kind") or "").lower() == "approval":
                    q_id = str(first_q.get("id") or "approval")
                    q_opts = first_q.get("options") if isinstance(first_q.get("options"), list) else []
                    approve_lbl = str(intent.get("approveLabel") or "").strip()
                    deny_lbl = str(intent.get("denyLabel") or "").strip()
                    dlg_opts: list[dict[str, str]] = []
                    for o in q_opts:
                        if not isinstance(o, dict) or not str(o.get("label") or "").strip():
                            continue
                        olbl = str(o["label"]).strip()
                        low_o = olbl.lower()
                        if (deny_lbl and olbl == deny_lbl) or any(k in low_o for k in ("deny", "reject", "拒绝", "取消")):
                            okind = "deny"
                        elif any(k in low_o for k in ("session", "always", "会话", "始终")):
                            okind = "allow_session"
                        elif (approve_lbl and olbl == approve_lbl) or any(k in low_o for k in ("allow", "approve", "允许", "同意")):
                            okind = "allow"
                        else:
                            okind = "allow"
                        dlg_opts.append({
                            "id": olbl,
                            "label": olbl,
                            "kind": okind,
                            "description": str(o.get("description") or "").strip(),
                        })
                    req = InteractionRequest(
                        request_id=f"dsh_appr_{uuid.uuid4().hex[:8]}",
                        kind="approval",
                        employee_name=employee.name,
                        engine="deepseek",
                        title=str(first_q.get("header") or "请求执行权限").strip(),
                        tool_name="DeepSeek",
                        summary=str(first_q.get("question") or "DeepSeek 请求执行权限").strip(),
                        detail=str(first_q.get("detail") or "").strip(),
                        options=dlg_opts,
                    )
                    ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                    if ans.cancelled or not ans.label:
                        resp_obj = {"cancelled": True}
                    else:
                        resp_obj = {"answers": [{"id": q_id, "selected": [ans.label]}]}
                else:
                    qs_norm = _normalize_ask_user_questions(raw_qs)
                    req = InteractionRequest(
                        request_id=f"dsh_q_{uuid.uuid4().hex[:8]}",
                        kind="question",
                        employee_name=employee.name,
                        engine="deepseek",
                        title="需要你的回答",
                        tool_name="ask_user_question",
                        questions=qs_norm,
                    )
                    ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                    if ans.cancelled or not ans.answers:
                        resp_obj = {"cancelled": True}
                    else:
                        out_answers: list[dict[str, Any]] = []
                        for idx_q, q in enumerate(qs_norm):
                            q_id = str(q.get("id") or f"q_{idx_q}")
                            known_labels = {
                                str(o.get("label") or "").strip()
                                for o in (q.get("options") or [])
                                if isinstance(o, dict) and str(o.get("label") or "").strip()
                            }
                            vals = [str(v).strip() for v in (ans.answers.get(q_id) or []) if str(v).strip()]
                            selected = [v for v in vals if v in known_labels]
                            custom_parts = [v for v in vals if v not in known_labels]
                            item_out: dict[str, Any] = {"id": q_id, "selected": selected}
                            if custom_parts:
                                item_out["custom"] = ", ".join(custom_parts)
                            out_answers.append(item_out)
                        ans_preview = "\n".join(f"• {k}: {v}" for k, v in ans.by_question.items() if v)
                        if ans_preview:
                            _emit_tl_top({"op": "tool_update", "id": "", "status": "done", "output": ans_preview})
                        resp_obj = {"answers": out_answers}

                resp_bytes = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)

            def log_message(self, format: str, *args: object) -> None:
                return

        try:
            hook_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DshBridgeHandler)
            hook_srv.daemon_threads = True
            hook_port = hook_srv.server_address[1]
            hook_url = f"http://127.0.0.1:{hook_port}/hook"
            hook_thread = threading.Thread(target=hook_srv.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
            hook_thread.start()
        except Exception:
            hook_srv = None
            use_dsh_bridge = False

    # Overlay patch re-enables local Harness credentials store, applies selected model/effort,
    # and mounts `tool-ask-user` + our local question bridge when interactive modals are enabled.
    patch_lines = [
        "- id: credentials",
        "  disabled: false",
        "- id: agent-default-model",
        "  config:",
        f"    provider: {json.dumps(def_provider or 'deepseek-official')}",
        f"    model: {json.dumps(model)}",
    ]
    if effort:
        patch_lines.append(f"    reasoningEffort: {json.dumps(effort)}")
    if use_dsh_bridge and hook_url:
        patch_lines.extend([
            "- insert:",
            "    - id: tool-ask-user",
            "      name: '@deepseek-ai/dsh-tool-ask-user'",
            "    - id: aiteam-question-bridge",
            f"      name: {json.dumps(bridge_plugin_path.as_uri())}",
            "      config:",
            f"        hookUrl: {json.dumps(hook_url)}",
            f"        hookToken: {json.dumps(hook_token)}",
        ])
    patch_yaml = "\n".join(patch_lines) + "\n"

    patch_path = ""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".yml", prefix="dsh_patch_", delete=False, encoding="utf-8") as tf:
            tf.write(patch_yaml)
            patch_path = tf.name
    except OSError as exc:
        if hook_srv is not None:
            try:
                hook_srv.shutdown()
                hook_srv.server_close()
            except Exception:
                pass
        return ExecutionResult(text="", error=f"创建 DeepSeek Harness 临时配置失败：{exc}")

    # Build clean subprocess env: strip SOCKS proxy vars that dsh warns about unless HTTP proxy is explicitly set
    run_env: dict[str, str | None] = {}
    for pk in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        cur_val = os.environ.get(pk, "").strip().lower()
        if cur_val.startswith("socks"):
            run_env[pk] = None
    if extra_env:
        for k, v in extra_env.items():
            if k.lower().endswith("_proxy") and (v or "").strip().lower().startswith("socks"):
                continue
            run_env[k] = v
    if not _dsh_has_local_credentials(None) and (cfg.api_key or "").strip():
        run_env["DEEPSEEK_API_KEY"] = cfg.api_key.strip()

    extra_cli_args = _split_extra_args(cfg.extra_args) + _split_extra_args(employee.extra_args)

    def _exec_once(cur_prompt: str, cur_session: str) -> ExecutionResult:
        dsh_approval = "ask" if (use_dsh_bridge and perm != "full_auto") else "never"
        dsh_args = [
            "--profile", "headless",
            "--patch", patch_path,
            "--permission-mode", dsh_perm,
            "--approval-policy", dsh_approval,
            "--json",
        ]
        if cur_session:
            dsh_args.extend(["--session-id", cur_session])
        seen_dirs: set[str] = set()
        for d in extra_dirs:
            try:
                norm_d = str(Path(d).resolve())
            except OSError:
                norm_d = d
            if norm_d and os.path.isdir(norm_d):
                k_d = os.path.normcase(norm_d)
                if k_d not in seen_dirs:
                    seen_dirs.add(k_d)
                    dsh_args.extend(["--add-dir", norm_d])
        dsh_args.extend(extra_cli_args)
        dsh_args.append("-")

        cmd, launch_env = _build_dsh_command(exe, dsh_args)
        eff_env: dict[str, str | None] = dict(run_env)
        eff_env.update(launch_env)

        started_at = time.monotonic()
        found_session = cur_session
        streamed_parts: list[str] = []
        final_text = ""
        error_msg = ""
        active_tools: set[str] = set()
        total_tokens = 0
        cache_read_tokens = 0
        th_seq = [0]
        txt_seq = [0]

        def _emit_tl(ev_obj: dict[str, Any]) -> None:
            if on_timeline is not None:
                on_timeline(ev_obj)

        def _handle_line(line: str) -> None:
            nonlocal found_session, final_text, error_msg, total_tokens, cache_read_tokens
            s = line.strip()
            if not s or not s.startswith("{"):
                return
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                return
            if not isinstance(ev, dict):
                return

            ev_type = ev.get("type")
            sid = ev.get("sessionId")
            if isinstance(sid, str) and sid.strip():
                found_session = sid.strip()

            if ev_type == "thinking":
                t_txt = ev.get("text")
                if isinstance(t_txt, str) and t_txt.strip():
                    th_seq[0] += 1
                    tid = f"dsh_th_{th_seq[0]}"
                    _emit_tl({"op": "thinking_delta", "id": tid, "delta": t_txt})
                    _emit_tl({"op": "thinking_done", "id": tid})
                    on_tool(f"DeepSeek 深度思考（{len(t_txt.strip())} 字）")
            elif ev_type == "tool_call":
                cid = str(ev.get("callId") or f"dsh_t_{len(active_tools) + 1}")
                active_tools.add(cid)
                tname = str(ev.get("tool") or "tool")
                title, detail = format_tool_step(tname, ev.get("input"))
                _emit_tl({"op": "tool_start", "id": cid, "name": tname, "title": title, "detail": detail})
                on_tool(_format_dsh_tool_call(tname, ev.get("input")))
            elif ev_type == "tool_result":
                cid = str(ev.get("callId") or "")
                active_tools.discard(cid)
                if ev.get("status") == "error":
                    err_obj = ev.get("error")
                    err_s = err_obj.get("message", "") if isinstance(err_obj, dict) else str(err_obj or "")
                    _emit_tl({"op": "tool_update", "id": cid, "status": "error", "output": err_s[:1000]})
                    if err_s:
                        on_tool(f"工具返回异常: {err_s[:52]}")
                else:
                    out_obj = ev.get("output") or ev.get("result")
                    out_s = _extract_generic_text(out_obj) if out_obj is not None else ""
                    _emit_tl({"op": "tool_update", "id": cid, "status": "done", "output": out_s[:1000]})
            elif ev_type == "text":
                chunk = ev.get("text")
                if isinstance(chunk, str) and chunk:
                    sep = "\n\n" if (streamed_parts and not streamed_parts[-1].endswith("\n") and not chunk.startswith("\n")) else ""
                    piece = sep + chunk
                    streamed_parts.append(piece)
                    txt_seq[0] += 1
                    _emit_tl({"op": "text_delta", "id": f"dsh_txt_{txt_seq[0]}", "delta": chunk})
                    on_delta(piece)
            elif ev_type == "status":
                phase = ev.get("phase")
                if phase == "step_end" and isinstance(ev.get("usage"), dict):
                    u = ev["usage"]
                    if isinstance(u.get("totalTokens"), (int, float)):
                        total_tokens = int(u["totalTokens"])
                    if isinstance(u.get("cacheReadTokens"), (int, float)):
                        cache_read_tokens = int(u["cacheReadTokens"])
                elif phase == "turn_end" and isinstance(ev.get("reason"), dict):
                    rsn = ev["reason"]
                    if rsn.get("kind") == "error" and isinstance(rsn.get("error"), dict):
                        e_code = str(rsn["error"].get("code") or "")
                        e_msg = str(rsn["error"].get("message") or "")
                        if e_code == "MISSING_CREDENTIAL":
                            error_msg = "DeepSeek Harness 尚未配置凭证，请打开 DeepSeek Harness 应用完成登录或填入 API Key。"
                        elif e_msg:
                            error_msg = f"{e_code}: {e_msg}" if e_code else e_msg
            elif ev_type == "final":
                f_txt = ev.get("text")
                if isinstance(f_txt, str) and f_txt.strip():
                    final_text = f_txt.strip()
                    if not streamed_parts:
                        _emit_tl({"op": "text_delta", "id": "dsh_final", "delta": final_text})
                        on_delta(final_text)
                rsn = ev.get("reason")
                if isinstance(rsn, dict) and rsn.get("kind") == "error" and isinstance(rsn.get("error"), dict):
                    e_code = str(rsn["error"].get("code") or "")
                    e_msg = str(rsn["error"].get("message") or "")
                    if e_code == "MISSING_CREDENTIAL":
                        error_msg = "DeepSeek Harness 尚未配置凭证，请打开 DeepSeek Harness 应用完成登录或填入 API Key。"
                    elif e_msg and not error_msg:
                        error_msg = f"{e_code}: {e_msg}" if e_code else e_msg

        tool_grace = max(timeout, 1800) if timeout > 0 else 0
        rc, stderr_text, timed_out = _run_subprocess_stream(
            cmd,
            cur_prompt,
            cwd,
            timeout,
            cancel_token,
            _handle_line,
            extra_env=eff_env,
            is_tool_active=lambda: bool(active_tools),
            tool_idle_limit=tool_grace,
            is_waiting_interaction=lambda: waiting_interaction[0] > 0,
        )

        elapsed = f"{time.monotonic() - started_at:.1f}s"
        meta_parts = [elapsed, model]
        if effort:
            meta_parts.append(effort)
        if total_tokens > 0:
            meta_parts.append(f"{total_tokens} tok")
        elif cache_read_tokens > 0:
            meta_parts.append(f"cache {cache_read_tokens}")
        meta_str = " · ".join(meta_parts)

        streamed_text = "".join(streamed_parts).strip()
        # `final.text` is lossless (exempt from 8KB per-event truncation), prefer it when complete
        result_text = final_text if (final_text and len(final_text) >= len(streamed_text)) else (streamed_text or final_text)

        if cancel_token.cancelled:
            return ExecutionResult(text=result_text, session_id=found_session, meta=meta_str, stopped=True)
        if timed_out:
            return ExecutionResult(
                text=result_text,
                session_id=found_session,
                meta=meta_str,
                error=f"DeepSeek Harness 超过 {timeout} 秒无输出响应（已保留会话，可直接继续发送）。",
            )
        if error_msg:
            return ExecutionResult(text=result_text, session_id=found_session, meta=meta_str, error=error_msg)
        if rc != 0 and not result_text:
            clean_err = "\n".join(
                ln for ln in (stderr_text or "").splitlines()
                if ln.strip() and "SOCKS proxy" not in ln and not ln.strip().startswith("[llm-deepseek")
            ).strip()
            return ExecutionResult(
                text="",
                session_id=found_session,
                meta=meta_str,
                error=clean_err or f"DeepSeek Harness CLI 退出码 {rc}",
            )
        return ExecutionResult(text=result_text, session_id=found_session, meta=meta_str)

    try:
        active_sid = session_id if (use_resume and session_id) else ""
        res = _exec_once(prompt, active_sid)
        if active_sid and res.error and not res.text and not cancel_token.cancelled:
            # Session resume failed (e.g., unknown session or project directory changed): retry fresh once
            on_tool("DeepSeek 会话无法续接，自动新建会话重试…")
            res = _exec_once(fallback_prompt or prompt, "")
        return res
    finally:
        if hook_srv is not None:
            try:
                hook_srv.shutdown()
                hook_srv.server_close()
            except Exception:
                pass
        if patch_path:
            try:
                os.unlink(patch_path)
            except OSError:
                pass


_ANSI_STRIP_RE = re.compile(
    r"\x1b\[[0-9:;<=>?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P_^X][^\x1b]*\x1b\\|\x1b[()][A-Z0-9]|\x1b[@-Z\\-_]"
)
_CLAUDE_PROMPT_LINE_RE = re.compile(r"^[$❯>](?:\s+(?:Try \".*|Type a message.*))?$")


def _claude_pty_prompt_ready(joined_now: str) -> bool:
    """Return True only when Claude Code's interactive input prompt is genuinely mounted and ready."""
    if not joined_now:
        return False
    tail_now = joined_now[-900:]
    if (
        "Enter y/n" in tail_now
        or "Accessing workspace" in tail_now
        or "Yes, I trust this folder" in tail_now
    ):
        return False
    lines = [ln.strip() for ln in tail_now.replace("\r", "\n").splitlines() if ln.strip()]
    if not lines:
        return False
    for ln in lines[-3:]:
        if _CLAUDE_PROMPT_LINE_RE.match(ln):
            return True
        if 'Try "' in ln or "Type a message" in ln:
            return True
    tail_joined = "\n".join(lines[-4:])
    if "? for shortcuts" in tail_joined and ("❯" in tail_now or "Claude Code" in joined_now):
        return True
    return False


def _normalize_ask_user_questions(raw_questions: object) -> list[dict[str, Any]]:
    """Normalize Claude `AskUserQuestion` / Codex `requestUserInput` question lists for `UserQuestionDialog`."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw_questions, list):
        return out
    for idx, q in enumerate(raw_questions):
        if not isinstance(q, dict):
            continue
        q_text = str(q.get("question") or q.get("prompt") or q.get("title") or "").strip()
        header = str(q.get("header") or "").strip()
        if not q_text and not header:
            continue
        opts_out: list[dict[str, str]] = []
        raw_opts = q.get("options")
        if isinstance(raw_opts, list):
            for o in raw_opts:
                if isinstance(o, dict) and str(o.get("label") or "").strip():
                    opts_out.append({
                        "label": str(o["label"]).strip(),
                        "description": str(o.get("description") or "").strip(),
                    })
                elif isinstance(o, str) and o.strip():
                    opts_out.append({"label": o.strip(), "description": ""})
        out.append({
            "id": str(q.get("id") or f"q_{idx}"),
            "header": header,
            "question": q_text or header,
            "options": opts_out,
            "multi_select": bool(q.get("multiSelect") or q.get("multi_select")),
            "allow_other": bool(q.get("isOther", True)) if "isOther" in q else True,
            "is_secret": bool(q.get("isSecret") or q.get("is_secret")),
        })
    return out


def _find_claude_transcript(work_path: str, sid: str) -> Path | None:
    if not sid:
        return None
    claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    proj_root = claude_home / "projects"
    if not proj_root.is_dir():
        return None
    try:
        encoded = re.sub(r"[^A-Za-z0-9]", "-", str(Path(work_path).resolve()))
        cand = proj_root / encoded / f"{sid}.jsonl"
        if cand.is_file():
            return cand
    except OSError:
        pass
    try:
        fname = f"{sid}.jsonl"
        for sub in proj_root.iterdir():
            if sub.is_dir():
                c = sub / fname
                if c.is_file():
                    return c
    except OSError:
        pass
    return None


def _build_claude_approval_req(
    employee: Employee,
    tool_name: str,
    tool_input: object,
    suggestions: object = None,
) -> InteractionRequest:
    title_step, detail = format_tool_step(tool_name, tool_input)
    opts: list[dict[str, Any]] = [
        {"id": "allow", "label": "允许本次", "kind": "allow", "description": "仅批准这一次工具执行"},
    ]
    if suggestions or tool_name:
        opts.append({
            "id": "allow_session",
            "label": "本会话允许",
            "kind": "allow_session",
            "description": "批准本次并在当前会话中记住权限建议",
        })
    opts.append({"id": "deny", "label": "拒绝", "kind": "deny", "description": "拒绝执行并告知 Claude"})
    return InteractionRequest(
        request_id=f"claude_perm_{uuid.uuid4().hex[:8]}",
        kind="approval",
        employee_name=employee.name,
        engine="claude",
        title="请求执行权限",
        tool_name=tool_name or "tool",
        summary=title_step,
        detail=detail,
        options=opts,
    )


_CLAUDE_DEBUG_FILE_SUPPORT: dict[str, bool] = {}


def _claude_supports_debug_file(exe: str) -> bool:
    """Return True if the resolved `claude` CLI accepts `--debug-file` (cached per executable)."""
    key = os.path.normcase(exe or "")
    cached = _CLAUDE_DEBUG_FILE_SUPPORT.get(key)
    if cached is not None:
        return cached
    ok = False
    try:
        res = subprocess.run(
            _wrap_command(exe, ["--help"]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
        ok = "--debug-file" in (res.stdout or "")
    except Exception:
        ok = False
    _CLAUDE_DEBUG_FILE_SUPPORT[key] = ok
    return ok


def _format_claude_api_error(raw: str) -> str:
    """Extract a concise human-readable error message from Claude debug/hook/JSONL error text."""
    s = (raw or "").strip()
    if not s:
        return ""
    # Unwrap outer JSON-quoted error string (e.g. "\"Error: 502 {\\\"error\\\":...}\\n at ...\"")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            unwrapped = json.loads(s)
            if isinstance(unwrapped, str):
                s = unwrapped.strip()
        except Exception:
            pass
    # Drop JS/Bun stack trace frames before parsing embedded JSON
    s = re.split(r"\r?\n\s*at\s+", s, maxsplit=1)[0].strip()
    j_idx = s.find("{")
    if j_idx >= 0:
        try:
            obj = json.loads(s[j_idx:])
            if isinstance(obj, dict):
                err_obj = obj.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    s = str(err_obj["message"]).strip()
                elif obj.get("message"):
                    s = str(obj["message"]).strip()
        except Exception:
            pass
    s = re.sub(r"^(?:\[engine\]\s*turn ended in error:\s*)+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^(?:(?:API\s+)?Error:\s*)+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*·\s*Retrying in \d+s.*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\.\s*This is a server-side issue,.*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:240]


class _DirectWinPty:
    """Thin wrapper over `winpty.PTY` avoiding `PtyProcess._read_in_thread` blocking deadlock.

    `pywinpty.PtyProcess` spawns a daemon thread blocked in `pty.read(blocking=True)` that retains a
    strong reference to `PTY`, preventing Rust's `Drop` (`ClosePseudoConsole`) from running on exit
    and leaking headless `conhost.exe` processes after every Claude interactive turn.
    """

    def __init__(self, pty_obj: Any) -> None:
        self._pty: Any = pty_obj
        self.pid: int = int(getattr(pty_obj, "pid", 0) or 0)

    @classmethod
    def spawn(
        cls,
        argv: list[str],
        *,
        cwd: str,
        env: dict[str, str],
        dimensions: tuple[int, int] = (40, 140),
    ) -> "_DirectWinPty":
        import winpty  # type: ignore

        command = argv[0]
        resolved = shutil.which(command, path=env.get("PATH", os.defpath)) or command
        rows, cols = dimensions
        pty_obj = winpty.PTY(cols, rows)
        env_str = "\0".join(f"{k}={v}" for k, v in env.items()) + "\0"
        if len(argv) > 1:
            cmdline = " " + subprocess.list2cmdline(argv[1:])
            pty_obj.spawn(resolved, cwd=cwd, env=env_str, cmdline=cmdline)
        else:
            pty_obj.spawn(resolved, cwd=cwd, env=env_str)
        return cls(pty_obj)

    def isalive(self) -> bool:
        p = self._pty
        if p is None:
            return False
        try:
            return bool(p.isalive())
        except Exception:
            return False

    def read_nonblocking(self, size: int = 4096) -> str:
        p = self._pty
        if p is None:
            raise EOFError("PTY closed")
        data = p.read(size, blocking=False)
        return data or ""

    def write(self, text: str) -> int:
        p = self._pty
        if p is None or not self.isalive():
            raise EOFError("PTY closed")
        return int(p.write(text))

    def terminate(self, force: bool = False) -> None:
        if not self.isalive():
            return
        try:
            self.write("\x03")
        except Exception:
            pass
        time.sleep(0.08)
        if force and self.isalive() and self.pid > 0:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(self.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                    timeout=4,
                    check=False,
                )
            except Exception:
                try:
                    os.kill(self.pid, 15)
                except OSError:
                    pass

    def close(self, force: bool = False) -> None:
        if self.isalive():
            self.terminate(force=force)
        self._pty = None


def _run_claude_interactive(
    exe: str,
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    extra_dirs: list[str],
    session_id: str,
    use_resume: bool,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    extra_env: dict[str, str] | None = None,
    fallback_prompt: str = "",
    live_handle: LiveTurnHandle | None = None,
    on_turn_split: Callable[[str, str, str], None] | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult:
    """Run Claude Code in genuine interactive mode (ConPTY + official loopback HTTP hooks + JSONL tailer).

    Interactive mode uses Claude Code's native `cli` entrypoint (higher quota allowance than `-p`)
    while delivering real-time chronological thinking/tool/text output and interactive approval/question modals.
    """
    work_path = _validate_workdir(cwd)
    perm = (employee.permission_mode or cfg.permission_mode or "default").strip()
    model = (employee.model or cfg.default_model).strip()
    effort = (employee.reasoning_effort or "").strip()

    resuming = bool(use_resume and session_id)
    active_sid = session_id if resuming else str(uuid.uuid4())

    state_lock = threading.Lock()
    last_activity = [time.monotonic()]
    waiting_interaction = [0]
    started_at = [time.monotonic()]
    stop_ev = threading.Event()
    turn_ended = [False]
    timed_out = [False]
    trust_denied = [False]
    active_tools: set[str] = set()
    had_tool = [False]
    collected: list[str] = []
    last_stop_message = [""]
    transcript_path_ref: list[Path | None] = [_find_claude_transcript(work_path, active_sid)]
    steer_sent_count = [0]
    steer_consumed_count = [0]
    steer_queue_depth = [0]
    steer_last_sent_at = [0.0]
    post_steer_api_started = [False]
    post_steer_reply_seen = [False]
    saw_initial_prompt_submit = [False]
    saw_initial_turn_activity = [False]
    emitted_submit_notice = [False]
    submit_failed = [False]
    submit_error = [""]
    last_api_req_digest = [""]
    api_retry_count = [0]
    last_api_error = [""]
    seen_error_keys: set[str] = set()
    turn_failed = [False]
    debug_log_file = ""
    debug_log_offset = [0]
    stop_hook_at = [0.0]
    stop_grace_timer: list[threading.Timer | None] = [None]
    hook_token = uuid.uuid4().hex
    seen_assistant_blocks: set[str] = set()
    seen_tool_results: set[str] = set()
    tail_offset = [0]

    def _cancel_stop_grace() -> None:
        with state_lock:
            tm = stop_grace_timer[0]
            stop_grace_timer[0] = None
        if tm is not None:
            try:
                tm.cancel()
            except Exception:
                pass

    def _arm_stop_grace(delay: float = 3.5) -> None:
        def _fire() -> None:
            with state_lock:
                stop_grace_timer[0] = None
                if stop_ev.is_set() or cancel_token.cancelled:
                    return
                turn_ended[0] = True
                stop_hook_at[0] = time.monotonic()
            stop_ev.set()

        with state_lock:
            old = stop_grace_timer[0]
            if old is not None:
                try:
                    old.cancel()
                except Exception:
                    pass
            tm = threading.Timer(delay, _fire)
            tm.daemon = True
            stop_grace_timer[0] = tm
            tm.start()

    # When resuming an existing session, start tailing strictly after historical JSONL bytes
    resume_file_size = 0
    if resuming and transcript_path_ref[0] is not None:
        try:
            tail_offset[0] = transcript_path_ref[0].stat().st_size
            resume_file_size = tail_offset[0]
        except OSError:
            tail_offset[0] = 0
            resume_file_size = 0

    def _emit_tl(ev_obj: dict[str, Any]) -> None:
        if on_timeline is not None:
            on_timeline(ev_obj)

    def _notify_prompt_submitted() -> None:
        should_emit = False
        with state_lock:
            if not emitted_submit_notice[0]:
                emitted_submit_notice[0] = True
                should_emit = True
        if should_emit:
            on_tool("已提交指令，等待 Claude 思考与响应…")

    def _has_initial_submission() -> bool:
        with state_lock:
            return (
                saw_initial_prompt_submit[0]
                or saw_initial_turn_activity[0]
                or turn_ended[0]
                or bool(collected)
                or bool(active_tools)
                or had_tool[0]
                or bool(last_api_error[0])
            )

    def _record_api_error(raw_err: str, *, emit_notice: bool = True, prefix: str = "⚠ Claude 接口异常") -> str:
        err_txt = _format_claude_api_error(raw_err)
        if not err_txt:
            return ""
        norm_key = re.sub(r"^(?:\d{3}\s+)?", "", err_txt).lower()[:72]
        should_emit = False
        with state_lock:
            cur_key = re.sub(r"^(?:\d{3}\s+)?", "", last_api_error[0]).lower()[:72] if last_api_error[0] else ""
            if not last_api_error[0] or norm_key != cur_key or len(err_txt) > len(last_api_error[0]):
                last_api_error[0] = err_txt
            if emit_notice and norm_key not in seen_error_keys:
                seen_error_keys.add(norm_key)
                should_emit = True
        if should_emit:
            on_tool(f"{prefix}：{err_txt[:180]}")
        return err_txt

    def _drain_debug_log() -> None:
        if not debug_log_file:
            return
        dp = Path(debug_log_file)
        if not dp.is_file():
            return
        try:
            sz = dp.stat().st_size
            if sz <= debug_log_offset[0]:
                return
            with dp.open("rb") as fh:
                fh.seek(debug_log_offset[0])
                raw_chunk = fh.read()
        except OSError:
            return
        if not raw_chunk:
            return
        nl_idx = raw_chunk.rfind(b"\n")
        if nl_idx < 0:
            return
        debug_log_offset[0] += nl_idx + 1
        for ln in raw_chunk[: nl_idx + 1].decode("utf-8", errors="replace").splitlines():
            if "[ERROR]" not in ln:
                continue
            body = ln.split("[ERROR]", 1)[1].strip()
            if not body:
                continue
            # Ignore benign startup CA cert / missing-dir / background changelog & telemetry diagnostics
            if (
                body.startswith("CA certs:")
                or body.startswith("Failed to stat directory")
                or "Failed to fetch changelog" in body
                or "telemetry" in body.lower()
                or "growthbook" in body.lower()
            ):
                continue
            if any(
                tok in body
                for tok in (
                    "Error streaming",
                    "API Error",
                    "turn ended in error",
                    "api_error",
                    "ECONNREFUSED",
                    "ETIMEDOUT",
                    "ENOTFOUND",
                    "ECONNRESET",
                    "overloaded",
                    "rate_limit",
                    "authentication_error",
                    "permission_error",
                    "502",
                    "503",
                    "504",
                    "529",
                    "429",
                    "401",
                    "403",
                )
            ):
                _record_api_error(body, emit_notice=True)

    def _drain_transcript() -> None:
        tp = transcript_path_ref[0]
        if tp is None or not tp.is_file():
            found = _find_claude_transcript(work_path, active_sid)
            if found is not None:
                transcript_path_ref[0] = found
                tp = found
            else:
                return
        try:
            sz = tp.stat().st_size
            if sz <= tail_offset[0]:
                return
            with tp.open("rb") as fh:
                fh.seek(tail_offset[0])
                raw_chunk = fh.read()
        except OSError:
            return
        if not raw_chunk:
            return
        # Only advance past complete newline-terminated JSONL records
        nl_idx = raw_chunk.rfind(b"\n")
        if nl_idx < 0:
            return
        tail_offset[0] += nl_idx + 1
        lines = raw_chunk[: nl_idx + 1].decode("utf-8", errors="replace").splitlines()
        for ln in lines:
            s = ln.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            last_activity[0] = time.monotonic()
            if rec.get("isSidechain") or rec.get("isMeta"):
                continue
            rtype = rec.get("type")
            # Track Claude Code's native mid-turn steer queue-operation & post-steer LLM activity
            if rtype == "queue-operation":
                q_content = str(rec.get("content") or "").lstrip()
                # Ignore internal background task notifications so they never skew user steer counters
                if q_content.startswith("<task-notification>"):
                    continue
                op_name = str(rec.get("operation") or "").lower()
                reason = str(rec.get("reason") or "").lower()
                with state_lock:
                    if op_name == "enqueue":
                        steer_queue_depth[0] += 1
                    elif op_name in ("remove", "dequeue"):
                        steer_queue_depth[0] = max(0, steer_queue_depth[0] - 1)
                        if op_name == "dequeue" or reason == "absorbed_mid_turn":
                            if steer_consumed_count[0] < steer_sent_count[0]:
                                steer_consumed_count[0] += 1
                            post_steer_api_started[0] = False
                            post_steer_reply_seen[0] = False
                    elif op_name == "popall":
                        steer_queue_depth[0] = 0
                if op_name in ("enqueue", "dequeue") or (op_name == "remove" and reason == "absorbed_mid_turn"):
                    _cancel_stop_grace()
                continue
            if rtype == "api-request":
                with state_lock:
                    saw_initial_turn_activity[0] = True
                digest = str(rec.get("requestDigest") or "")
                tail_items = rec.get("tail")
                has_base = bool(rec.get("base"))
                is_retry = (has_base and isinstance(tail_items, list) and len(tail_items) == 0) or (
                    bool(digest) and digest == last_api_req_digest[0]
                )
                if is_retry:
                    _drain_debug_log()
                    with state_lock:
                        api_retry_count[0] += 1
                        retry_n = api_retry_count[0]
                        err_brief = last_api_error[0]
                    if err_brief:
                        on_tool(f"⚠ Claude API 重试中（第 {retry_n} 次）：{err_brief[:160]}")
                    else:
                        on_tool(f"⚠ Claude API 请求失败，正在重试（第 {retry_n} 次）…")
                    continue
                _notify_prompt_submitted()
                should_cancel = False
                with state_lock:
                    api_retry_count[0] = 0
                    if digest:
                        last_api_req_digest[0] = digest
                    if (
                        steer_sent_count[0] > 0
                        and steer_consumed_count[0] >= steer_sent_count[0]
                        and steer_queue_depth[0] == 0
                        and (time.monotonic() - steer_last_sent_at[0]) >= 0.05
                    ):
                        post_steer_api_started[0] = True
                        should_cancel = True
                if should_cancel:
                    _cancel_stop_grace()
                continue
            if rtype == "api-request-blob":
                continue
            if rtype == "system" and rec.get("subtype") == "turn_duration":
                with state_lock:
                    failed_no_text = turn_failed[0] and not collected and bool(last_api_error[0])
                    steered_turn_done = (
                        steer_sent_count[0] > 0
                        and steer_consumed_count[0] >= steer_sent_count[0]
                        and steer_queue_depth[0] == 0
                        and (post_steer_reply_seen[0] or post_steer_api_started[0])
                    )
                if failed_no_text or steered_turn_done:
                    _cancel_stop_grace()
                    with state_lock:
                        turn_ended[0] = True
                        stop_hook_at[0] = time.monotonic()
                    stop_ev.set()
                continue
            rec_uid = str(rec.get("uuid") or "")
            msg_obj = rec.get("message")
            if not isinstance(msg_obj, dict):
                continue
            if rtype == "user":
                u_content = msg_obj.get("content")
                if isinstance(u_content, str):
                    u_stripped = u_content.lstrip()
                    if u_stripped and not u_stripped.startswith(("<command-", "<local-command-")):
                        with state_lock:
                            saw_initial_turn_activity[0] = True
            content = msg_obj.get("content")
            if not isinstance(content, list):
                continue
            if rtype == "assistant":
                rec_model = str(msg_obj.get("model") or "")
                is_api_err = bool(rec.get("isApiErrorMessage"))
                if is_api_err:
                    err_parts = [
                        str(b.get("text") or "").strip()
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
                    ]
                    if err_parts:
                        _record_api_error(" ".join(err_parts), emit_notice=True, prefix="⚠ Claude 接口报错")
                    with state_lock:
                        saw_initial_turn_activity[0] = True
                        turn_failed[0] = True
                    continue
                if rec_model == "<synthetic>":
                    # Claude Code writes synthetic repair records (e.g. "No response requested.")
                    # when resuming a session whose prior turn was interrupted before an assistant reply.
                    continue
                with state_lock:
                    saw_initial_turn_activity[0] = True
                    api_retry_count[0] = 0
                    if (
                        steer_sent_count[0] > 0
                        and steer_consumed_count[0] >= steer_sent_count[0]
                        and (time.monotonic() - steer_last_sent_at[0]) >= 0.05
                    ):
                        post_steer_reply_seen[0] = True
                for bi, blk in enumerate(content):
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    bkey = f"{rec_uid}:{bi}:{btype}"
                    if bkey in seen_assistant_blocks:
                        continue
                    seen_assistant_blocks.add(bkey)
                    if btype == "thinking":
                        th_txt = str(blk.get("thinking") or "").strip()
                        if th_txt:
                            tid = f"cc_th_{rec_uid or bi}"
                            _emit_tl({"op": "thinking_delta", "id": tid, "delta": th_txt})
                            _emit_tl({"op": "thinking_done", "id": tid})
                            on_tool(f"Claude 思考（{len(th_txt)} 字）")
                    elif btype == "tool_use":
                        tid = str(blk.get("id") or f"cc_tool_{rec_uid}_{bi}")
                        tname = str(blk.get("name") or "tool")
                        title, detail = format_tool_step(tname, blk.get("input"))
                        with state_lock:
                            active_tools.add(tid)
                            had_tool[0] = True
                        _emit_tl({"op": "tool_start", "id": tid, "name": tname, "title": title, "detail": detail})
                        on_tool(title)
                    elif btype == "text":
                        txt_s = str(blk.get("text") or "")
                        if txt_s:
                            with state_lock:
                                sep = "\n\n" if (collected and not collected[-1].endswith("\n") and not txt_s.startswith("\n")) else ""
                                piece = sep + txt_s
                                collected.append(piece)
                            _emit_tl({"op": "text_delta", "id": f"cc_txt_{rec_uid}_{bi}", "delta": txt_s})
                            on_delta(piece)
            elif rtype == "user":
                for blk in content:
                    if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                        continue
                    tid = str(blk.get("tool_use_id") or "")
                    if not tid or tid in seen_tool_results:
                        continue
                    seen_tool_results.add(tid)
                    with state_lock:
                        active_tools.discard(tid)
                    is_err = bool(blk.get("is_error"))
                    out_txt = _extract_generic_text(blk.get("content"))
                    _emit_tl({
                        "op": "tool_update",
                        "id": tid,
                        "status": "error" if is_err else "done",
                        "output": out_txt[:1000],
                    })

    class _HookHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if (qs.get("t") or [""])[0] != hook_token:
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
            try:
                payload = json.loads(raw_body)
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}

            last_activity[0] = time.monotonic()
            tp_raw = payload.get("transcript_path")
            if isinstance(tp_raw, str) and tp_raw.strip():
                p_cand = Path(tp_raw.strip())
                if transcript_path_ref[0] is None:
                    transcript_path_ref[0] = p_cand

            ev_name = str(payload.get("hook_event_name") or "")
            resp_obj: dict[str, Any] = {}

            if ev_name == "UserPromptSubmit":
                first_submit = False
                with state_lock:
                    if not saw_initial_prompt_submit[0]:
                        saw_initial_prompt_submit[0] = True
                        first_submit = True
                    else:
                        if steer_consumed_count[0] < steer_sent_count[0]:
                            steer_consumed_count[0] += 1
                        post_steer_api_started[0] = False
                        post_steer_reply_seen[0] = False
                if first_submit:
                    _notify_prompt_submitted()
                _cancel_stop_grace()

            elif ev_name == "PreToolUse":
                _cancel_stop_grace()
                _drain_transcript()
                tname = str(payload.get("tool_name") or "tool")
                tinp = payload.get("tool_input")
                tid = str(payload.get("tool_use_id") or f"cc_hook_{uuid.uuid4().hex[:6]}")
                title, detail = format_tool_step(tname, tinp)
                with state_lock:
                    active_tools.add(tid)
                    had_tool[0] = True
                    if (
                        steer_sent_count[0] > 0
                        and steer_consumed_count[0] >= steer_sent_count[0]
                        and (time.monotonic() - steer_last_sent_at[0]) >= 0.05
                    ):
                        post_steer_reply_seen[0] = True
                _emit_tl({"op": "tool_start", "id": tid, "name": tname, "title": title, "detail": detail})
                on_tool(title)
                if tname == "AskUserQuestion" and isinstance(tinp, dict):
                    qs_norm = _normalize_ask_user_questions(tinp.get("questions"))
                    if qs_norm:
                        req = InteractionRequest(
                            request_id=f"claude_q_{uuid.uuid4().hex[:8]}",
                            kind="question",
                            employee_name=employee.name,
                            engine="claude",
                            title="需要你的回答",
                            tool_name="AskUserQuestion",
                            questions=qs_norm,
                        )
                        ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                        if not ans.cancelled and ans.by_question:
                            updated = dict(tinp)
                            updated["answers"] = dict(ans.by_question)
                            resp_obj = {
                                "hookSpecificOutput": {
                                    "hookEventName": "PreToolUse",
                                    "permissionDecision": "allow",
                                    "updatedInput": updated,
                                }
                            }
                            ans_preview = "\n".join(f"• {k}: {v}" for k, v in ans.by_question.items() if v)
                            _emit_tl({"op": "tool_update", "id": tid, "status": "done", "output": ans_preview})
                        else:
                            resp_obj = {
                                "hookSpecificOutput": {
                                    "hookEventName": "PreToolUse",
                                    "permissionDecision": "deny",
                                    "permissionDecisionReason": "用户取消了问题回答",
                                }
                            }
                            _emit_tl({"op": "tool_update", "id": tid, "status": "denied", "output": "用户取消回答"})

            elif ev_name == "PermissionRequest":
                _cancel_stop_grace()
                _drain_transcript()
                tname = str(payload.get("tool_name") or "tool")
                tinp = payload.get("tool_input")
                tid = str(payload.get("tool_use_id") or "")
                suggestions = payload.get("permission_suggestions")
                if perm == "full_auto":
                    resp_obj = {
                        "hookSpecificOutput": {
                            "hookEventName": "PermissionRequest",
                            "decision": {"behavior": "allow"},
                        }
                    }
                else:
                    req = _build_claude_approval_req(employee, tname, tinp, suggestions=suggestions)
                    ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                    if not ans.cancelled and ans.kind in ("allow", "allow_session"):
                        dec: dict[str, Any] = {"behavior": "allow"}
                        if ans.kind == "allow_session" and isinstance(suggestions, list) and suggestions:
                            dec["updatedPermissions"] = suggestions
                        resp_obj = {
                            "hookSpecificOutput": {
                                "hookEventName": "PermissionRequest",
                                "decision": dec,
                            }
                        }
                    else:
                        if tid:
                            _emit_tl({"op": "tool_update", "id": tid, "status": "denied", "output": "用户拒绝执行"})
                        resp_obj = {
                            "hookSpecificOutput": {
                                "hookEventName": "PermissionRequest",
                                "decision": {"behavior": "deny", "message": "用户拒绝了本次操作"},
                            }
                        }

            elif ev_name in ("PostToolUse", "PostToolUseFailure"):
                _cancel_stop_grace()
                tid = str(payload.get("tool_use_id") or "")
                with state_lock:
                    active_tools.discard(tid)
                is_fail = ev_name == "PostToolUseFailure"
                raw_out = payload.get("error") if is_fail else payload.get("tool_response")
                out_s = _extract_generic_text(raw_out) if raw_out is not None else ""
                _emit_tl({
                    "op": "tool_update",
                    "id": tid,
                    "status": "error" if is_fail else "done",
                    "output": out_s[:1000],
                })
                _drain_transcript()

            elif ev_name == "Stop":
                raw_stop_msg = payload.get("last_assistant_message")
                if (
                    isinstance(raw_stop_msg, str)
                    and raw_stop_msg.strip()
                    and raw_stop_msg.strip() != "No response requested."
                ):
                    with state_lock:
                        last_stop_message[0] = raw_stop_msg
                _drain_transcript()
                with state_lock:
                    unaccounted = steer_sent_count[0] > steer_consumed_count[0]
                    queued_left = steer_queue_depth[0] > 0
                    steer_unanswered = (
                        steer_sent_count[0] > 0
                        and not (post_steer_reply_seen[0] or post_steer_api_started[0])
                    )
                    need_grace = unaccounted or queued_left or steer_unanswered
                if need_grace:
                    # A late steer may be queued to launch a follow-up turn right after this Stop;
                    # arm a short grace timer so Turn 2 cancels it cleanly, while absorbed/idle stops NEVER hang!
                    _arm_stop_grace(4.5)
                else:
                    _cancel_stop_grace()
                    with state_lock:
                        turn_ended[0] = True
                        stop_hook_at[0] = time.monotonic()
                    stop_ev.set()

            elif ev_name == "StopFailure":
                _drain_debug_log()
                raw_err = str(
                    payload.get("last_assistant_message")
                    or payload.get("error_details")
                    or payload.get("message")
                    or payload.get("error")
                    or ""
                ).strip()
                if raw_err:
                    _record_api_error(raw_err, emit_notice=True, prefix="⚠ Claude 接口报错")
                else:
                    with state_lock:
                        if not last_api_error[0]:
                            last_api_error[0] = "Claude Code 请求失败（StopFailure）"
                _drain_transcript()
                _cancel_stop_grace()
                with state_lock:
                    turn_failed[0] = True
                    turn_ended[0] = True
                    stop_hook_at[0] = time.monotonic()
                stop_ev.set()

            body_bytes = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)
            except Exception:
                pass

        def log_message(self, *_args: Any) -> None:
            pass

    class _HookServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _HookServer(("127.0.0.1", 0), _HookHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    hook_url = f"http://127.0.0.1:{port}/hook?t={hook_token}"
    hooks_cfg = {
        "hooks": {
            "UserPromptSubmit": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
            "PermissionRequest": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 600}]}],
            "PreToolUse": [
                {"matcher": "AskUserQuestion", "hooks": [{"type": "http", "url": hook_url, "timeout": 600}]},
                {"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]},
            ],
            "PostToolUse": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
            "PostToolUseFailure": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
            "Stop": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
            "StopFailure": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
        }
    }

    settings_file = ""
    proc_ref: list[Any] = [None]
    pty_buf: list[str] = []
    pty_buf_lock = threading.Lock()
    pty_last_rx = [0.0]
    stop_bg = threading.Event()
    trust_handled = [False]
    t_pty: threading.Thread | None = None

    if resuming and resume_file_size >= 20 * 1024 * 1024:
        on_tool(f"正在加载 Claude 历史会话（{resume_file_size / (1024 * 1024):.0f} MB）…")

    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json", prefix="cc_hooks_", delete=False, encoding="utf-8") as tf:
            json.dump(hooks_cfg, tf, ensure_ascii=False)
            settings_file = tf.name

        args: list[str] = ["--ax-screen-reader", "--settings", settings_file]
        if _claude_supports_debug_file(exe):
            try:
                with tempfile.NamedTemporaryFile("w", suffix=".log", prefix="cc_dbg_", delete=False, encoding="utf-8") as df:
                    debug_log_file = df.name
                args.extend(["--debug", "api", "--debug-file", debug_log_file])
            except OSError:
                debug_log_file = ""
        if resuming:
            args.extend(["--resume", active_sid])
        else:
            args.extend(["--session-id", active_sid])
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["--effort", effort])
        if perm == "full_auto":
            args.append("--dangerously-skip-permissions")
        elif perm == "accept_edit":
            args.extend(["--permission-mode", "acceptEdits"])
        elif perm == "plan":
            args.extend(["--permission-mode", "plan"])
        else:
            args.extend(["--permission-mode", "manual"])
        for d in extra_dirs:
            if d and os.path.isdir(d):
                args.extend(["--add-dir", d])
        args.extend(_split_extra_args(cfg.extra_args))
        args.extend(_split_extra_args(employee.extra_args))

        cmd = _wrap_command(exe, args)
        env = os.environ.copy()
        if extra_env:
            for k, v in extra_env.items():
                if v is not None:
                    env[k] = v
        env["TERM"] = "xterm-256color"
        env["PYTHONIOENCODING"] = "utf-8"
        no_px_parts = [x.strip() for x in (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",") if x.strip()]
        for host in ("127.0.0.1", "localhost", "::1"):
            if host not in no_px_parts:
                no_px_parts.append(host)
        env["NO_PROXY"] = ",".join(no_px_parts)
        env["no_proxy"] = env["NO_PROXY"]

        proc_ref[0] = _DirectWinPty.spawn(cmd, cwd=work_path, env=env, dimensions=(40, 140))

        def _kill_pty() -> None:
            p_cur = proc_ref[0]
            if p_cur is not None:
                try:
                    if p_cur.isalive():
                        p_cur.write("\x03")
                except Exception:
                    pass
                try:
                    p_cur.close(force=True)
                except Exception:
                    try:
                        if p_cur.isalive():
                            p_cur.terminate(force=True)
                    except Exception:
                        pass
            stop_ev.set()

        cancel_token.register_closer(_kill_pty)

        def _write_bracketed_paste(text: str) -> bool:
            p_cur = proc_ref[0]
            if p_cur is None or not p_cur.isalive():
                return False
            clean = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x1b[201~", "")
            try:
                p_cur.write("\x1b[200~")
                chunk_sz = 2048
                for i in range(0, len(clean), chunk_sz):
                    if not p_cur.isalive() or cancel_token.cancelled:
                        return False
                    p_cur.write(clean[i : i + chunk_sz])
                    if i + chunk_sz < len(clean):
                        time.sleep(0.01)
                p_cur.write("\x1b[201~")
                settle_s = 0.28 if (len(clean) > 1500 or "\n" in clean) else 0.18
                time.sleep(settle_s)
                p_cur.write("\r")
                last_activity[0] = time.monotonic()
                return True
            except Exception:
                return False

        def _handle_trust_prompt() -> None:
            req = InteractionRequest(
                request_id=f"claude_trust_{uuid.uuid4().hex[:8]}",
                kind="approval",
                employee_name=employee.name,
                engine="claude",
                title="工作目录信任确认",
                tool_name="Workspace Trust",
                summary=f"Claude Code 请求信任并访问当前项目目录：\n{work_path}",
                detail="这是 Claude Code 交互模式首次进入该目录时的安全确认。同意后 Claude Code 会记住该目录的信任状态。",
                options=[
                    {"id": "allow", "label": "信任此目录", "kind": "allow", "description": "允许 Claude Code 在此目录运行并记住"},
                    {"id": "deny", "label": "拒绝", "kind": "deny", "description": "拒绝信任并取消本次调用"},
                ],
            )
            ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
            p_cur = proc_ref[0]
            if not ans.cancelled and ans.kind in ("allow", "allow_session"):
                try:
                    if p_cur is not None and p_cur.isalive():
                        p_cur.write("y\r")
                except Exception:
                    pass
            else:
                trust_denied[0] = True
                try:
                    if p_cur is not None and p_cur.isalive():
                        p_cur.write("n\r")
                except Exception:
                    pass
                stop_ev.set()

        def _pty_reader() -> None:
            while not stop_bg.is_set():
                p_cur = proc_ref[0]
                if p_cur is None or not p_cur.isalive():
                    break
                try:
                    data = p_cur.read_nonblocking(4096)
                except EOFError:
                    break
                except Exception:
                    break
                if not data:
                    stop_bg.wait(0.02)
                    continue
                now_mono = time.monotonic()
                last_activity[0] = now_mono
                clean = _ANSI_STRIP_RE.sub("", data)
                with pty_buf_lock:
                    if clean:
                        pty_last_rx[0] = now_mono
                    pty_buf.append(clean)
                    if len(pty_buf) > 200:
                        joined_tmp = "".join(pty_buf)[-12000:]
                        pty_buf[:] = [joined_tmp]
                    tail_txt = "".join(pty_buf)[-1200:]
                if not trust_handled[0] and (
                    "Yes, I trust this folder" in tail_txt
                    or "Accessing workspace:" in tail_txt
                    or "Enter y/n:" in tail_txt
                ):
                    trust_handled[0] = True
                    threading.Thread(target=_handle_trust_prompt, daemon=True).start()
                # Backup PTY error/retry detection when --debug-file is unavailable
                for pty_ln in clean.splitlines():
                    ps = pty_ln.strip().lstrip("$❯> ").strip()
                    if not ps:
                        continue
                    if "API Error:" in ps:
                        _record_api_error(ps[ps.find("API Error:") :], emit_notice=True, prefix="⚠ Claude 接口报错")
                    elif "Retrying in " in ps and "attempt " in ps:
                        _record_api_error(ps, emit_notice=True, prefix="⚠ Claude API 重试中")
            stop_ev.set()

        def _tailer_loop() -> None:
            while not stop_bg.wait(0.14):
                _drain_debug_log()
                _drain_transcript()

        idle_limit = 0 if timeout <= 0 else max(15, int(timeout))
        tool_grace = 0 if timeout <= 0 else max(timeout * 4, 1800)

        def _watchdog() -> None:
            if idle_limit <= 0:
                return
            while not stop_bg.wait(1.0):
                if cancel_token.cancelled or stop_ev.is_set():
                    return
                if waiting_interaction[0] > 0:
                    last_activity[0] = time.monotonic()
                    continue
                with state_lock:
                    busy = bool(active_tools) or had_tool[0]
                lim = tool_grace if busy else idle_limit
                if time.monotonic() - last_activity[0] >= lim:
                    timed_out[0] = True
                    _kill_pty()
                    return

        t_pty = threading.Thread(target=_pty_reader, daemon=True)
        t_tail = threading.Thread(target=_tailer_loop, daemon=True)
        t_watch = threading.Thread(target=_watchdog, daemon=True)
        t_pty.start()
        t_tail.start()
        t_watch.start()

        # Wait for Claude interactive prompt to genuinely mount (longer grace for large --resume transcripts)
        if resuming and resume_file_size >= 50 * 1024 * 1024:
            ready_wait = 60.0
        elif resuming:
            ready_wait = 45.0
        else:
            ready_wait = 25.0
        prompt_ready = False
        ready_deadline = time.monotonic() + ready_wait
        while time.monotonic() < ready_deadline:
            p_cur = proc_ref[0]
            if cancel_token.cancelled or trust_denied[0] or p_cur is None or not p_cur.isalive():
                break
            if waiting_interaction[0] > 0:
                ready_deadline = time.monotonic() + 20.0
                time.sleep(0.2)
                continue
            with pty_buf_lock:
                joined_now = "".join(pty_buf)
                rx_at = pty_last_rx[0]
            if _claude_pty_prompt_ready(joined_now) and (rx_at <= 0.0 or (time.monotonic() - rx_at) >= 0.25):
                prompt_ready = True
                break
            time.sleep(0.15)

        if cancel_token.cancelled:
            return ExecutionResult(text="", session_id=active_sid if resuming else "", stopped=True)
        if trust_denied[0]:
            return ExecutionResult(
                text="",
                session_id=active_sid if resuming else "",
                error="已拒绝 Claude Code 信任该工作目录，本次调用已取消。",
            )
        p_cur = proc_ref[0]
        if p_cur is None or not p_cur.isalive():
            with pty_buf_lock:
                err_tail = "".join(pty_buf).strip()[-500:]
            if resuming:
                return _run_claude_interactive(
                    exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                    timeout, cancel_token, on_delta, on_tool,
                    extra_env=extra_env, live_handle=live_handle,
                    on_turn_split=on_turn_split, on_timeline=on_timeline,
                    on_interaction=on_interaction,
                )
            return ExecutionResult(text="", error=f"Claude Code 交互模式启动失败：{err_tail or '进程提前退出'}")

        if not prompt_ready:
            with pty_buf_lock:
                joined_after_wait = "".join(pty_buf)
            if "Claude Code" not in joined_after_wait and "[Screen Reader Mode" not in joined_after_wait:
                return ExecutionResult(
                    text="",
                    session_id=active_sid if resuming else "",
                    error=f"Claude Code 交互终端启动超时（{int(ready_wait)}s 未就绪），请重试。",
                )

        time.sleep(0.20)
        if not _write_bracketed_paste(prompt):
            return ExecutionResult(text="", error="向 Claude Code 交互终端发送提示词失败。")

        if live_handle is not None:
            def _do_pty_steer(steer_txt: str, _imgs: list[str]) -> bool:
                p_now = proc_ref[0]
                if cancel_token.cancelled or stop_ev.is_set() or p_now is None or not p_now.isalive():
                    return False
                _cancel_stop_grace()
                _drain_transcript()
                with state_lock:
                    steer_sent_count[0] += 1
                    steer_last_sent_at[0] = time.monotonic()
                    post_steer_api_started[0] = False
                    post_steer_reply_seen[0] = False
                ok = _write_bracketed_paste(steer_txt)
                if not ok:
                    with state_lock:
                        steer_sent_count[0] = max(0, steer_sent_count[0] - 1)
                    return False
                # Split the assistant bubble RIGHT NOW (matching Codex turn/steer), so Turn 1 stays above
                # the user's live-steer message and Claude's steered reply streams directly below it!
                if on_turn_split is not None:
                    with state_lock:
                        prev_txt = "".join(collected).strip() or last_stop_message[0].strip()
                        collected.clear()
                        last_stop_message[0] = ""
                        elapsed_s = f"{time.monotonic() - started_at[0]:.1f}s · 交互模式"
                        started_at[0] = time.monotonic()
                    on_turn_split(prev_txt, active_sid, elapsed_s)
                snippet = " ".join(steer_txt.splitlines()).strip()[:48]
                on_tool(f"⚡ 已向 Claude 交互会话插入指令: {snippet}")
                return True

            live_handle.attach(_do_pty_steer, mode_label="claude_interactive")

        # Wait for Stop hook (or process exit / cancellation), verifying initial prompt submission so
        # swallowed pastes / dropped Enter keys never hang silently forever.
        prompt_sent_at = time.monotonic()
        enter_retried = False
        repaste_retried = False
        while not stop_ev.wait(0.2):
            if cancel_token.cancelled:
                break
            p_now = proc_ref[0]
            if p_now is None or not p_now.isalive():
                break
            if waiting_interaction[0] > 0:
                prompt_sent_at = time.monotonic()
                continue
            if not _has_initial_submission():
                since_sent = time.monotonic() - prompt_sent_at
                if not enter_retried and since_sent >= 3.5:
                    enter_retried = True
                    try:
                        p_now.write("\r")
                    except Exception:
                        pass
                elif not repaste_retried and since_sent >= 8.5:
                    repaste_retried = True
                    with pty_buf_lock:
                        joined_retry = "".join(pty_buf)
                    recent_pty = joined_retry[-400:]
                    if "[Pasted text" in recent_pty:
                        try:
                            p_now.write("\r")
                        except Exception:
                            pass
                    elif _claude_pty_prompt_ready(joined_retry):
                        _write_bracketed_paste(prompt)
                elif since_sent >= 18.0:
                    with state_lock:
                        submit_failed[0] = True
                        submit_error[0] = (
                            "Claude Code 交互终端未确认接收指令（可能仍在加载超大会话或粘贴未被提交），"
                            "已中止等待；请重试。"
                        )
                    break

        # Brief drain so final JSONL assistant records flushed ~200ms after Stop are captured cleanly
        if turn_ended[0] and not cancel_token.cancelled:
            prev_off = tail_offset[0]
            stable_ticks = 0
            for _ in range(7):
                _drain_transcript()
                with state_lock:
                    stop_fb_now = last_stop_message[0].strip()
                    col_now = "".join(collected).strip()
                if stop_fb_now and stop_fb_now in col_now:
                    break
                if tail_offset[0] == prev_off:
                    stable_ticks += 1
                    if stable_ticks >= 2 and (time.monotonic() - stop_hook_at[0]) >= 0.30:
                        break
                else:
                    prev_off = tail_offset[0]
                    stable_ticks = 0
                time.sleep(0.08)

        # Graceful /exit so Claude finishes writing session state cleanly
        p_exit = proc_ref[0]
        if p_exit is not None and p_exit.isalive() and not cancel_token.cancelled and not submit_failed[0]:
            try:
                p_exit.write("/exit\r")
                t_end = time.monotonic() + 2.0
                while p_exit.isalive() and time.monotonic() < t_end:
                    time.sleep(0.1)
            except Exception:
                pass
        p_exit = None
    finally:
        _cancel_stop_grace()
        stop_bg.set()
        if live_handle is not None:
            live_handle.detach()
        if t_pty is not None and t_pty.is_alive():
            try:
                t_pty.join(timeout=0.5)
            except Exception:
                pass
        p_cur = proc_ref[0]
        proc_ref[0] = None
        if p_cur is not None:
            try:
                cancel_token.unregister_closer(_kill_pty)
            except Exception:
                pass
            try:
                p_cur.close(force=True)
            except Exception:
                try:
                    if p_cur.isalive():
                        p_cur.terminate(force=True)
                except Exception:
                    pass
            p_cur = None
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        _drain_debug_log()
        if settings_file:
            try:
                os.unlink(settings_file)
            except OSError:
                pass
        if debug_log_file:
            try:
                os.unlink(debug_log_file)
            except OSError:
                pass

    elapsed = f"{time.monotonic() - started_at[0]:.1f}s · 交互模式"
    with state_lock:
        final_text = "".join(collected).strip()
        stop_fb = last_stop_message[0].strip()
        busy_flag = bool(active_tools) or had_tool[0]
        api_err = last_api_error[0].strip()

    if not final_text and stop_fb and stop_fb != "No response requested.":
        final_text = stop_fb
        _emit_tl({"op": "text_delta", "id": "cc_stop_fb", "delta": final_text})
        on_delta(final_text)

    if cancel_token.cancelled:
        return ExecutionResult(
            text=final_text,
            session_id=active_sid,
            meta=elapsed,
            error=api_err if not final_text else "",
            stopped=True,
        )
    if submit_failed[0] and not final_text:
        return ExecutionResult(
            text="",
            session_id=active_sid if resuming else "",
            meta=elapsed,
            error=submit_error[0] or "Claude Code 交互终端未确认接收指令，请重试。",
        )
    if timed_out[0]:
        lim_shown = tool_grace if busy_flag else idle_limit
        extra_err = f"；最近接口报错：{api_err}" if api_err else ""
        return ExecutionResult(
            text=final_text,
            session_id=active_sid,
            meta=elapsed,
            error=f"Claude Code 交互模式无新输出超时（连续 {lim_shown}s 无进展{extra_err}；可在「设置 → 超时(秒)」设为 0 取消限时）",
        )
    if not final_text and api_err:
        return ExecutionResult(
            text="",
            session_id=active_sid,
            meta=elapsed,
            error=f"Claude Code 接口请求失败：{api_err}",
        )
    if not final_text and not turn_ended[0]:
        if resuming:
            return _run_claude_interactive(
                exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool,
                extra_env=extra_env, live_handle=live_handle,
                on_turn_split=on_turn_split, on_timeline=on_timeline,
                on_interaction=on_interaction,
            )
        with pty_buf_lock:
            tail_err = "".join(pty_buf).strip()[-480:]
        return ExecutionResult(
            text="",
            session_id=active_sid if resuming else "",
            meta=elapsed,
            error=f"Claude Code 交互会话未返回结果：{tail_err or '进程已退出'}",
        )
    return ExecutionResult(text=final_text, session_id=active_sid, meta=elapsed)


def _run_claude(
    exe: str,
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    extra_dirs: list[str],
    session_id: str,
    use_resume: bool,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    extra_env: dict[str, str] | None = None,
    fallback_prompt: str = "",
    live_handle: LiveTurnHandle | None = None,
    use_stream_input: bool = True,
    on_turn_split: Callable[[str, str, str], None] | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult:
    perm = (employee.permission_mode or cfg.permission_mode or "default").strip()
    use_stdio_perm = bool(use_stream_input and on_interaction is not None)
    args = [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
    ]
    if use_stream_input:
        args.extend(["--input-format", "stream-json", "--replay-user-messages"])
    if use_stdio_perm:
        args.extend(["--permission-prompt-tool", "stdio"])

    model = (employee.model or cfg.default_model).strip()
    if model:
        args.extend(["--model", model])

    effort = (employee.reasoning_effort or "").strip()
    if effort:
        args.extend(["--effort", effort])

    if perm == "accept_edit":
        args.extend(["--permission-mode", "acceptEdits"])
    elif perm == "plan":
        args.extend(["--permission-mode", "plan"])
    elif perm == "full_auto":
        if use_stdio_perm:
            args.extend(["--permission-mode", "manual"])
        else:
            args.append("--dangerously-skip-permissions")
    else:
        args.extend(["--permission-mode", "manual"])

    for d in extra_dirs:
        if d and os.path.isdir(d):
            args.extend(["--add-dir", d])

    if use_resume and session_id:
        args.extend(["--resume", session_id])

    args.extend(_split_extra_args(cfg.extra_args))
    args.extend(_split_extra_args(employee.extra_args))

    cmd = _wrap_command(exe, args)
    collected: list[str] = []
    streamed_any = False
    new_session = session_id
    meta_parts: list[str] = []
    result_fallback = ""
    error_lines: list[str] = []
    active_tools: set[str] = set()
    had_tool = [False]
    need_turn_sep = [False]
    saw_initial_user = [False]
    waiting_interaction = [0]
    last_activity_ref = [time.monotonic()]
    started_at = time.monotonic()
    block_types: dict[int, tuple[str, str]] = {}
    tool_json_bufs: dict[int, list[str]] = {}
    tool_names_by_idx: dict[int, str] = {}
    txt_seq = [0]

    def _emit_tl(ev_obj: dict[str, Any]) -> None:
        if on_timeline is not None:
            on_timeline(ev_obj)

    def _handle_control_request(ev: dict[str, Any], ctrl: _BiStreamCtrl | None) -> None:
        req_id = str(ev.get("request_id") or "")
        inner = ev.get("request") if isinstance(ev.get("request"), dict) else {}
        subtype = str(inner.get("subtype") or "")
        if not req_id or ctrl is None:
            return
        if subtype == "can_use_tool":
            tname = str(inner.get("tool_name") or "tool")
            tinp = inner.get("input") if isinstance(inner.get("input"), dict) else {}
            suggestions = inner.get("permission_suggestions")
            if tname == "AskUserQuestion":
                qs_norm = _normalize_ask_user_questions(tinp.get("questions"))
                req = InteractionRequest(
                    request_id=req_id,
                    kind="question",
                    employee_name=employee.name,
                    engine="claude",
                    title="需要你的回答",
                    tool_name="AskUserQuestion",
                    questions=qs_norm,
                )
                ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity_ref)
                if not ans.cancelled and ans.by_question:
                    updated = dict(tinp)
                    updated["answers"] = dict(ans.by_question)
                    resp_payload = {"behavior": "allow", "updatedInput": updated}
                else:
                    resp_payload = {"behavior": "deny", "message": "用户取消了问题回答"}
            elif perm == "full_auto":
                resp_payload = {"behavior": "allow", "updatedInput": tinp}
            else:
                req = _build_claude_approval_req(employee, tname, tinp, suggestions=suggestions)
                ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity_ref)
                if not ans.cancelled and ans.kind in ("allow", "allow_session"):
                    resp_payload = {"behavior": "allow", "updatedInput": tinp}
                    if ans.kind == "allow_session" and isinstance(suggestions, list) and suggestions:
                        resp_payload["updatedPermissions"] = suggestions
                else:
                    resp_payload = {"behavior": "deny", "message": "用户拒绝了本次操作"}
            ctrl.write_line(json.dumps({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": resp_payload},
            }, ensure_ascii=False))
        else:
            ctrl.write_line(json.dumps({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {}},
            }, ensure_ascii=False))

    def _is_replayed_user_text(ev_dict: dict) -> bool:
        if ev_dict.get("parent_tool_use_id") is not None:
            return False
        msg_obj = ev_dict.get("message")
        if not isinstance(msg_obj, dict):
            return False
        content = msg_obj.get("content")
        if isinstance(content, str) and content.strip():
            return True
        if isinstance(content, list) and content:
            has_text = any(isinstance(b, dict) and b.get("type") == "text" and b.get("text") for b in content)
            has_tool_res = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
            return has_text and not has_tool_res
        return False

    def _fmt_claude_user(txt: str, _imgs: list[str]) -> str:
        return json.dumps(
            {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": txt}]}},
            ensure_ascii=False,
        )

    def _on_steer_sent(txt: str) -> None:
        snippet = " ".join(txt.splitlines()).strip()[:48]
        on_tool(f"⚡ 已向 Claude 实时插入指令: {snippet}")
        if collected:
            need_turn_sep[0] = True

    def handle_line(line: str, ctrl: _BiStreamCtrl | None = None) -> None:
        nonlocal streamed_any, new_session, result_fallback
        if ctrl is not None:
            ctrl.cancel_scheduled_close()
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            collected.append(line + "\n")
            _emit_tl({"op": "text_delta", "id": "cc_plain", "delta": line + "\n"})
            on_delta(line + "\n")
            streamed_any = True
            return

        if not isinstance(ev, dict):
            return
        if isinstance(ev.get("session_id"), str) and ev["session_id"]:
            new_session = ev["session_id"]

        ev_type = ev.get("type", "")
        if ev_type == "control_request":
            threading.Thread(target=_handle_control_request, args=(ev, ctrl), daemon=True).start()
            return
        if ev_type == "user":
            # Tool result or replayed user/steered message
            active_tools.clear()
            msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            content_u = msg_obj.get("content") if isinstance(msg_obj.get("content"), list) else []
            for blk in content_u:
                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                    tid = str(blk.get("tool_use_id") or "")
                    is_err = bool(blk.get("is_error"))
                    out_s = _extract_generic_text(blk.get("content"))
                    _emit_tl({
                        "op": "tool_update",
                        "id": tid,
                        "status": "error" if is_err else "done",
                        "output": out_s[:1000],
                    })
            if _is_replayed_user_text(ev):
                if not saw_initial_user[0]:
                    saw_initial_user[0] = True
                elif ctrl is not None and ctrl.pending_steers > 0:
                    ctrl.pending_steers -= 1
                    turn_txt = "".join(collected).strip() or result_fallback.strip()
                    elapsed_s = f"{time.monotonic() - started_at:.1f}s"
                    turn_meta = " · ".join(meta_parts) if meta_parts else elapsed_s
                    if on_turn_split is not None:
                        collected.clear()
                        result_fallback = ""
                        meta_parts.clear()
                        need_turn_sep[0] = False
                        on_turn_split(turn_txt, new_session, turn_meta)
                    streamed_any = False
            return
        if ev_type == "stream_event":
            inner = ev.get("event") or {}
            itype = inner.get("type", "")
            b_idx = int(inner.get("index", 0) or 0)
            if itype == "content_block_start":
                cb = inner.get("content_block") or {}
                btype = str(cb.get("type") or "")
                if btype == "thinking":
                    tid = f"cc_th_{b_idx}_{len(block_types)}"
                    block_types[b_idx] = ("thinking", tid)
                elif btype == "tool_use" and cb.get("name"):
                    tid = str(cb.get("id") or f"cc_t_{b_idx}")
                    tname = str(cb["name"])
                    block_types[b_idx] = ("tool_use", tid)
                    tool_names_by_idx[b_idx] = tname
                    tool_json_bufs[b_idx] = []
                    active_tools.add(tid)
                    had_tool[0] = True
                    _emit_tl({"op": "tool_start", "id": tid, "name": tname, "title": tname, "detail": ""})
                    on_tool(f"调用工具: {tname}")
                elif btype == "text":
                    txt_seq[0] += 1
                    block_types[b_idx] = ("text", f"cc_txt_{txt_seq[0]}")
            elif itype == "content_block_delta":
                delta = inner.get("delta") or {}
                dtype = delta.get("type")
                if dtype == "text_delta" and delta.get("text"):
                    chunk = str(delta["text"])
                    if need_turn_sep[0]:
                        need_turn_sep[0] = False
                        chunk = "\n\n" + chunk
                    collected.append(chunk)
                    seg_id = block_types.get(b_idx, ("text", "cc_txt"))[1]
                    _emit_tl({"op": "text_delta", "id": seg_id, "delta": chunk})
                    on_delta(chunk)
                    streamed_any = True
                elif dtype == "thinking_delta" and delta.get("thinking"):
                    seg_id = block_types.get(b_idx, ("thinking", f"cc_th_{b_idx}"))[1]
                    _emit_tl({"op": "thinking_delta", "id": seg_id, "delta": str(delta["thinking"])})
                    on_tool("深度思考中…")
                elif dtype == "input_json_delta" and delta.get("partial_json"):
                    tool_json_bufs.setdefault(b_idx, []).append(str(delta["partial_json"]))
            elif itype == "content_block_stop":
                binfo = block_types.pop(b_idx, None)
                if binfo is not None:
                    if binfo[0] == "thinking":
                        _emit_tl({"op": "thinking_done", "id": binfo[1]})
                    elif binfo[0] == "tool_use":
                        raw_j = "".join(tool_json_bufs.pop(b_idx, []))
                        tname = tool_names_by_idx.pop(b_idx, "tool")
                        parsed_in: object = {}
                        if raw_j.strip():
                            try:
                                parsed_in = json.loads(raw_j)
                            except Exception:
                                parsed_in = raw_j
                        title, detail = format_tool_step(tname, parsed_in)
                        _emit_tl({"op": "tool_update", "id": binfo[1], "title": title, "detail": detail})
                        on_tool(title)
        elif ev_type == "assistant":
            msg = ev.get("message") or {}
            if msg.get("model") == "<synthetic>" and not ev.get("isApiErrorMessage"):
                return
            content = msg.get("content") or []
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use" and block.get("name"):
                        tid = str(block.get("id") or block["name"])
                        tname = str(block["name"])
                        title, detail = format_tool_step(tname, block.get("input"))
                        active_tools.add(tid)
                        had_tool[0] = True
                        _emit_tl({"op": "tool_start", "id": tid, "name": tname, "title": title, "detail": detail})
                        on_tool(title)
                    elif btype == "text" and block.get("text") and not streamed_any:
                        chunk = str(block["text"])
                        if need_turn_sep[0]:
                            need_turn_sep[0] = False
                            chunk = "\n\n" + chunk
                        collected.append(chunk)
                        _emit_tl({"op": "text_delta", "id": "cc_asst", "delta": chunk})
                        on_delta(chunk)
                        streamed_any = True
        elif ev_type == "result":
            active_tools.clear()
            if ev.get("is_error"):
                err_txt = str(ev.get("result") or ev.get("error") or "Claude 执行出错")
                error_lines.append(err_txt)
            elif isinstance(ev.get("result"), str) and ev["result"] and ev["result"].strip() != "No response requested.":
                result_fallback = ev["result"]
            dur = ev.get("duration_ms")
            if isinstance(dur, (int, float)) and dur > 0:
                meta_parts.append(f"{dur / 1000:.1f}s")
            cost = ev.get("total_cost_usd")
            if isinstance(cost, (int, float)) and cost > 0:
                meta_parts.append(f"${cost:.4f}")
            if ctrl is not None:
                if ctrl.pending_steers > 0:
                    ctrl.pending_steers -= 1
                    turn_txt = "".join(collected).strip() or result_fallback.strip()
                    turn_meta = " · ".join(meta_parts)
                    if on_turn_split is not None:
                        collected.clear()
                        result_fallback = ""
                        meta_parts.clear()
                        need_turn_sep[0] = False
                        on_turn_split(turn_txt, new_session, turn_meta)
                    streamed_any = False
                    had_tool[0] = False
                    ctrl.schedule_close_if_idle(4.5)
                else:
                    ctrl.close_stdin()

    tool_grace = 0 if timeout <= 0 else max(timeout * 4, 1800)
    pre_lines = (
        [json.dumps({"type": "control_request", "request_id": "init_1", "request": {"subtype": "initialize"}})]
        if use_stdio_perm
        else None
    )
    if use_stream_input:
        code, stderr_text, timed_out = _run_bidirectional_stream(
            cmd,
            _fmt_claude_user(prompt, []),
            cwd,
            timeout,
            cancel_token,
            handle_line,
            extra_env=extra_env,
            is_tool_active=lambda: bool(active_tools) or had_tool[0],
            tool_idle_limit=tool_grace,
            is_waiting_interaction=lambda: waiting_interaction[0] > 0,
            live_handle=live_handle,
            steer_formatter=_fmt_claude_user,
            on_steer_sent=_on_steer_sent,
            mode_label="claude_stream",
            pre_initial_lines=pre_lines,
        )
    else:
        code, stderr_text, timed_out = _run_subprocess_stream(
            cmd,
            prompt,
            cwd,
            timeout,
            cancel_token,
            lambda ln: handle_line(ln, None),
            extra_env=extra_env,
            is_tool_active=lambda: bool(active_tools) or had_tool[0],
            tool_idle_limit=tool_grace,
            is_waiting_interaction=lambda: waiting_interaction[0] > 0,
        )

    if cancel_token.cancelled:
        return ExecutionResult(text="".join(collected), session_id=new_session, stopped=True)
    if timed_out:
        lim_shown = tool_grace if (bool(active_tools) or had_tool[0]) else timeout
        return ExecutionResult(
            text="".join(collected),
            session_id=new_session,
            error=f"Claude Code 无新输出超时（连续 {lim_shown}s 无进展；可在「设置 → 超时(秒)」设为 0 取消限时）",
        )

    final_text = "".join(collected).strip()
    if not final_text and result_fallback:
        final_text = result_fallback.strip()
        _emit_tl({"op": "text_delta", "id": "cc_res_fb", "delta": final_text})
        on_delta(final_text)

    if code != 0 or error_lines:
        if use_stream_input and not final_text and not new_session:
            return _run_claude(
                exe, employee, cfg, prompt, cwd, extra_dirs, session_id, use_resume,
                timeout, cancel_token, on_delta, on_tool,
                extra_env=extra_env, fallback_prompt=fallback_prompt,
                live_handle=live_handle, use_stream_input=False,
                on_timeline=on_timeline, on_interaction=on_interaction,
            )
        if use_resume and session_id and not final_text:
            return _run_claude(
                exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool,
                extra_env=extra_env, live_handle=live_handle, use_stream_input=use_stream_input,
                on_timeline=on_timeline, on_interaction=on_interaction,
            )
        err = "\n".join(error_lines) or stderr_text or f"Claude Code 退出码 {code}"
        return ExecutionResult(text=final_text, session_id=new_session, meta=" · ".join(meta_parts), error=err)

    return ExecutionResult(text=final_text, session_id=new_session, meta=" · ".join(meta_parts))


def _codex_retry_notice(event: dict, message: str) -> bool:
    for key in ("willRetry", "will_retry"):
        if key in event:
            return event[key] is True
    # Older exec --json versions only expose the CLI's numbered retry message.
    return bool(re.match(r"^Reconnecting\s*(?:\.{3}|…)\s*\d+\s*/\s*\d+\b", message.strip(), re.I))


def _run_codex_app_server(
    exe: str,
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    extra_dirs: list[str],
    session_id: str,
    use_resume: bool,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    extra_env: dict[str, str] | None = None,
    fallback_prompt: str = "",
    image_paths: list[str] | None = None,
    live_handle: LiveTurnHandle | None = None,
    on_turn_split: Callable[[str, str, str], None] | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult | None:
    """Run Codex via `codex app-server --stdio` JSON-RPC 2.0 for native `turn/steer` live steering & token deltas.

    Returns `None` only when `app-server` cannot start/initialize (caller falls back cleanly to `codex exec`).
    """
    model = (employee.model or cfg.default_model).strip()
    effort = (employee.reasoning_effort or "").strip()
    valid_imgs = [p for p in (image_paths or []) if p and os.path.isfile(p)][:4]
    perm = (employee.permission_mode or cfg.permission_mode or "full_auto").strip()
    work_path = _validate_workdir(cwd)

    args = ["app-server", "--stdio", "--enable", "default_mode_request_user_input"]
    if effort:
        args.extend(["-c", f'model_reasoning_effort="{effort}"'])
    cmd = _wrap_command(exe, args)

    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=work_path,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None

    cancel_token.register_process(proc)
    io_lock = threading.Lock()
    req_seq = [0]
    pending_rpcs: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
    last_activity = [time.monotonic()]
    stderr_chunks: list[str] = []
    started_at = time.monotonic()

    thread_id_ref = [session_id if (use_resume and session_id) else ""]
    turn_id_ref = [""]
    turn_done = threading.Event()
    turn_status = [""]
    errors: list[str] = []
    item_texts: dict[str, str] = {}
    flushed_item_texts: dict[str, str] = {}
    active_items: set[str] = set()
    item_meta_cache: dict[str, dict[str, Any]] = {}
    waiting_interaction = [0]
    async_question_ids: set[str] = set()
    async_followup_inflight = [0]
    turn_params_template: dict[str, Any] = {}
    is_image_task = [bool(valid_imgs) or bool(_IMAGEGEN_HINT_RE.search(prompt or ""))]
    timed_out = [False]
    stdin_closed = [False]

    def _emit_tl(ev_obj: dict[str, Any]) -> None:
        if on_timeline is not None:
            on_timeline(ev_obj)

    def _send_raw(obj: dict[str, Any]) -> bool:
        with io_lock:
            if stdin_closed[0] or proc.poll() is not None or proc.stdin is None:
                return False
            try:
                proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
                last_activity[0] = time.monotonic()
                return True
            except Exception:
                return False

    def _close_stdin() -> None:
        with io_lock:
            if stdin_closed[0]:
                return
            stdin_closed[0] = True
            if live_handle is not None:
                live_handle.detach()
            s = proc.stdin
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def _rpc_call(method: str, params: dict[str, Any], wait_sec: float = 15.0) -> tuple[bool, dict[str, Any]]:
        with io_lock:
            req_seq[0] += 1
            rid = req_seq[0]
            ev = threading.Event()
            box: dict[str, Any] = {}
            pending_rpcs[rid] = (ev, box)
        if not _send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}):
            with io_lock:
                pending_rpcs.pop(rid, None)
            return False, {"error": {"message": "stdin closed"}}
        if not ev.wait(wait_sec):
            with io_lock:
                pending_rpcs.pop(rid, None)
            return False, {"error": {"message": f"{method} timed out"}}
        return ("error" not in box), box

    def _read_stderr() -> None:
        assert proc.stderr is not None
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                if not chunk:
                    break
                stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
        except Exception:
            pass

    def _handle_server_request(rid: Any, method: str, params: dict[str, Any]) -> None:
        if method == "item/commandExecution/requestApproval":
            if perm == "full_auto":
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": "acceptForSession"}})
                return
            cmd_txt = str(params.get("command") or "").strip()
            req_cwd = str(params.get("cwd") or work_path).strip()
            reason = str(params.get("reason") or "").strip()
            req_kind = str(params.get("kind") or "command").strip()
            amendment = params.get("proposedExecpolicyAmendment")
            det_lines = []
            if cmd_txt:
                det_lines.append(f"命令:\n{cmd_txt}")
            if req_cwd:
                det_lines.append(f"目录: {req_cwd}")
            if reason:
                det_lines.append(f"原因: {reason}")
            opts: list[dict[str, Any]] = [
                {"id": "accept", "label": "允许本次", "kind": "allow", "description": "仅执行本次命令"},
            ]
            if req_kind != "humanCommand":
                if isinstance(amendment, list) and amendment:
                    opts.append({
                        "id": "accept_policy",
                        "label": "允许并记住规则",
                        "kind": "allow_session",
                        "description": "允许执行并保存命令白名单规则：" + " ".join(str(x) for x in amendment),
                    })
                else:
                    opts.append({
                        "id": "acceptForSession",
                        "label": "本会话允许",
                        "kind": "allow_session",
                        "description": "本会话内同类命令不再重复确认",
                    })
            opts.extend([
                {"id": "decline", "label": "拒绝", "kind": "deny", "description": "拒绝本次命令但允许 Codex 继续思考"},
                {"id": "cancel", "label": "拒绝并中止", "kind": "cancel", "description": "拒绝并立即中断本轮任务"},
            ])
            req = InteractionRequest(
                request_id=f"codex_cmd_{rid}",
                kind="approval",
                employee_name=employee.name,
                engine="codex",
                title="命令执行审批",
                tool_name="Shell",
                summary=f"执行命令: {(cmd_txt.splitlines()[0] if cmd_txt else '未知命令')[:80]}",
                detail="\n\n".join(det_lines),
                options=opts,
            )
            ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
            if ans.cancelled or ans.option_id == "decline":
                dec: Any = "decline"
            elif ans.option_id == "cancel":
                dec = "cancel"
            elif ans.option_id == "accept_policy" and isinstance(amendment, list) and amendment:
                dec = {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": [str(x) for x in amendment]}}
            elif ans.option_id == "acceptForSession":
                dec = "acceptForSession"
            else:
                dec = "accept"
            iid = str(params.get("itemId") or "")
            if dec in ("decline", "cancel") and iid:
                _emit_tl({"op": "tool_update", "id": iid, "status": "denied", "output": "用户拒绝执行"})
            _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": dec}})

        elif method == "item/fileChange/requestApproval":
            if perm in ("full_auto", "accept_edit"):
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": "acceptForSession"}})
                return
            iid = str(params.get("itemId") or "")
            cached = item_meta_cache.get(iid) or {}
            changes = cached.get("changes") if isinstance(cached.get("changes"), list) else []
            file_lines: list[str] = []
            for ch in changes[:20]:
                if isinstance(ch, dict):
                    p = str(ch.get("path") or ch.get("file") or "")
                    k = str(ch.get("kind") or "")
                    if p:
                        file_lines.append(f"{k}: {p}" if k else p)
            reason = str(params.get("reason") or "").strip()
            grant_root = str(params.get("grantRoot") or "").strip()
            det_parts = []
            if file_lines:
                det_parts.append("涉及文件:\n" + "\n".join(file_lines))
            if grant_root:
                det_parts.append(f"申请写权限根目录: {grant_root}")
            if reason:
                det_parts.append(f"原因: {reason}")
            req = InteractionRequest(
                request_id=f"codex_fc_{rid}",
                kind="approval",
                employee_name=employee.name,
                engine="codex",
                title="文件修改审批",
                tool_name="FileChange",
                summary=f"应用工作区文件改动（共 {len(file_lines)} 个文件）" if file_lines else "应用工作区文件改动",
                detail="\n\n".join(det_parts),
                options=[
                    {"id": "accept", "label": "允许本次", "kind": "allow", "description": "应用本次文件修改"},
                    {"id": "acceptForSession", "label": "本会话允许", "kind": "allow_session", "description": "本会话后续修改自动放行"},
                    {"id": "decline", "label": "拒绝", "kind": "deny", "description": "拒绝修改但允许继续对话"},
                    {"id": "cancel", "label": "拒绝并中止", "kind": "cancel", "description": "拒绝修改并中止本轮"},
                ],
            )
            ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
            dec = "decline" if ans.cancelled else (ans.option_id or "decline")
            if dec in ("decline", "cancel") and iid:
                _emit_tl({"op": "tool_update", "id": iid, "status": "denied", "output": "用户拒绝修改"})
            _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": dec}})

        elif method in ("execCommandApproval", "applyPatchApproval"):
            if perm == "full_auto" or (method == "applyPatchApproval" and perm == "accept_edit"):
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": "approved_for_session"}})
                return
            is_cmd = method == "execCommandApproval"
            cmd_val = params.get("command")
            cmd_txt = " ".join(str(x) for x in cmd_val) if isinstance(cmd_val, list) else str(cmd_val or "")
            reason = str(params.get("reason") or "").strip()
            files_map = params.get("fileChanges") if isinstance(params.get("fileChanges"), dict) else {}
            det_parts = []
            if cmd_txt:
                det_parts.append(f"命令:\n{cmd_txt}")
            if files_map:
                det_parts.append("涉及文件:\n" + "\n".join(str(k) for k in list(files_map.keys())[:20]))
            if reason:
                det_parts.append(f"原因: {reason}")
            req = InteractionRequest(
                request_id=f"codex_leg_{rid}",
                kind="approval",
                employee_name=employee.name,
                engine="codex",
                title="命令执行审批" if is_cmd else "补丁修改审批",
                tool_name="Shell" if is_cmd else "ApplyPatch",
                summary=(f"执行命令: {cmd_txt[:76]}" if is_cmd and cmd_txt else "应用工作区文件补丁"),
                detail="\n\n".join(det_parts),
                options=[
                    {"id": "approved", "label": "允许本次", "kind": "allow", "description": ""},
                    {"id": "approved_for_session", "label": "本会话允许", "kind": "allow_session", "description": ""},
                    {"id": "denied", "label": "拒绝", "kind": "deny", "description": ""},
                    {"id": "abort", "label": "拒绝并中止", "kind": "cancel", "description": ""},
                ],
            )
            ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
            if ans.cancelled or ans.option_id == "denied":
                dec_leg: Any = {"denied": {"rejection": "用户拒绝了本次操作"}}
            elif ans.option_id == "abort":
                dec_leg = "abort"
            elif ans.option_id == "approved_for_session":
                dec_leg = "approved_for_session"
            else:
                dec_leg = "approved"
            _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": dec_leg}})

        elif method == "item/permissions/requestApproval":
            requested_perms = params.get("permissions") if isinstance(params.get("permissions"), dict) else {}
            if perm == "full_auto":
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"permissions": requested_perms, "scope": "session"}})
                return
            reason = str(params.get("reason") or "").strip()
            det = json.dumps(requested_perms, ensure_ascii=False, indent=2)[:1600]
            if reason:
                det = f"原因: {reason}\n\n{det}"
            req = InteractionRequest(
                request_id=f"codex_perm_{rid}",
                kind="approval",
                employee_name=employee.name,
                engine="codex",
                title="附加权限申请",
                tool_name="Permissions",
                summary="Codex 请求扩展文件系统或网络访问权限",
                detail=det,
                options=[
                    {"id": "turn", "label": "仅本轮允许", "kind": "allow", "description": "仅在本轮内授予所请求的权限"},
                    {"id": "session", "label": "本会话允许", "kind": "allow_session", "description": "在本会话内持续授予"},
                    {"id": "deny", "label": "拒绝", "kind": "deny", "description": "不授予附加权限"},
                ],
            )
            ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
            if not ans.cancelled and ans.option_id in ("turn", "session"):
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"permissions": requested_perms, "scope": ans.option_id}})
            else:
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"permissions": {}, "scope": "turn"}})

        elif method == "item/tool/requestUserInput":
            qs_norm = _normalize_ask_user_questions(params.get("questions"))
            q_iid = str(params.get("itemId") or f"codex_q_{rid}")
            q_first = (qs_norm[0].get("question") or "询问用户") if qs_norm else "询问用户"
            _emit_tl({
                "op": "tool_start",
                "id": q_iid,
                "name": "request_user_input",
                "title": f"询问用户  {q_first[:56]}",
                "detail": "\n".join(str(q.get("question") or "") for q in qs_norm if q.get("question")),
            })
            req = InteractionRequest(
                request_id=f"codex_q_{rid}",
                kind="question",
                employee_name=employee.name,
                engine="codex",
                title="需要你的回答",
                tool_name="UserInput",
                questions=qs_norm,
            )
            ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
            if not ans.cancelled and ans.answers:
                out_answers = {qid: {"answers": list(vals)} for qid, vals in ans.answers.items()}
                ans_preview = "\n".join(f"• {k}: {v}" for k, v in ans.by_question.items() if v)
                _emit_tl({"op": "tool_update", "id": q_iid, "status": "done", "output": ans_preview})
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"answers": out_answers}})
            else:
                _emit_tl({"op": "tool_update", "id": q_iid, "status": "denied", "output": "用户取消回答"})
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"answers": {}}})

        elif method == "mcpServer/elicitation/request":
            mode = str(params.get("mode") or "form")
            srv_name = str(params.get("serverName") or "MCP")
            msg_txt = str(params.get("message") or f"{srv_name} 请求确认或补充信息").strip()
            if mode == "url":
                url_str = str(params.get("url") or "").strip()
                req = InteractionRequest(
                    request_id=f"codex_el_{rid}",
                    kind="approval",
                    employee_name=employee.name,
                    engine="codex",
                    title=f"{srv_name} 授权确认",
                    tool_name=srv_name,
                    summary=msg_txt,
                    detail=url_str,
                    options=[
                        {"id": "accept", "label": "同意", "kind": "allow", "description": ""},
                        {"id": "decline", "label": "拒绝", "kind": "deny", "description": ""},
                        {"id": "cancel", "label": "取消", "kind": "cancel", "description": ""},
                    ],
                )
                ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                act = "cancel" if ans.cancelled else (ans.option_id if ans.option_id in ("accept", "decline", "cancel") else "decline")
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"action": act}})
            else:
                schema = params.get("requestedSchema") if isinstance(params.get("requestedSchema"), dict) else {}
                props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
                qs_form: list[dict[str, Any]] = []
                for fname, fdef in props.items():
                    if not isinstance(fdef, dict):
                        continue
                    ftype = str(fdef.get("type") or "string")
                    ftitle = str(fdef.get("title") or fname)
                    fdesc = str(fdef.get("description") or "")
                    opts_f: list[dict[str, str]] = []
                    if ftype == "boolean":
                        opts_f = [{"label": "true", "description": "是"}, {"label": "false", "description": "否"}]
                    elif isinstance(fdef.get("enum"), list):
                        names = fdef.get("enumNames") if isinstance(fdef.get("enumNames"), list) else []
                        for idx_e, ev_v in enumerate(fdef["enum"]):
                            d_e = str(names[idx_e]) if idx_e < len(names) else ""
                            opts_f.append({"label": str(ev_v), "description": d_e})
                    elif isinstance(fdef.get("oneOf"), list):
                        for o1 in fdef["oneOf"]:
                            if isinstance(o1, dict) and o1.get("const") is not None:
                                opts_f.append({"label": str(o1["const"]), "description": str(o1.get("title") or "")})
                    qs_form.append({
                        "id": str(fname),
                        "header": f"{srv_name} · {ftitle}",
                        "question": fdesc or ftitle,
                        "options": opts_f,
                        "multi_select": ftype == "array",
                        "allow_other": not bool(opts_f),
                    })
                if not qs_form:
                    qs_form.append({"id": "value", "header": srv_name, "question": msg_txt, "options": [], "allow_other": True})
                req = InteractionRequest(
                    request_id=f"codex_el_{rid}",
                    kind="question",
                    employee_name=employee.name,
                    engine="codex",
                    title=f"{srv_name} 信息填写",
                    tool_name=srv_name,
                    questions=qs_form,
                )
                ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                if ans.cancelled or not ans.answers:
                    _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"action": "decline", "content": None}})
                else:
                    content_out: dict[str, Any] = {}
                    for fname, vals in ans.answers.items():
                        fdef = props.get(fname) if isinstance(props.get(fname), dict) else {}
                        ftype = str(fdef.get("type") or "string")
                        if ftype == "array":
                            content_out[fname] = list(vals)
                        elif ftype == "boolean":
                            content_out[fname] = (vals[0].lower() in ("true", "1", "yes", "是")) if vals else False
                        elif ftype in ("integer", "number") and vals:
                            try:
                                content_out[fname] = int(vals[0]) if ftype == "integer" else float(vals[0])
                            except ValueError:
                                content_out[fname] = vals[0]
                        elif vals:
                            content_out[fname] = vals[0]
                    _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"action": "accept", "content": content_out}})
        else:
            _send_raw({
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            })

    def _handle_notification(method: str, params: dict[str, Any]) -> None:
        if method == "thread/started":
            th = params.get("thread") or {}
            if isinstance(th, dict) and th.get("id"):
                thread_id_ref[0] = str(th["id"])
        elif method == "turn/started":
            tn = params.get("turn") or {}
            if isinstance(tn, dict) and tn.get("id"):
                turn_id_ref[0] = str(tn["id"])
            on_tool("Codex 思考与规划中…")
        elif method == "turn/completed":
            tn = params.get("turn") or {}
            if isinstance(tn, dict):
                turn_status[0] = str(tn.get("status") or "completed")
                err = tn.get("error")
                if isinstance(err, dict) and err.get("message"):
                    errors.append(str(err["message"]))
                elif err:
                    errors.append(str(err))
            _emit_tl({"op": "thinking_done", "id": ""})
            turn_id_ref[0] = ""
            turn_done.set()
        elif method == "error":
            err = params.get("error") or params
            msg = err.get("message") if isinstance(err, dict) else str(err)
            if _codex_retry_notice(params, str(msg or "")):
                on_tool(f"Codex 正在重连 · {msg}" if msg else "Codex 正在重连…")
            elif msg:
                errors.append(str(msg))
        elif method == "item/agentMessage/delta":
            iid = str(params.get("itemId") or params.get("item_id") or "msg_0")
            if iid in async_question_ids:
                return
            delta = str(params.get("delta") or "")
            if delta:
                emit_chunk = ""
                with io_lock:
                    if iid in flushed_item_texts:
                        return
                    prev = item_texts.get(iid, "")
                    need_sep = (prev == "") and any(v for k, v in item_texts.items() if k != iid)
                    item_texts[iid] = prev + delta
                    emit_chunk = ("\n\n" + delta) if need_sep else delta
                if emit_chunk:
                    _emit_tl({"op": "text_delta", "id": iid, "delta": delta})
                    on_delta(emit_chunk)
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            iid = str(params.get("itemId") or params.get("item_id") or "reason_0")
            delta = str(params.get("delta") or "")
            if delta:
                _emit_tl({"op": "thinking_delta", "id": iid, "delta": delta})
            on_tool("Codex 推理中…")
        elif method in ("item/started", "item/completed"):
            item = params.get("item")
            if not isinstance(item, dict):
                return
            itype = str(item.get("type") or "")
            iid = str(item.get("id") or f"item_{len(item_texts)}")
            item_meta_cache[iid] = item
            is_start = method == "item/started"
            if is_start:
                active_items.add(iid)
            else:
                active_items.discard(iid)
            if itype in ("agentMessage", "agent_message"):
                raw_async_qs = item.get("questions")
                is_async_q = (
                    str(item.get("delivery") or "").strip().lower() == "async"
                    and isinstance(raw_async_qs, list)
                    and bool(raw_async_qs)
                )
                if is_async_q and on_interaction is not None:
                    if iid not in async_question_ids:
                        async_question_ids.add(iid)
                        qs_copy = list(raw_async_qs)
                        with io_lock:
                            async_followup_inflight[0] += 1

                        def _run_async_user_input(q_iid: str = iid, raw_qs: list[Any] = qs_copy) -> None:
                            try:
                                qs_norm = _normalize_ask_user_questions(raw_qs)
                                if not qs_norm:
                                    return
                                q_first = (qs_norm[0].get("question") or "询问用户") if qs_norm else "询问用户"
                                _emit_tl({
                                    "op": "tool_start",
                                    "id": q_iid,
                                    "name": "request_user_input",
                                    "title": f"询问用户  {q_first[:56]}",
                                    "detail": "\n".join(str(q.get("question") or "") for q in qs_norm if q.get("question")),
                                })
                                on_tool(f"询问用户: {q_first[:48]}")
                                req = InteractionRequest(
                                    request_id=f"codex_aq_{uuid.uuid4().hex[:8]}",
                                    kind="question",
                                    employee_name=employee.name,
                                    engine="codex",
                                    title="需要你的回答",
                                    tool_name="request_user_input_async",
                                    questions=qs_norm,
                                )
                                ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                                if cancel_token.cancelled:
                                    return
                                tid = thread_id_ref[0]
                                if not tid:
                                    return

                                if ans.cancelled or (not ans.by_question and not ans.answers):
                                    _emit_tl({"op": "tool_update", "id": q_iid, "status": "denied", "output": "用户取消回答"})
                                    cur_turn = turn_id_ref[0]
                                    if cur_turn and not turn_done.is_set():
                                        _rpc_call(
                                            "turn/steer",
                                            {
                                                "threadId": tid,
                                                "expectedTurnId": cur_turn,
                                                "input": [{"type": "text", "text": "用户取消了本次问题回答，请无需继续等待。"}],
                                            },
                                            wait_sec=5.0,
                                        )
                                    return

                                ans_lines = [f"- {k}: {v}" for k, v in ans.by_question.items() if v]
                                if not ans_lines:
                                    ans_lines = [f"- {k}: {', '.join(v)}" for k, v in ans.answers.items() if v]
                                ans_preview = "\n".join(ans_lines)
                                _emit_tl({"op": "tool_update", "id": q_iid, "status": "done", "output": ans_preview})
                                reply_txt = "以下是用户在弹窗中提交的回答，请据此继续处理：\n" + ans_preview

                                # Prefer live turn/steer while Codex is still sleeping/running in the current turn
                                steered = False
                                cur_turn = turn_id_ref[0]
                                if cur_turn and not turn_done.is_set():
                                    s_ok, _s_resp = _rpc_call(
                                        "turn/steer",
                                        {
                                            "threadId": tid,
                                            "expectedTurnId": cur_turn,
                                            "input": [{"type": "text", "text": reply_txt}],
                                        },
                                        wait_sec=5.0,
                                    )
                                    steered = bool(s_ok)

                                # If the async turn already finished before user submitted, seamlessly start a follow-up turn on the same live thread!
                                if not steered and not cancel_token.cancelled:
                                    next_tp = dict(turn_params_template)
                                    next_tp["threadId"] = tid
                                    next_tp["input"] = [{"type": "text", "text": reply_txt}]
                                    turn_status[0] = ""
                                    turn_done.clear()
                                    f_ok, f_resp = _rpc_call("turn/start", next_tp, wait_sec=15.0)
                                    if f_ok:
                                        tn_o = (f_resp.get("result") or {}).get("turn") or {}
                                        if isinstance(tn_o, dict) and tn_o.get("id"):
                                            turn_id_ref[0] = str(tn_o["id"])
                                    else:
                                        err_m = str(((f_resp.get("error") or {}).get("message")) or "异步回答续轮失败")
                                        errors.append(err_m)
                                        turn_done.set()
                            finally:
                                with io_lock:
                                    async_followup_inflight[0] = max(0, async_followup_inflight[0] - 1)

                        threading.Thread(target=_run_async_user_input, daemon=True).start()
                    return

                txt = str(item.get("text") or "")
                emit_chunk = ""
                with io_lock:
                    if iid in flushed_item_texts:
                        return
                    prev = item_texts.get(iid, "")
                    if iid not in item_texts:
                        item_texts[iid] = ""
                    if txt:
                        if not prev:
                            need_sep = any(v for k, v in item_texts.items() if k != iid)
                            emit_chunk = ("\n\n" + txt) if need_sep else txt
                            item_texts[iid] = txt
                        elif len(txt) > len(prev) and txt.startswith(prev):
                            emit_chunk = txt[len(prev):]
                            item_texts[iid] = txt
                if emit_chunk:
                    _emit_tl({"op": "text_delta", "id": iid, "delta": emit_chunk.lstrip("\n") if not prev else emit_chunk})
                    on_delta(emit_chunk)
            elif itype == "reasoning":
                if not is_start:
                    # Emit summary/content fallback if deltas weren't streamed
                    sum_list = item.get("summary") if isinstance(item.get("summary"), list) else []
                    cnt_list = item.get("content") if isinstance(item.get("content"), list) else []
                    r_text = "\n".join(str(x) for x in (sum_list or cnt_list) if x).strip()
                    if r_text:
                        _emit_tl({"op": "thinking_delta", "id": f"{iid}_fb", "delta": r_text})
                    _emit_tl({"op": "thinking_done", "id": iid})
                    _emit_tl({"op": "thinking_done", "id": f"{iid}_fb"})
                on_tool("Codex 推理中…")
            elif itype in ("imageView", "image_view", "view_image"):
                event = _codex_image_event(item, iid, is_start)
                _emit_tl(event)
                if event["op"] == "tool_start":
                    on_tool(event["title"])
            elif itype in ("imageGeneration", "image_generation", "image_generation_call"):
                is_image_task[0] = True
                if is_start:
                    _emit_tl({"op": "tool_start", "id": iid, "name": "imageGeneration", "title": "生图  生成图像中", "detail": ""})
                else:
                    _emit_tl({"op": "tool_update", "id": iid, "title": "生图  图片生成完成", "status": "done"})
                on_tool("Codex 图片生成完成" if not is_start else "Codex 正在生成图片…")
            elif itype in ("webSearch", "web_search", "web_search_call"):
                q = str(item.get("query") or "").strip()
                title, detail = format_tool_step("webSearch", {"query": q})
                if is_start:
                    _emit_tl({"op": "tool_start", "id": iid, "name": "webSearch", "title": title, "detail": detail})
                else:
                    _emit_tl({"op": "tool_update", "id": iid, "title": title, "status": "done"})
                on_tool("Codex 联网搜索中…")
            elif itype in ("commandExecution", "command_execution"):
                cmd_str = str(item.get("command") or "").strip()
                title, detail = format_tool_step("commandExecution", {"command": cmd_str})
                if is_start:
                    _emit_tl({"op": "tool_start", "id": iid, "name": "commandExecution", "title": title, "detail": detail})
                    if cmd_str:
                        on_tool(f"执行命令: {cmd_str[:64]}")
                else:
                    st_raw = str(item.get("status") or "").lower()
                    exit_code = item.get("exitCode")
                    agg_out = str(item.get("aggregatedOutput") or "").strip()
                    st_final = "error" if (st_raw in ("failed", "declined") or (isinstance(exit_code, int) and exit_code != 0)) else "done"
                    if st_raw == "declined":
                        st_final = "denied"
                    out_preview = agg_out[:1200]
                    if isinstance(exit_code, int) and exit_code != 0:
                        out_preview = f"[exit {exit_code}]\n{out_preview}".strip()
                    _emit_tl({"op": "tool_update", "id": iid, "title": title, "detail": detail, "status": st_final, "output": out_preview})
            elif itype in ("fileChange", "file_change"):
                changes = item.get("changes") if isinstance(item.get("changes"), list) else []
                paths = [str(c.get("path") or "") for c in changes if isinstance(c, dict) and c.get("path")]
                if paths:
                    short_first = Path(paths[0]).name or paths[0]
                    title = f"编辑  {short_first}" + (f" 等 {len(paths)} 个文件" if len(paths) > 1 else "")
                    detail = "\n".join(paths[:30])
                else:
                    title, detail = "编辑  工作区文件", ""
                if is_start:
                    _emit_tl({"op": "tool_start", "id": iid, "name": "fileChange", "title": title, "detail": detail})
                    on_tool(title)
                else:
                    st_raw = str(item.get("status") or "").lower()
                    st_final = "denied" if st_raw == "declined" else ("error" if st_raw == "failed" else "done")
                    _emit_tl({"op": "tool_update", "id": iid, "title": title, "detail": detail, "status": st_final})
            elif itype in ("mcpToolCall", "mcp_tool_call"):
                tname = str(item.get("tool") or item.get("name") or "MCP")
                title, detail = format_tool_step(tname, item.get("arguments"))
                if is_start:
                    _emit_tl({"op": "tool_start", "id": iid, "name": tname, "title": title, "detail": detail})
                    on_tool(f"调用工具: {tname}")
                else:
                    st_raw = str(item.get("status") or "").lower()
                    err_o = item.get("error")
                    res_o = item.get("result")
                    out_s = _extract_generic_text(err_o if err_o else res_o)
                    _emit_tl({
                        "op": "tool_update",
                        "id": iid,
                        "title": title,
                        "status": "error" if (st_raw == "failed" or err_o) else "done",
                        "output": out_s[:1000],
                    })

    def _read_stdout() -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, b""):
                last_activity[0] = time.monotonic()
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" not in msg:
                    rid = msg["id"]
                    with io_lock:
                        waiter = pending_rpcs.pop(rid, None)
                    if waiter is not None:
                        ev, box = waiter
                        box.update(msg)
                        ev.set()
                elif "id" in msg and "method" in msg:
                    # Dispatch server requests asynchronously so stdout reading never stalls while a modal is open!
                    threading.Thread(
                        target=_handle_server_request,
                        args=(msg["id"], str(msg["method"]), msg.get("params") or {}),
                        daemon=True,
                    ).start()
                elif "method" in msg:
                    _handle_notification(str(msg["method"]), msg.get("params") or {})
        finally:
            # Wake any pending RPC waiters on unexpected EOF
            with io_lock:
                leftovers = list(pending_rpcs.values())
                pending_rpcs.clear()
            for ev, box in leftovers:
                box.setdefault("error", {"message": "app-server closed"})
                ev.set()
            turn_done.set()

    err_thread = threading.Thread(target=_read_stderr, daemon=True)
    out_thread = threading.Thread(target=_read_stdout, daemon=True)
    err_thread.start()
    out_thread.start()

    def _graceful_interrupt() -> None:
        tid = thread_id_ref[0]
        turn_id = turn_id_ref[0]
        if tid and turn_id:
            _send_raw({
                "jsonrpc": "2.0",
                "id": 999999,
                "method": "turn/interrupt",
                "params": {"threadId": tid, "turnId": turn_id},
            })
        _close_stdin()

    cancel_token.register_closer(_graceful_interrupt)

    stop_watch = threading.Event()
    eff_timeout = 0 if timeout <= 0 else (max(timeout, 600) if is_image_task[0] else timeout)
    tool_grace = 0 if eff_timeout <= 0 else max(eff_timeout * 2, 1200)

    def _watchdog() -> None:
        if eff_timeout <= 0:
            return
        while not stop_watch.wait(1.0):
            if cancel_token.cancelled or turn_done.is_set():
                return
            if waiting_interaction[0] > 0 or async_followup_inflight[0] > 0:
                last_activity[0] = time.monotonic()
                continue
            lim = tool_grace if (bool(active_items) or is_image_task[0]) else eff_timeout
            if time.monotonic() - last_activity[0] >= lim:
                timed_out[0] = True
                _graceful_interrupt()
                CancelToken._kill_proc(proc)
                turn_done.set()
                return

    watch_thread = threading.Thread(target=_watchdog, daemon=True)
    watch_thread.start()

    try:
        # 1. Initialize handshake (declare experimentalApi so item/tool/requestUserInput is enabled)
        ok, _resp = _rpc_call(
            "initialize",
            {
                "clientInfo": {"name": "aiteam-workbench", "version": "1.2.0"},
                "capabilities": {"experimentalApi": True},
            },
            wait_sec=10.0,
        )
        if not ok:
            return None
        _send_raw({"jsonrpc": "2.0", "method": "initialized"})

        # 2. Thread start or resume
        # Use granular approval policy in full_auto/plan so commands/edits auto-run while
        # interactive request_user_input & MCP elicitations still pop up to the user!
        approval_policy: Any = (
            {"granular": {"mcp_elicitations": True, "rules": False, "sandbox_approval": False}}
            if perm in ("full_auto", "plan")
            else "on-request"
        )
        sandbox_str = "read-only" if perm == "plan" else "workspace-write"
        base_thread_params: dict[str, Any] = {
            "cwd": work_path,
            "approvalPolicy": approval_policy,
            "sandbox": sandbox_str,
        }
        if perm not in ("full_auto", "plan"):
            base_thread_params["approvalsReviewer"] = "user"
        if model:
            base_thread_params["model"] = model

        def _start_or_resume_thread(tp: dict[str, Any], do_resume: bool) -> tuple[bool, dict[str, Any]]:
            if do_resume and session_id:
                res_params = {**tp, "threadId": session_id, "excludeTurns": True}
                ok_r, r_r = _rpc_call("thread/resume", res_params, wait_sec=15.0)
                if ok_r and isinstance((r_r.get("result") or {}).get("thread"), dict):
                    return True, r_r
            return _rpc_call("thread/start", tp, wait_sec=15.0)

        active_prompt = prompt
        ok, resp = _start_or_resume_thread(base_thread_params, bool(use_resume and session_id))
        if not ok and isinstance(approval_policy, dict):
            # Compatibility fallback for older codex builds without granular approvalPolicy
            approval_policy = "never"
            base_thread_params["approvalPolicy"] = approval_policy
            ok, resp = _start_or_resume_thread(base_thread_params, bool(use_resume and session_id))
        if not ok:
            return None
        th_res = (resp.get("result") or {}).get("thread") or {}
        if use_resume and session_id and str(th_res.get("id") or "") != session_id:
            active_prompt = fallback_prompt or prompt
        thread_id_ref[0] = str(th_res.get("id") or (session_id if use_resume else ""))

        if not thread_id_ref[0]:
            return None

        # 3. Build TurnStartParams
        user_inputs: list[dict[str, Any]] = [{"type": "text", "text": active_prompt}]
        for img in valid_imgs:
            user_inputs.append({"type": "localImage", "path": img})
        turn_params: dict[str, Any] = {
            "threadId": thread_id_ref[0],
            "input": user_inputs,
            "cwd": work_path,
            "approvalPolicy": approval_policy,
        }
        if perm not in ("full_auto", "plan"):
            turn_params["approvalsReviewer"] = "user"
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort
        # Override only this turn, including on resumed/imported threads. RPC needs the wire ID.
        if employee.codex_speed:
            turn_params["serviceTierForTurn"] = "priority" if employee.codex_speed == "fast" else "default"
        if perm == "plan":
            turn_params["sandboxPolicy"] = {"type": "readOnly", "networkAccess": False}
        elif extra_dirs:
            roots = [work_path]
            for d in extra_dirs:
                if d and os.path.isdir(d) and d not in roots:
                    roots.append(d)
            turn_params["sandboxPolicy"] = {
                "type": "workspaceWrite",
                "writableRoots": roots,
                "networkAccess": True,
            }

        turn_params_template.clear()
        turn_params_template.update({k: v for k, v in turn_params.items() if k != "input"})

        ok, resp = _rpc_call("turn/start", turn_params, wait_sec=15.0)
        if not ok:
            err_msg = str(((resp.get("error") or {}).get("message")) or "turn/start failed")
            errors.append(err_msg)
            return ExecutionResult(text="", session_id=thread_id_ref[0], error=err_msg)

        tn_obj = (resp.get("result") or {}).get("turn") or {}
        if isinstance(tn_obj, dict) and tn_obj.get("id"):
            turn_id_ref[0] = str(tn_obj["id"])

        # 4. Attach native live mid-turn steering via JSON-RPC `turn/steer`!
        if live_handle is not None:
            def _do_codex_steer(steer_txt: str, steer_imgs: list[str]) -> bool:
                tid = thread_id_ref[0]
                cur_turn = turn_id_ref[0]
                if not tid or not cur_turn or cancel_token.cancelled or turn_done.is_set():
                    return False
                s_inputs: list[dict[str, Any]] = [{"type": "text", "text": steer_txt}]
                for p in steer_imgs[:4]:
                    if p and os.path.isfile(p):
                        s_inputs.append({"type": "localImage", "path": p})
                s_ok, _s_resp = _rpc_call(
                    "turn/steer",
                    {
                        "threadId": tid,
                        "expectedTurnId": cur_turn,
                        "input": s_inputs,
                    },
                    wait_sec=5.0,
                )
                if s_ok:
                    snippet = " ".join(steer_txt.splitlines()).strip()[:48]
                    with io_lock:
                        prev_txt = "\n\n".join(v for v in item_texts.values() if v).strip()
                        if on_turn_split is not None:
                            for k, v in item_texts.items():
                                if v:
                                    flushed_item_texts[k] = v
                            item_texts.clear()
                    if on_turn_split is not None:
                        on_turn_split(prev_txt, tid, f"{time.monotonic() - started_at:.1f}s")
                    on_tool(f"⚡ Codex 已实时接收插话: {snippet}")
                return s_ok

            live_handle.attach(_do_codex_steer, mode_label="codex_steer")

        # 5. Wait for turn completion (keep alive while any async question modal / follow-up turn is in flight!)
        while True:
            if cancel_token.cancelled:
                break
            with io_lock:
                in_flight = async_followup_inflight[0]
            if turn_done.is_set() and waiting_interaction[0] <= 0 and in_flight <= 0:
                break
            turn_done.wait(0.25)
    finally:
        stop_watch.set()
        _close_stdin()
        cancel_token.unregister_closer(_graceful_interrupt)
        cancel_token.unregister_process(proc)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            CancelToken._kill_proc(proc)
        out_thread.join(timeout=2)
        err_thread.join(timeout=1)
        watch_thread.join(timeout=1)

    elapsed = f"{time.monotonic() - started_at:.1f}s"
    full_text = "\n\n".join(v for v in item_texts.values() if v).strip()
    if cancel_token.cancelled:
        return ExecutionResult(text=full_text, session_id=thread_id_ref[0], meta=elapsed, stopped=True)
    if timed_out[0]:
        lim_shown = tool_grace if (bool(active_items) or is_image_task[0]) else eff_timeout
        return ExecutionResult(
            text=full_text,
            session_id=thread_id_ref[0],
            meta=elapsed,
            error=f"Codex 无新输出超时（连续 {lim_shown}s 无进展；可在「设置 → 超时(秒)」设为 0 取消限时）",
        )
    if turn_status[0] == "interrupted":
        return ExecutionResult(text=full_text, session_id=thread_id_ref[0], meta=elapsed, stopped=True)
    if turn_status[0] != "completed":
        fallback_error = "Codex 执行失败" if turn_status[0] == "failed" else "Codex 连接已关闭，本轮未收到完成事件"
        err = (errors[-1] if errors else "") or "".join(stderr_chunks).strip() or fallback_error
        return ExecutionResult(text=full_text, session_id=thread_id_ref[0], meta=elapsed, error=err)
    return ExecutionResult(text=full_text, session_id=thread_id_ref[0], meta=elapsed)


def _run_codex(
    exe: str,
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    extra_dirs: list[str],
    session_id: str,
    use_resume: bool,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    extra_env: dict[str, str] | None = None,
    fallback_prompt: str = "",
    image_paths: list[str] | None = None,
    live_handle: LiveTurnHandle | None = None,
    on_turn_split: Callable[[str, str, str], None] | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult:
    # The chat picker can be changed while the app server is starting.
    employee = replace(employee)
    # exec resume keeps the thread's saved tier even with -c service_tier (CLI 0.177.1).
    # Resume never takes the custom new-thread flags. Use a per-turn override on that thread.
    has_custom_exec_args = bool(_split_extra_args(cfg.extra_args) or _split_extra_args(employee.extra_args))
    override_resume = bool(use_resume and session_id and employee.codex_speed)
    if not has_custom_exec_args or override_resume:
        app_res = _run_codex_app_server(
            exe, employee, cfg, prompt, cwd, extra_dirs, session_id, use_resume,
            timeout, cancel_token, on_delta, on_tool,
            extra_env=extra_env, fallback_prompt=fallback_prompt,
            image_paths=image_paths, live_handle=live_handle,
            on_turn_split=on_turn_split,
            on_timeline=on_timeline, on_interaction=on_interaction,
        )
        if app_res is not None:
            return app_res
        if cancel_token.cancelled:
            return ExecutionResult(text="", session_id=session_id, stopped=True)
        if override_resume:
            on_tool("Codex 原生续聊不可用，按所选速度携带群聊上下文新建会话")
            prompt = fallback_prompt or prompt
            session_id = ""

    model = (employee.model or cfg.default_model).strip()
    effort = (employee.reasoning_effort or "").strip()
    valid_imgs = [p for p in (image_paths or []) if p and os.path.isfile(p)][:4]

    perm = (employee.permission_mode or cfg.permission_mode or "full_auto").strip()
    if use_resume and session_id:
        args = ["exec", "resume", "--all", "--skip-git-repo-check", "--json"]
        if model:
            args.extend(["-m", model])
        if effort:
            args.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if perm == "plan":
            args.extend(["-c", 'sandbox_mode="read-only"'])
        elif perm == "accept_edit":
            args.extend(["-c", 'sandbox_mode="workspace-write"'])
        elif perm == "full_auto":
            args.extend(["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"'])
        for img in valid_imgs:
            args.extend(["-i", img])
    else:
        args = ["exec", "--skip-git-repo-check", "--json"]
        if cwd and os.path.isdir(cwd):
            args.extend(["-C", cwd])
        for d in extra_dirs:
            if d and os.path.isdir(d):
                args.extend(["--add-dir", d])
        if model:
            args.extend(["-m", model])
        if effort:
            args.extend(["-c", f'model_reasoning_effort="{effort}"'])
        for img in valid_imgs:
            args.extend(["-i", img])
        if perm == "plan":
            args.extend(["-s", "read-only"])
        elif perm == "accept_edit":
            args.extend(["-s", "workspace-write"])
        elif perm == "full_auto":
            args.append("--approve-for-me")
        args.extend(_split_extra_args(cfg.extra_args))
        args.extend(_split_extra_args(employee.extra_args))

    if employee.codex_speed:
        args.extend(["-c", f'service_tier="{employee.codex_speed}"'])
    args.extend(["--", session_id, "-"] if use_resume and session_id else ["--", "-"])

    cmd = _wrap_command(exe, args)
    item_texts: dict[str, str] = {}
    plain_chunks: list[str] = []
    new_session = session_id
    errors: list[str] = []
    turn_started = False
    turn_status = ""
    saw_retry = False
    active_items: set[str] = set()
    is_image_task = [bool(valid_imgs) or bool(_IMAGEGEN_HINT_RE.search(prompt or ""))]
    started_at = time.monotonic()

    def handle_line(line: str) -> None:
        nonlocal new_session, turn_started, turn_status, saw_retry
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            plain_chunks.append(line + "\n")
            on_delta(line + "\n")
            return

        if not isinstance(ev, dict):
            return
        ev_type = ev.get("type", "")
        if ev_type == "thread.started" and ev.get("thread_id"):
            new_session = str(ev["thread_id"])
            return
        if ev_type == "turn.started":
            turn_started = True
            on_tool("Codex 思考与规划中…")
            return
        if ev_type == "turn.completed":
            turn_status = "completed"
            return
        if ev_type in ("error", "turn.failed"):
            msg = ev.get("message") or (ev.get("error") or {}).get("message") or str(ev)
            if ev_type == "error" and _codex_retry_notice(ev, str(msg)):
                saw_retry = True
                on_tool(f"Codex 正在重连 · {msg}")
            else:
                errors.append(str(msg))
                if ev_type == "turn.failed":
                    turn_status = "failed"
            return

        item = ev.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "")
            if itype == "error" and "service tier" in str(item.get("message", "")).lower():
                on_tool(f"Codex 速度提示 · {item['message']}")
            iid = str(item.get("id") or f"item_{len(item_texts)}")
            if ev_type == "item.started":
                active_items.add(iid)
            elif ev_type == "item.completed":
                active_items.discard(iid)
            if itype == "agent_message":
                txt = str(item.get("text") or "")
                prev = item_texts.get(iid, "")
                if iid not in item_texts:
                    item_texts[iid] = ""
                if txt:
                    if not prev:
                        need_sep = any(v for k, v in item_texts.items() if k != iid)
                        if on_timeline is not None:
                            on_timeline({"op": "text_delta", "id": iid, "delta": txt})
                        on_delta(("\n\n" + txt) if need_sep else txt)
                        item_texts[iid] = txt
                    elif len(txt) > len(prev) and txt.startswith(prev):
                        if on_timeline is not None:
                            on_timeline({"op": "text_delta", "id": iid, "delta": txt[len(prev):]})
                        on_delta(txt[len(prev):])
                        item_texts[iid] = txt
            elif itype == "reasoning":
                r_txt = str(item.get("text") or "").strip()
                if r_txt and on_timeline is not None:
                    on_timeline({"op": "thinking_delta", "id": iid, "delta": r_txt})
                    if ev_type == "item.completed":
                        on_timeline({"op": "thinking_done", "id": iid})
                on_tool("Codex 推理中…")
            elif itype in ("imageView", "image_view", "view_image"):
                event = _codex_image_event(item, iid, ev_type == "item.started")
                if on_timeline is not None:
                    on_timeline(event)
                if event["op"] == "tool_start":
                    on_tool(event["title"])
            elif itype in ("image_generation", "image_generation_call"):
                is_image_task[0] = True
                if on_timeline is not None:
                    if ev_type == "item.completed":
                        on_timeline({"op": "tool_update", "id": iid, "title": "生图  图片生成完成", "status": "done"})
                    else:
                        on_timeline({"op": "tool_start", "id": iid, "name": "image_generation", "title": "生图  生成图像中", "detail": ""})
                on_tool("Codex 图片生成完成" if ev_type == "item.completed" else "Codex 正在生成图片…")
            elif itype in ("web_search", "web_search_call"):
                if on_timeline is not None:
                    if ev_type == "item.completed":
                        on_timeline({"op": "tool_update", "id": iid, "status": "done"})
                    else:
                        on_timeline({"op": "tool_start", "id": iid, "name": "web_search", "title": "搜索  联网检索中", "detail": ""})
                on_tool("Codex 联网搜索中…")
            elif itype == "command_execution":
                cmd_str = str(item.get("command") or "").strip()
                title, detail = format_tool_step("command_execution", {"command": cmd_str})
                if on_timeline is not None:
                    if ev_type == "item.completed":
                        out_s = str(item.get("aggregated_output") or "").strip()[:1200]
                        on_timeline({"op": "tool_update", "id": iid, "title": title, "status": "done", "output": out_s})
                    else:
                        on_timeline({"op": "tool_start", "id": iid, "name": "command_execution", "title": title, "detail": detail})
                if cmd_str:
                    on_tool(f"执行命令: {cmd_str[:64]}")
            elif itype == "file_change":
                if on_timeline is not None:
                    if ev_type == "item.completed":
                        on_timeline({"op": "tool_update", "id": iid, "status": "done"})
                    else:
                        on_timeline({"op": "tool_start", "id": iid, "name": "file_change", "title": "编辑  工作区文件", "detail": ""})
                on_tool("更新工作区文件")
            elif itype == "mcp_tool_call":
                tname = str(item.get("tool") or item.get("name") or "MCP")
                if on_timeline is not None:
                    title, detail = format_tool_step(tname, item.get("arguments"))
                    done = ev_type == "item.completed"
                    failed = item.get("error") or item.get("status") == "failed"
                    on_timeline({"op": "tool_update" if done else "tool_start", "id": iid, "name": tname,
                                 "title": title, "detail": detail,
                                 "status": ("error" if failed else "done") if done else "running"})
                on_tool(f"调用工具: {tname}")

    # Image generation & long Codex tool calls emit zero stdout lines for 3-6+ minutes while working.
    # Grant a generous 10-minute floor for image tasks and up to 20 minutes while a tool item is in-flight.
    eff_timeout = 0 if timeout <= 0 else (max(timeout, 600) if is_image_task[0] else timeout)
    tool_grace = 0 if eff_timeout <= 0 else max(eff_timeout * 2, 1200)
    code, stderr_text, timed_out = _run_subprocess_stream(
        cmd, prompt, cwd, eff_timeout, cancel_token, handle_line,
        extra_env=extra_env,
        is_tool_active=lambda: bool(active_items) or is_image_task[0],
        tool_idle_limit=tool_grace,
    )
    elapsed = f"{time.monotonic() - started_at:.1f}s"
    full_text = "\n\n".join(v for v in item_texts.values() if v).strip()
    if not full_text and plain_chunks:
        full_text = "".join(plain_chunks).strip()

    if cancel_token.cancelled:
        return ExecutionResult(text=full_text, session_id=new_session, meta=elapsed, stopped=True)
    if timed_out:
        lim_shown = tool_grace if (bool(active_items) or is_image_task[0]) else eff_timeout
        return ExecutionResult(
            text=full_text,
            session_id=new_session,
            meta=elapsed,
            error=f"Codex 无新输出超时（连续 {lim_shown}s 无进展；若批量生图耗时更长，可在「设置 → 超时(秒)」设为 0 取消限时）",
        )
    missing_completion = saw_retry and not turn_status
    if code != 0 or turn_status == "failed" or missing_completion or (errors and turn_status != "completed"):
        if use_resume and session_id and not full_text and not (turn_started or turn_status or saw_retry):
            return _run_codex(
                exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool,
                extra_env=extra_env, image_paths=image_paths,
                on_timeline=on_timeline, on_interaction=on_interaction,
            )
        err = (errors[-1] if errors else "") or stderr_text
        if not err:
            err = "Codex 连接已关闭，本轮未收到完成事件" if missing_completion else f"Codex 退出码 {code}"
        return ExecutionResult(text=full_text, session_id=new_session, meta=elapsed, error=err)

    return ExecutionResult(text=full_text, session_id=new_session, meta=elapsed)


def _run_antigravity_sdk(
    employee: Employee,
    prompt: str,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
) -> ExecutionResult:
    started_at = time.monotonic()
    collected: list[str] = []

    async def _exec() -> None:
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig  # type: ignore

        config = LocalAgentConfig(capabilities=CapabilitiesConfig())
        async with Agent(config) as agent:
            response = await agent.chat(prompt)
            async for token in response:
                if cancel_token.cancelled:
                    break
                text = str(token)
                collected.append(text)
                on_delta(text)

    try:
        asyncio.run(_exec())
    except Exception as exc:
        return ExecutionResult(
            text="".join(collected).strip(),
            meta=f"{time.monotonic() - started_at:.1f}s",
            error=f"Antigravity SDK 执行失败: {exc}",
        )

    return ExecutionResult(
        text="".join(collected).strip(),
        meta=f"{time.monotonic() - started_at:.1f}s · SDK",
        stopped=cancel_token.cancelled,
    )


_AGY_ACP_VALUE_FLAGS = {
    "--add-dir",
    "--agent",
    "--app-data-dir",
    "--app_data_dir",
    "--cli_dir_name",
    "--cli_log_file",
    "--cloud_code_endpoint",
    "--gemini-dir",
    "--gemini_dir",
    "--ide-mcp-port",
    "--ide_mcp_port",
    "--log-file",
    "--override_user_agent_name",
}
_AGY_ACP_BOOL_FLAGS = {
    "--dangerously-skip-permissions",
    "--disable-telemetry",
    "--disable_telemetry",
    "--include-default-customizations",
    "--is_google3_workspace",
    "--is_google_internal",
    "--process-per-session",
    "--sandbox",
    "--stdio",
    "--use_stubby_auth",
}


def _filter_acp_extra_args(tokens: list[str]) -> list[str]:
    """Forward only flags accepted by `agy acp`, skipping print/headless-only flags."""
    out: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if "=" in tok:
            flag = tok.split("=", 1)[0]
            if flag in _AGY_ACP_VALUE_FLAGS or flag in _AGY_ACP_BOOL_FLAGS:
                out.append(tok)
            i += 1
        elif tok in _AGY_ACP_VALUE_FLAGS:
            if i + 1 < n:
                out.extend([tok, tokens[i + 1]])
                i += 2
            else:
                i += 1
        elif tok in _AGY_ACP_BOOL_FLAGS:
            out.append(tok)
            i += 1
        else:
            # Skip unknown flag (and its value if next token does not look like a flag)
            if tok.startswith("-") and i + 1 < n and not tokens[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
    return out


def _build_acp_prompt_blocks(text: str, image_paths: list[str] | None = None) -> list[dict[str, Any]]:
    """Build ACP `session/prompt` content blocks (text + optional base64 images)."""
    blocks: list[dict[str, Any]] = []
    if text:
        blocks.append({"type": "text", "text": text})
    for p in (image_paths or [])[:4]:
        if not p or not os.path.isfile(p):
            continue
        try:
            if os.path.getsize(p) > 10 * 1024 * 1024:
                continue
            mime, _ = mimetypes.guess_type(p)
            if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
                continue
            data_b64 = base64.b64encode(Path(p).read_bytes()).decode("ascii")
            blocks.append({"type": "image", "mimeType": mime, "data": data_b64})
        except Exception:
            continue
    if not blocks:
        blocks.append({"type": "text", "text": text or " "})
    return blocks


def _format_agy_tool_label(tool_name: str, params: dict[str, Any], title: str = "") -> str:
    cmd_line = str(params.get("CommandLine") or params.get("command") or "").strip()
    path_arg = str(
        params.get("Path")
        or params.get("file_path")
        or params.get("TargetFile")
        or params.get("AbsolutePath")
        or params.get("DirectoryPath")
        or params.get("SearchPath")
        or ""
    ).strip()
    query_arg = str(params.get("Query") or params.get("query") or params.get("Pattern") or "").strip()
    if cmd_line:
        return f"执行命令: {cmd_line[:80]}"
    if path_arg:
        short_name = Path(path_arg).name or path_arg
        action_map = {
            "read_file": "读取文件",
            "view_file": "读取文件",
            "edit_file": "编辑文件",
            "write_file": "写入文件",
            "write_to_file": "写入文件",
            "list_dir": "浏览目录",
            "find_by_name": "查找文件",
            "grep_search": "检索内容",
        }
        verb = action_map.get(tool_name.lower(), tool_name)
        return f"{verb}: {short_name[:60]}"
    if query_arg:
        return f"检索: {query_arg[:60]}"
    if title and title.strip() and title.strip() != tool_name:
        return f"{tool_name}: {title.strip()[:60]}"
    return f"执行步骤: {tool_name}"


def _run_antigravity_acp(
    exe: str,
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    extra_dirs: list[str],
    session_id: str,
    use_resume: bool,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    extra_env: dict[str, str] | None = None,
    fallback_prompt: str = "",
    image_paths: list[str] | None = None,
    live_handle: LiveTurnHandle | None = None,
    on_turn_split: Callable[[str, str, str], None] | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult | None:
    """Run Antigravity via `agy acp` (Agent Client Protocol JSON-RPC 2.0 over stdio).

    Unlike `agy --input-format stream-json` (which queues stdin lines strictly after each turn's
    `result`, making mid-turn steering impossible during long commands or background tasks),
    `agy acp` supports true concurrent mid-turn steering: sending a new `session/prompt` while a
    turn or background task is active immediately steers the running turn without killing
    background tasks, completes the previous prompt RPC cleanly, and streams the steered response.

    Returns `None` only when `agy acp` cannot start or initialize (caller falls back to legacy CLI).
    """
    model = (employee.model or cfg.default_model).strip()
    effort = (employee.reasoning_effort or "").strip().lower()
    perm = (employee.permission_mode or cfg.permission_mode or "full_auto").strip()
    work_path = _validate_workdir(cwd)

    args = ["acp"]
    if perm == "full_auto":
        args.append("--dangerously-skip-permissions")
    for d in extra_dirs:
        if d and os.path.isdir(d):
            args.extend(["--add-dir", d])
    args.extend(_filter_acp_extra_args(_split_extra_args(cfg.extra_args)))
    args.extend(_filter_acp_extra_args(_split_extra_args(employee.extra_args)))

    cmd = _wrap_command(exe, args)
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=work_path,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None

    cancel_token.register_process(proc)
    io_lock = threading.Lock()
    state_lock = threading.Lock()
    req_seq = [0]
    pending_rpcs: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
    last_activity = [time.monotonic()]
    stderr_chunks: list[str] = []
    started_at = [time.monotonic()]

    sid_ref = [""]
    active_prompt_id = [0]
    superseded_ids: set[int] = set()
    turn_done = threading.Event()
    timed_out = [False]
    stdin_closed = [False]

    collected: list[str] = []
    tokens_meta = [""]
    errors: list[str] = []
    step_errors: list[str] = []
    denied_actions: list[str] = []
    active_tools: set[str] = set()
    seen_tools: set[str] = set()
    had_tool_or_bg = [False]
    waiting_interaction = [0]
    th_seq = [0]
    in_thought = [False]

    def _emit_tl(ev_obj: dict[str, Any]) -> None:
        if on_timeline is not None:
            on_timeline(ev_obj)

    def _send_raw(obj: dict[str, Any]) -> bool:
        with io_lock:
            if stdin_closed[0] or proc.poll() is not None or proc.stdin is None:
                return False
            try:
                proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
                last_activity[0] = time.monotonic()
                return True
            except Exception:
                return False

    def _close_stdin() -> None:
        with io_lock:
            if stdin_closed[0]:
                return
            stdin_closed[0] = True
            if live_handle is not None:
                live_handle.detach()
            s = proc.stdin
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def _next_id() -> int:
        with io_lock:
            req_seq[0] += 1
            return req_seq[0]

    def _rpc_call(method: str, params: dict[str, Any], wait_sec: float = 20.0) -> tuple[bool, dict[str, Any]]:
        with io_lock:
            req_seq[0] += 1
            rid = req_seq[0]
            ev = threading.Event()
            box: dict[str, Any] = {}
            pending_rpcs[rid] = (ev, box)
        if not _send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}):
            with io_lock:
                pending_rpcs.pop(rid, None)
            return False, {"error": {"message": "stdin closed"}}
        if not ev.wait(wait_sec):
            with io_lock:
                pending_rpcs.pop(rid, None)
            return False, {"error": {"message": f"{method} timed out"}}
        return ("error" not in box), box

    def _read_stderr() -> None:
        assert proc.stderr is not None
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                if not chunk:
                    break
                stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
        except Exception:
            pass

    def _handle_server_request(rid: Any, method: str, params: dict[str, Any]) -> None:
        if method == "session/request_permission":
            opts = params.get("options") if isinstance(params.get("options"), list) else []
            tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            act_lbl = str(tc.get("name") or tc.get("title") or "tool").strip()
            t_params = tc.get("args") if isinstance(tc.get("args"), dict) else (
                tc.get("rawInput") if isinstance(tc.get("rawInput"), dict) else {}
            )
            tcid = str(tc.get("toolCallId") or "")
            if perm == "full_auto":
                chosen = next(
                    (o.get("optionId") for o in opts if isinstance(o, dict) and "allow" in str(o.get("kind", "")).lower()),
                    None,
                )
            elif on_interaction is not None:
                step_title, step_detail = format_tool_step(act_lbl, t_params, str(tc.get("title") or ""))
                dlg_opts: list[dict[str, Any]] = []
                for o in opts:
                    if not isinstance(o, dict) or not o.get("optionId"):
                        continue
                    oid = str(o["optionId"])
                    okind_raw = str(o.get("kind") or "").lower()
                    oname = str(o.get("name") or o.get("label") or oid)
                    if "always" in okind_raw or "session" in okind_raw:
                        okind = "allow_session"
                    elif "allow" in okind_raw:
                        okind = "allow"
                    elif "reject" in okind_raw or "deny" in okind_raw:
                        okind = "deny"
                    else:
                        okind = "allow"
                    dlg_opts.append({
                        "id": oid,
                        "label": oname,
                        "kind": okind,
                        "description": str(o.get("description") or ""),
                    })
                if not dlg_opts:
                    dlg_opts = [
                        {"id": "allow", "label": "允许本次", "kind": "allow", "description": ""},
                        {"id": "reject", "label": "拒绝", "kind": "deny", "description": ""},
                    ]
                req = InteractionRequest(
                    request_id=f"agy_perm_{rid}",
                    kind="approval",
                    employee_name=employee.name,
                    engine="antigravity",
                    title="请求执行权限",
                    tool_name=act_lbl,
                    summary=step_title,
                    detail=step_detail,
                    options=dlg_opts,
                )
                ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                if ans.cancelled:
                    chosen = next(
                        (o.get("optionId") for o in opts if isinstance(o, dict) and "reject" in str(o.get("kind", "")).lower()),
                        None,
                    )
                    if tcid:
                        _emit_tl({"op": "tool_update", "id": tcid, "status": "denied", "output": "用户拒绝执行"})
                else:
                    chosen = ans.option_id or None
                    if ans.kind in ("deny", "cancel"):
                        if tcid:
                            _emit_tl({"op": "tool_update", "id": tcid, "status": "denied", "output": "用户拒绝执行"})
            else:
                if act_lbl:
                    with state_lock:
                        if act_lbl not in denied_actions:
                            denied_actions.append(act_lbl)
                chosen = next(
                    (o.get("optionId") for o in opts if isinstance(o, dict) and "reject" in str(o.get("kind", "")).lower()),
                    None,
                )
            if chosen:
                _send_raw({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "selected", "optionId": chosen}},
                })
            else:
                _send_raw({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "cancelled"}},
                })
        elif method in ("session/request_user_input", "elicitation/create"):
            tcid = str(params.get("toolCallId") or "")
            mode = str(params.get("mode") or "form").strip().lower()
            if method == "elicitation/create" and mode == "url":
                url_str = str(params.get("url") or "").strip()
                msg_txt = str(params.get("message") or "Antigravity 请求外部链接确认").strip()
                req = InteractionRequest(
                    request_id=f"agy_url_{rid}",
                    kind="approval",
                    employee_name=employee.name,
                    engine="antigravity",
                    title="外部授权确认",
                    tool_name="Elicitation",
                    summary=msg_txt,
                    detail=url_str,
                    options=[
                        {"id": "accept", "label": "同意", "kind": "allow", "description": ""},
                        {"id": "decline", "label": "拒绝", "kind": "deny", "description": ""},
                        {"id": "cancel", "label": "取消", "kind": "cancel", "description": ""},
                    ],
                )
                ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
                act = "cancel" if ans.cancelled else (ans.option_id if ans.option_id in ("accept", "decline", "cancel") else "decline")
                _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"action": act}})
                return

            qs_raw = params.get("questions")
            schema = params.get("requestedSchema") if isinstance(params.get("requestedSchema"), dict) else {}
            props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            label_to_val_map: dict[str, dict[str, Any]] = {}
            other_key_map: dict[str, str] = {}
            field_types: dict[str, str] = {}

            if isinstance(qs_raw, list) and qs_raw:
                qs_norm = _normalize_ask_user_questions(qs_raw)
            elif props:
                # Pair companion `*_other` fields (e.g. `q1` + `q1_other`) used by Antigravity `ask_question`
                other_set: set[str] = set()
                for k in props.keys():
                    if isinstance(k, str) and k.endswith("_other") and k[:-6] in props:
                        other_key_map[k[:-6]] = k
                        other_set.add(k)
                qs_norm = []
                q_num = 0
                for fname, fdef in props.items():
                    if not isinstance(fname, str) or fname in other_set or not isinstance(fdef, dict):
                        continue
                    q_num += 1
                    ftype = str(fdef.get("type") or "string")
                    field_types[fname] = ftype
                    q_title = str(fdef.get("title") or fdef.get("description") or fname).strip()
                    opts_q: list[dict[str, str]] = []
                    l2v: dict[str, Any] = {}
                    multi = ftype == "array"

                    def _collect_choices(src: dict[str, Any]) -> None:
                        for key_choice in ("oneOf", "anyOf"):
                            arr = src.get(key_choice)
                            if isinstance(arr, list) and arr:
                                for item_c in arr:
                                    if isinstance(item_c, dict) and item_c.get("const") is not None:
                                        lbl_c = str(item_c.get("title") or item_c.get("const")).strip()
                                        desc_c = str(item_c.get("description") or "").strip()
                                        opts_q.append({"label": lbl_c, "description": desc_c})
                                        l2v[lbl_c] = item_c["const"]
                                return
                        if isinstance(src.get("enum"), list) and src["enum"]:
                            names = src.get("enumNames") if isinstance(src.get("enumNames"), list) else []
                            for idx_e, ev_v in enumerate(src["enum"]):
                                lbl_e = str(names[idx_e]).strip() if idx_e < len(names) and names[idx_e] else str(ev_v)
                                opts_q.append({"label": lbl_e, "description": ""})
                                l2v[lbl_e] = ev_v

                    if multi and isinstance(fdef.get("items"), dict):
                        _collect_choices(fdef["items"])
                    elif ftype == "boolean":
                        opts_q = [{"label": "是", "description": ""}, {"label": "否", "description": ""}]
                        l2v = {"是": True, "否": False}
                    else:
                        _collect_choices(fdef)

                    label_to_val_map[fname] = l2v
                    hdr_lbl = f"问题 {q_num}" if (fname.startswith("q") and fname[1:].isdigit()) else q_title[:28]
                    qs_norm.append({
                        "id": fname,
                        "header": hdr_lbl,
                        "question": q_title,
                        "options": opts_q,
                        "multi_select": multi,
                        "allow_other": (fname in other_key_map) or (not opts_q),
                    })
                if not qs_norm:
                    msg_q = str(params.get("message") or params.get("prompt") or "请提供你的回答").strip()
                    qs_norm = [{"id": "answer", "header": "Antigravity 询问", "question": msg_q, "options": [], "allow_other": True}]
            else:
                msg_q = str(params.get("message") or params.get("prompt") or "请提供你的回答").strip()
                qs_norm = [{"id": "answer", "header": "Antigravity 询问", "question": msg_q, "options": [], "allow_other": True}]

            req = InteractionRequest(
                request_id=f"agy_q_{rid}",
                kind="question",
                employee_name=employee.name,
                engine="antigravity",
                title="需要你的回答",
                tool_name="ask_question",
                questions=qs_norm,
            )
            ans = _ask_interaction(on_interaction, req, waiting_interaction, last_activity)
            if ans.cancelled or not ans.answers:
                if tcid:
                    _emit_tl({"op": "tool_update", "id": tcid, "status": "denied", "output": "用户取消回答"})
                if method == "elicitation/create":
                    _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"action": "cancel"}})
                else:
                    _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"action": "cancel", "answers": {}}})
            else:
                content_out: dict[str, Any] = {}
                for fname, vals in ans.answers.items():
                    if not vals:
                        continue
                    l2v = label_to_val_map.get(fname) or {}
                    other_k = other_key_map.get(fname)
                    ftype = field_types.get(fname, "string")
                    if ftype == "array":
                        matched = [l2v[v] for v in vals if v in l2v]
                        custom = [v for v in vals if v not in l2v]
                        if matched:
                            content_out[fname] = matched
                        if custom:
                            if other_k:
                                content_out[other_k] = ", ".join(custom)
                            else:
                                content_out.setdefault(fname, []).extend(custom)
                    else:
                        v0 = vals[0]
                        if v0 in l2v:
                            content_out[fname] = l2v[v0]
                        elif other_k:
                            content_out[other_k] = v0
                        elif ftype == "boolean":
                            content_out[fname] = v0.lower() in ("true", "1", "yes", "是")
                        elif ftype in ("integer", "number"):
                            try:
                                content_out[fname] = int(v0) if ftype == "integer" else float(v0)
                            except ValueError:
                                content_out[fname] = v0
                        else:
                            content_out[fname] = v0
                ans_preview = "\n".join(f"• {k}: {v}" for k, v in ans.by_question.items() if v)
                if tcid and ans_preview:
                    _emit_tl({"op": "tool_update", "id": tcid, "status": "done", "output": ans_preview})
                if method == "elicitation/create":
                    _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"action": "accept", "content": content_out}})
                else:
                    _send_raw({
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "action": "accept",
                            "answers": {k: {"answers": list(v)} for k, v in ans.answers.items()},
                            "content": content_out,
                        },
                    })
        else:
            _send_raw({
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            })

    def _handle_notification(method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        upd = params.get("update")
        if not isinstance(upd, dict):
            return
        ut = str(upd.get("sessionUpdate") or "")
        if ut == "agent_message_chunk":
            content = upd.get("content")
            if isinstance(content, dict) and content.get("type", "text") == "text":
                delta = content.get("text")
                if isinstance(delta, str) and delta:
                    if in_thought[0]:
                        in_thought[0] = False
                        _emit_tl({"op": "thinking_done", "id": f"agy_th_{th_seq[0]}"})
                    emit = delta
                    with state_lock:
                        if not collected:
                            emit = emit.lstrip("\n")
                        if emit:
                            collected.append(emit)
                    if emit:
                        _emit_tl({"op": "text_delta", "id": f"agy_txt_{active_prompt_id[0]}", "delta": emit})
                        on_delta(emit)
        elif ut == "agent_thought_chunk":
            content = upd.get("content")
            t_delta = ""
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                t_delta = content["text"]
            elif isinstance(upd.get("text"), str):
                t_delta = upd["text"]
            if t_delta:
                if not in_thought[0]:
                    th_seq[0] += 1
                    in_thought[0] = True
                _emit_tl({"op": "thinking_delta", "id": f"agy_th_{th_seq[0]}", "delta": t_delta})
            on_tool("Antigravity 思考中…")
        elif ut in ("tool_call", "tool_call_update"):
            if in_thought[0]:
                in_thought[0] = False
                _emit_tl({"op": "thinking_done", "id": f"agy_th_{th_seq[0]}"})
            had_tool_or_bg[0] = True
            tcid = str(upd.get("toolCallId") or upd.get("name") or "tool")
            st = str(upd.get("status") or "").lower()
            is_terminal = st in ("completed", "failed", "cancelled", "canceled", "error")
            with state_lock:
                if is_terminal:
                    active_tools.discard(tcid)
                else:
                    active_tools.add(tcid)
                first_seen = tcid not in seen_tools
                if first_seen:
                    seen_tools.add(tcid)
            tool_name = str(upd.get("name") or upd.get("title") or "tool")
            t_params = upd.get("args") if isinstance(upd.get("args"), dict) else (
                upd.get("rawInput") if isinstance(upd.get("rawInput"), dict) else {}
            )
            title = str(upd.get("title") or "")
            step_title, step_detail = format_tool_step(tool_name, t_params, title)
            if ut == "tool_call" or first_seen:
                _emit_tl({"op": "tool_start", "id": tcid, "name": tool_name, "title": step_title, "detail": step_detail})
                on_tool(_format_agy_tool_label(tool_name, t_params, title))
            if is_terminal:
                out_raw = upd.get("error") if st in ("failed", "error") else (upd.get("rawOutput") or upd.get("content"))
                out_s = _extract_generic_text(out_raw) if out_raw is not None else ""
                st_norm = "error" if st in ("failed", "error") else ("denied" if st in ("cancelled", "canceled") else "done")
                _emit_tl({"op": "tool_update", "id": tcid, "title": step_title, "detail": step_detail, "status": st_norm, "output": out_s[:1000]})
            elif step_detail:
                _emit_tl({"op": "tool_update", "id": tcid, "title": step_title, "detail": step_detail, "status": "running"})
            if st in ("failed", "error"):
                raw_err = upd.get("error") or upd.get("rawOutput")
                if isinstance(raw_err, dict):
                    detail = str(raw_err.get("message") or raw_err.get("error") or raw_err)
                elif isinstance(raw_err, str) and raw_err.strip():
                    detail = raw_err.strip()
                else:
                    detail = ""
                if detail:
                    with state_lock:
                        if detail[:300] not in step_errors:
                            step_errors.append(detail[:300])

    def _read_stdout() -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, b""):
                last_activity[0] = time.monotonic()
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" not in msg:
                    rid = msg["id"]
                    with io_lock:
                        waiter = pending_rpcs.pop(rid, None)
                    if waiter is not None:
                        ev, box = waiter
                        box.update(msg)
                        ev.set()
                        continue

                    split_payload: tuple[str, str, str] | None = None
                    with state_lock:
                        res_obj = msg.get("result") if isinstance(msg.get("result"), dict) else {}
                        err_obj = msg.get("error") if isinstance(msg.get("error"), dict) else None
                        usage = res_obj.get("usage") if isinstance(res_obj.get("usage"), dict) else {}
                        tot_tok = usage.get("totalTokens") or usage.get("total_tokens")
                        if isinstance(tot_tok, int) and tot_tok > 0:
                            tokens_meta[0] = f"{tot_tok} tok"

                        if rid in superseded_ids:
                            superseded_ids.discard(rid)
                            turn_txt = "".join(collected).strip()
                            elapsed_s = f"{time.monotonic() - started_at[0]:.1f}s"
                            turn_meta = f"{elapsed_s} · {tokens_meta[0]}" if tokens_meta[0] else elapsed_s
                            collected.clear()
                            tokens_meta[0] = ""
                            started_at[0] = time.monotonic()
                            split_payload = (turn_txt, sid_ref[0], turn_meta)
                        elif rid == active_prompt_id[0]:
                            if err_obj:
                                em = str(err_obj.get("message") or err_obj)
                                if em:
                                    errors.append(em)
                            turn_done.set()

                    if split_payload is not None and on_turn_split is not None:
                        on_turn_split(*split_payload)
                elif "id" in msg and "method" in msg:
                    threading.Thread(
                        target=_handle_server_request,
                        args=(msg["id"], str(msg["method"]), msg.get("params") or {}),
                        daemon=True,
                    ).start()
                elif "method" in msg:
                    _handle_notification(str(msg["method"]), msg.get("params") or {})
        finally:
            with io_lock:
                leftovers = list(pending_rpcs.values())
                pending_rpcs.clear()
            for ev, box in leftovers:
                box.setdefault("error", {"message": "agy acp closed"})
                ev.set()
            turn_done.set()

    err_thread = threading.Thread(target=_read_stderr, daemon=True)
    out_thread = threading.Thread(target=_read_stdout, daemon=True)
    err_thread.start()
    out_thread.start()

    def _graceful_cancel() -> None:
        cur_sid = sid_ref[0]
        if cur_sid:
            _send_raw({
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": cur_sid},
            })
            # Brief grace so `agy acp` cancels active tools and flushes its transcript cleanly
            turn_done.wait(timeout=1.2)
        _close_stdin()

    cancel_token.register_closer(_graceful_cancel)

    stop_watch = threading.Event()
    idle_limit = 0 if timeout <= 0 else max(15, int(timeout))
    tool_grace = 0 if timeout <= 0 else max(timeout * 4, 1800)

    def _watchdog() -> None:
        if idle_limit <= 0:
            return
        while not stop_watch.wait(1.0):
            if cancel_token.cancelled or turn_done.is_set():
                return
            if waiting_interaction[0] > 0:
                last_activity[0] = time.monotonic()
                continue
            with state_lock:
                busy_tool = bool(active_tools) or had_tool_or_bg[0]
            lim = tool_grace if busy_tool else idle_limit
            if time.monotonic() - last_activity[0] >= lim:
                timed_out[0] = True
                _graceful_cancel()
                CancelToken._kill_proc(proc)
                turn_done.set()
                return

    watch_thread = threading.Thread(target=_watchdog, daemon=True)
    watch_thread.start()

    try:
        # 1. ACP initialize handshake (advertise form/url elicitation so `ask_question` pops up natively!)
        ok, _init_resp = _rpc_call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "elicitation": {"form": {}, "url": {}},
                },
                "clientInfo": {"name": "ai-employee-group", "version": "1.0.0"},
            },
            wait_sec=12.0,
        )
        if not ok:
            return None

        # 2. Resume existing conversation or create a new session
        effective_prompt = prompt
        sess_resp: dict[str, Any] = {}
        resumed = False
        if use_resume and session_id:
            ok_r, r_resp = _rpc_call(
                "session/resume",
                {"sessionId": session_id, "cwd": work_path, "mcpServers": []},
                wait_sec=20.0,
            )
            if ok_r and isinstance((r_resp.get("result") or {}).get("sessionId"), str):
                sess_resp = r_resp
                resumed = True
            else:
                effective_prompt = fallback_prompt or prompt

        if not resumed:
            ok_n, n_resp = _rpc_call(
                "session/new",
                {"cwd": work_path, "mcpServers": []},
                wait_sec=20.0,
            )
            if not ok_n:
                err_msg = str(((n_resp.get("error") or {}).get("message")) or "session/new failed")
                return ExecutionResult(text="", session_id=session_id, error=f"Antigravity ACP 创建会话失败: {err_msg}")
            sess_resp = n_resp

        res_data = sess_resp.get("result") if isinstance(sess_resp.get("result"), dict) else {}
        sid = str(res_data.get("sessionId") or session_id or "")
        if not sid:
            return None
        sid_ref[0] = sid

        # 3. Apply configured model, reasoning effort, and execution mode
        avail_models_raw = ((res_data.get("models") or {}).get("availableModels") or [])
        avail_model_ids = {
            str(m.get("modelId")) for m in avail_models_raw if isinstance(m, dict) and m.get("modelId")
        }
        cfg_opts = res_data.get("configOptions") if isinstance(res_data.get("configOptions"), list) else []
        opt_values: dict[str, set[str]] = {}
        for opt in cfg_opts:
            if not isinstance(opt, dict) or not opt.get("id"):
                continue
            vals = {
                str(o.get("value")) for o in (opt.get("options") or [])
                if isinstance(o, dict) and o.get("value") is not None
            }
            opt_values[str(opt["id"])] = vals

        if model:
            if model in avail_model_ids:
                _rpc_call("session/set_model", {"sessionId": sid, "modelId": model}, wait_sec=8.0)
            elif model in opt_values.get("model", set()):
                _rpc_call("session/set_config_option", {"sessionId": sid, "configId": "model", "value": model}, wait_sec=8.0)
            else:
                ok_m, _ = _rpc_call("session/set_model", {"sessionId": sid, "modelId": model}, wait_sec=8.0)
                if not ok_m:
                    _rpc_call("session/set_config_option", {"sessionId": sid, "configId": "model", "value": model}, wait_sec=8.0)

        if effort:
            eff_choices = opt_values.get("thought_level", set())
            if not eff_choices or effort in eff_choices:
                _rpc_call("session/set_config_option", {"sessionId": sid, "configId": "thought_level", "value": effort}, wait_sec=8.0)

        mode_choices = opt_values.get("mode", set())
        target_mode = ""
        if perm == "accept_edit":
            target_mode = "accept-edits"
        elif perm == "plan":
            target_mode = "plan"
        elif perm == "default":
            target_mode = "default"
        elif perm == "full_auto" and "auto" in mode_choices:
            target_mode = "auto"
        if target_mode and (not mode_choices or target_mode in mode_choices):
            _rpc_call("session/set_config_option", {"sessionId": sid, "configId": "mode", "value": target_mode}, wait_sec=8.0)

        # 4. Launch initial prompt asynchronously (do NOT block on response so steering works concurrently!)
        first_id = _next_id()
        with state_lock:
            active_prompt_id[0] = first_id
            started_at[0] = time.monotonic()

        init_blocks = _build_acp_prompt_blocks(effective_prompt, image_paths)
        if not _send_raw({
            "jsonrpc": "2.0",
            "id": first_id,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": init_blocks},
        }):
            return ExecutionResult(text="", session_id=sid, error="Antigravity ACP 发送提示词失败（通道已关闭）")

        # 5. Attach true live mid-turn steering via concurrent `session/prompt`!
        if live_handle is not None:
            def _do_acp_steer(steer_txt: str, steer_imgs: list[str]) -> bool:
                blocks = _build_acp_prompt_blocks(steer_txt, steer_imgs)
                with state_lock:
                    if cancel_token.cancelled or turn_done.is_set() or stdin_closed[0] or proc.poll() is not None:
                        return False
                    new_id = _next_id()
                    old_id = active_prompt_id[0]
                    superseded_ids.add(old_id)
                    active_prompt_id[0] = new_id
                ok_s = _send_raw({
                    "jsonrpc": "2.0",
                    "id": new_id,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": blocks},
                })
                if not ok_s:
                    with state_lock:
                        superseded_ids.discard(old_id)
                        if active_prompt_id[0] == new_id:
                            active_prompt_id[0] = old_id
                    return False
                snippet = " ".join(steer_txt.splitlines()).strip()[:48]
                on_tool(f"⚡ Antigravity 已实时接收插话: {snippet}")
                return True

            live_handle.attach(_do_acp_steer, mode_label="agy_acp")

        # 6. Wait for the latest active prompt to complete (or cancel/timeout)
        while not turn_done.wait(0.25):
            if cancel_token.cancelled:
                break
    finally:
        stop_watch.set()
        if sid_ref[0] and not cancel_token.cancelled and not timed_out[0] and proc.poll() is None:
            try:
                _rpc_call("session/close", {"sessionId": sid_ref[0]}, wait_sec=2.0)
            except Exception:
                pass
        _close_stdin()
        cancel_token.unregister_closer(_graceful_cancel)
        cancel_token.unregister_process(proc)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            CancelToken._kill_proc(proc)
        out_thread.join(timeout=2)
        err_thread.join(timeout=1)
        watch_thread.join(timeout=1)

    with state_lock:
        final_text = "".join(collected).strip()
        tok_str = tokens_meta[0]
        err_list = list(errors)
        s_errs = list(step_errors)
        d_acts = list(denied_actions)
        busy_tool = bool(active_tools) or had_tool_or_bg[0]
        cur_started = started_at[0]

    elapsed = f"{time.monotonic() - cur_started:.1f}s"
    meta_str = f"{elapsed} · {tok_str}" if tok_str else elapsed
    final_sid = sid_ref[0] or session_id
    stderr_text = "".join(stderr_chunks).strip()

    if cancel_token.cancelled:
        return ExecutionResult(text=final_text, session_id=final_sid, meta=meta_str, stopped=True)
    if timed_out[0]:
        lim_shown = tool_grace if busy_tool else idle_limit
        return ExecutionResult(
            text=final_text,
            session_id=final_sid,
            meta=meta_str,
            error=f"Antigravity 无新输出超时（连续 {lim_shown}s 无进展；若长任务耗时更久，可在「设置 → 超时(秒)」设为 0 取消限时）",
        )
    if not final_text and d_acts:
        acts = "、".join(dict.fromkeys(d_acts))
        err_msg = (
            f"Antigravity 非交互模式下工具权限被拒（{acts}），未能生成回复。"
            "请在「AI 员工与引擎配置」中将 Antigravity 的执行权限设为「全自动免确认」后重试"
            "（或在 ~/.gemini/antigravity-cli/settings.json 中配置 permissions.allow 规则）。"
        )
        return ExecutionResult(text="", session_id=final_sid, meta=meta_str, error=err_msg)
    if err_list:
        return ExecutionResult(text=final_text, session_id=final_sid, meta=meta_str, error="\n".join(err_list))
    if not final_text and (s_errs or (proc.returncode not in (0, None) and stderr_text)):
        detail = "\n".join(s_errs) or stderr_text
        return ExecutionResult(text="", session_id=final_sid, meta=meta_str, error=f"Antigravity 未返回内容：{detail[:360]}")

    return ExecutionResult(text=final_text, session_id=final_sid, meta=meta_str)


def _run_antigravity(
    exe: str,
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    extra_dirs: list[str],
    session_id: str,
    use_resume: bool,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    extra_env: dict[str, str] | None = None,
    fallback_prompt: str = "",
    project_binding: str = "",
    image_paths: list[str] | None = None,
    live_handle: LiveTurnHandle | None = None,
    use_stream_input: bool = True,
    on_turn_split: Callable[[str, str, str], None] | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult:
    if cfg.backend == "sdk":
        return _run_antigravity_sdk(employee, prompt, cancel_token, on_delta, on_tool)

    # Prefer `agy acp` (Agent Client Protocol) for true concurrent mid-turn live steering
    # (works even while waiting on background tasks like Colab GPU polling or long commands).
    if use_stream_input:
        acp_res = _run_antigravity_acp(
            exe, employee, cfg, prompt, cwd, extra_dirs, session_id, use_resume,
            timeout, cancel_token, on_delta, on_tool,
            extra_env=extra_env, fallback_prompt=fallback_prompt,
            image_paths=image_paths, live_handle=live_handle,
            on_turn_split=on_turn_split,
            on_timeline=on_timeline, on_interaction=on_interaction,
        )
        if acp_res is not None:
            return acp_res

    # Fallback: legacy headless print mode. Do NOT attach `live_handle` here because
    # `agy --input-format stream-json` only reads stdin after the current turn emits `result`
    # and cannot steer an active turn or background task; leaving `live_handle` unattached
    # lets the orchestrator cleanly fall back to cancel + resume steering instead of silently stalling.
    send_via_stdin = len(prompt) > 8000
    args = [
        "-p",
        "请阅读标准输入中的对话上下文与需求，直接给出回复。" if send_via_stdin else prompt,
        "--output-format",
        "stream-json",
    ]
    model = (employee.model or cfg.default_model).strip()
    if model:
        args.extend(["--model", model])

    effort = (employee.reasoning_effort or "").strip()
    if effort:
        args.extend(["--effort", effort])

    perm = (employee.permission_mode or cfg.permission_mode or "full_auto").strip()
    if perm == "full_auto":
        args.append("--dangerously-skip-permissions")
    elif perm == "accept_edit":
        args.extend(["--mode", "accept-edits"])
    elif perm == "plan":
        args.extend(["--mode", "plan"])

    for d in extra_dirs:
        if d and os.path.isdir(d):
            args.extend(["--add-dir", d])

    used_project_flag = False
    if use_resume and session_id:
        args.extend(["--conversation", session_id])
    elif project_binding:
        args.extend(["--project", project_binding])
        used_project_flag = True

    args.extend(_split_extra_args(cfg.extra_args))
    args.extend(_split_extra_args(employee.extra_args))

    cmd = _wrap_command(exe, args)
    collected: list[str] = []
    streamed_any = False
    new_session = session_id
    fallback_result = ""
    errors: list[str] = []
    step_errors: list[str] = []
    denied_actions: list[str] = []
    tokens_meta = ""
    active_steps: set[str] = set()
    had_tool_or_bg = [False]
    started_at = time.monotonic()

    def handle_line(line: str, ctrl: _BiStreamCtrl | None = None) -> None:
        nonlocal streamed_any, new_session, fallback_result, tokens_meta
        if ctrl is not None:
            ctrl.cancel_scheduled_close()
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            collected.append(line + "\n")
            on_delta(line + "\n")
            streamed_any = True
            return

        if not isinstance(ev, dict):
            return
        for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
            if isinstance(ev.get(key), str) and ev[key]:
                new_session = ev[key]

        ev_type = str(ev.get("event") or ev.get("type") or "").lower()

        # agy 1.5.x native stream-json schema: {"event": "step_update", "step_update": {...}}
        if ev_type == "step_update" and isinstance(ev.get("step_update"), dict):
            su = ev["step_update"]
            if isinstance(su.get("conversation_id"), str) and su["conversation_id"]:
                new_session = su["conversation_id"]
            st_type = str(su.get("step_type") or "").lower()
            st_state = str(su.get("state") or su.get("status") or "").upper()
            tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}

            if su.get("thought_delta") or "think" in st_type or "thought" in st_type:
                th_d = str(su.get("thought_delta") or "")
                if th_d and on_timeline is not None:
                    on_timeline({"op": "thinking_delta", "id": "agy_leg_th", "delta": th_d})
                on_tool("Antigravity 思考中…")
            if st_type == "agent_response":
                delta_txt = su.get("text_delta")
                if isinstance(delta_txt, str) and delta_txt:
                    collected.append(delta_txt)
                    if on_timeline is not None:
                        on_timeline({"op": "text_delta", "id": "agy_leg_txt", "delta": delta_txt})
                    on_delta(delta_txt)
                    streamed_any = True
            elif st_type not in ("", "user_input"):
                had_tool_or_bg[0] = True
                sid = str(su.get("step_index") if su.get("step_index") is not None else (su.get("id") or st_type))
                done_state = st_state in ("DONE", "COMPLETED", "ERROR", "FAILED", "CANCELED", "CANCELLED")
                if done_state:
                    active_steps.discard(sid)
                else:
                    active_steps.add(sid)

                tool_name = str(su.get("tool_name") or tool_info.get("name") or su.get("name") or st_type)
                params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
                step_title, step_detail = format_tool_step(tool_name, params)
                if on_timeline is not None:
                    if done_state:
                        st_n = "error" if st_state in ("ERROR", "FAILED") else ("denied" if st_state in ("CANCELED", "CANCELLED") else "done")
                        on_timeline({"op": "tool_update", "id": sid, "title": step_title, "detail": step_detail, "status": st_n})
                    else:
                        on_timeline({"op": "tool_start", "id": sid, "name": tool_name, "title": step_title, "detail": step_detail})
                cmd_line = str(params.get("CommandLine") or params.get("command") or "").strip()
                path_arg = str(
                    params.get("Path")
                    or params.get("file_path")
                    or params.get("TargetFile")
                    or params.get("AbsolutePath")
                    or params.get("DirectoryPath")
                    or params.get("SearchPath")
                    or ""
                ).strip()
                query_arg = str(params.get("Query") or params.get("query") or params.get("Pattern") or "").strip()
                if cmd_line:
                    on_tool(f"执行命令: {cmd_line[:80]}")
                elif path_arg:
                    short_name = Path(path_arg).name or path_arg
                    action_map = {
                        "read_file": "读取文件",
                        "view_file": "读取文件",
                        "edit_file": "编辑文件",
                        "write_file": "写入文件",
                        "write_to_file": "写入文件",
                        "list_dir": "浏览目录",
                        "find_by_name": "查找文件",
                        "grep_search": "检索内容",
                    }
                    verb = action_map.get(tool_name.lower(), tool_name)
                    on_tool(f"{verb}: {short_name[:60]}")
                elif query_arg:
                    on_tool(f"检索: {query_arg[:60]}")
                else:
                    on_tool(f"执行步骤: {tool_name}")

            # Record tool / step error details (reported if turn yields no final reply)
            raw_err = su.get("error") or tool_info.get("error")
            if st_state == "ERROR" or raw_err:
                if isinstance(raw_err, dict):
                    detail = str(raw_err.get("message") or raw_err.get("detail") or raw_err.get("type") or raw_err)
                elif raw_err:
                    detail = str(raw_err)
                else:
                    detail = f"步骤 {su.get('tool_name') or st_type} 执行失败"
                if detail and detail not in step_errors:
                    step_errors.append(detail[:300])
            return

        # agy 1.5.x native result event: {"event": "result", "result": {"status": "SUCCESS", "response": "...", ...}}
        if ev_type == "result":
            active_steps.clear()
            res_obj = ev.get("result")
            if isinstance(res_obj, dict):
                if isinstance(res_obj.get("conversation_id"), str) and res_obj["conversation_id"]:
                    new_session = res_obj["conversation_id"]
                status = str(res_obj.get("status") or "").upper()
                if status and status not in ("SUCCESS", "OK"):
                    err_msg = str(res_obj.get("error") or res_obj.get("message") or f"Antigravity 状态: {status}")
                    errors.append(err_msg)
                denied = res_obj.get("denied_actions")
                if isinstance(denied, list):
                    for item in denied:
                        if isinstance(item, dict):
                            lbl = str(item.get("display_name") or item.get("action") or "").strip()
                            if lbl:
                                denied_actions.append(lbl)
                        elif item:
                            denied_actions.append(str(item))
                resp_txt = res_obj.get("response") or res_obj.get("text")
                if isinstance(resp_txt, str) and resp_txt:
                    fallback_result = resp_txt
                usage = res_obj.get("usage")
                if isinstance(usage, dict) and usage.get("total_tokens"):
                    tokens_meta = f"{usage['total_tokens']} tok"
            else:
                txt = _extract_generic_text(res_obj or ev.get("response") or ev.get("text"))
                if txt:
                    fallback_result = txt
            if ctrl is not None:
                if ctrl.pending_steers > 0:
                    ctrl.pending_steers -= 1
                    turn_txt = "".join(collected).strip() or fallback_result.strip()
                    elapsed_s = f"{time.monotonic() - started_at:.1f}s"
                    turn_meta = f"{elapsed_s} · {tokens_meta}" if tokens_meta else elapsed_s
                    if on_turn_split is not None:
                        collected.clear()
                        fallback_result = ""
                        tokens_meta = ""
                        need_turn_sep[0] = False
                        started_at = time.monotonic()
                        on_turn_split(turn_txt, new_session, turn_meta)
                    streamed_any = False
                    had_tool_or_bg[0] = False
                    ctrl.schedule_close_if_idle(15.0)
                else:
                    ctrl.close_stdin()
            return

        if ev_type == "init":
            return

        if "error" in ev_type or ev.get("is_error"):
            err_msg = str(ev.get("error") or ev.get("message") or ev.get("result") or line)
            errors.append(err_msg)
            return
        if "tool" in ev_type:
            had_tool_or_bg[0] = True
            tname = ev.get("name") or ev.get("tool") or (ev.get("tool_call") or {}).get("name") or "tool"
            on_tool(f"调用工具: {tname}")
            return
        if "thought" in ev_type or "thinking" in ev_type:
            on_tool("Antigravity 思考中…")
            return

        chunk = _extract_generic_text(ev.get("delta") or ev.get("text") or ev.get("content") or ev.get("message"))
        if chunk:
            collected.append(chunk)
            on_delta(chunk)
            streamed_any = True

    # Long background commands (e.g., Colab GPU inference, builds, subagents) emit zero stream-json lines
    # while waiting for task completion; grant an extended 30-minute tool/background grace window.
    tool_grace = 0 if timeout <= 0 else max(timeout * 4, 1800)
    code, stderr_text, timed_out = _run_subprocess_stream(
        cmd,
        prompt if send_via_stdin else "",
        cwd,
        timeout,
        cancel_token,
        lambda ln: handle_line(ln, None),
        extra_env=extra_env,
        is_tool_active=lambda: bool(active_steps) or had_tool_or_bg[0],
        tool_idle_limit=tool_grace,
    )

    elapsed = f"{time.monotonic() - started_at:.1f}s"
    meta_str = f"{elapsed} · {tokens_meta}" if tokens_meta else elapsed
    if cancel_token.cancelled:
        return ExecutionResult(text="".join(collected).strip(), session_id=new_session, meta=meta_str, stopped=True)
    if timed_out:
        lim_shown = tool_grace if (bool(active_steps) or had_tool_or_bg[0]) else timeout
        return ExecutionResult(
            text="".join(collected).strip(),
            session_id=new_session,  # Preserve agy conversation ID so next message resumes instead of restarting!
            meta=meta_str,
            error=f"Antigravity 无新输出超时（连续 {lim_shown}s 无进展；若长任务耗时更久，可在「设置 → 超时(秒)」设为 0 取消限时）",
        )

    final_text = "".join(collected).strip()
    if not final_text and fallback_result:
        final_text = fallback_result.strip()
        on_delta(final_text)

    if not final_text and denied_actions:
        acts = "、".join(dict.fromkeys(denied_actions))
        err_msg = (
            f"Antigravity 非交互模式下工具权限被拒（{acts}），未能生成回复。"
            "请在「AI 员工与引擎配置」中将 Antigravity 的执行权限设为「全自动免确认」后重试"
            "（或在 ~/.gemini/antigravity-cli/settings.json 中配置 permissions.allow 规则）。"
        )
        return ExecutionResult(text="", session_id=new_session, meta=meta_str, error=err_msg)

    if code != 0 or errors:
        if use_resume and session_id and not final_text:
            return _run_antigravity(
                exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool, extra_env=extra_env,
                project_binding=project_binding, image_paths=image_paths,
                live_handle=live_handle, use_stream_input=False,
            )
        if used_project_flag and not final_text:
            return _run_antigravity(
                exe, employee, cfg, prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool, extra_env=extra_env,
                project_binding="", image_paths=image_paths,
                live_handle=live_handle, use_stream_input=False,
            )
        err = "\n".join(errors) or stderr_text or f"Antigravity (agy) 退出码 {code}"
        return ExecutionResult(text=final_text, session_id=new_session, meta=meta_str, error=err)

    if not final_text and (step_errors or stderr_text.strip()):
        if use_resume and session_id:
            return _run_antigravity(
                exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool, extra_env=extra_env,
                project_binding=project_binding, image_paths=image_paths,
                live_handle=live_handle, use_stream_input=False,
            )
        if used_project_flag:
            return _run_antigravity(
                exe, employee, cfg, prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool, extra_env=extra_env,
                project_binding="", image_paths=image_paths,
                live_handle=live_handle, use_stream_input=False,
            )
        detail = "\n".join(step_errors) or stderr_text.strip()
        return ExecutionResult(text="", session_id=new_session, meta=meta_str, error=f"Antigravity 未返回内容：{detail[:360]}")

    return ExecutionResult(text=final_text, session_id=new_session if final_text else "", meta=meta_str)


def _run_custom(
    employee: Employee,
    cfg: EngineConfig,
    prompt: str,
    cwd: str,
    timeout: int,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
) -> ExecutionResult:
    tpl = (employee.extra_args or cfg.custom_template or "").strip()
    if not tpl and cfg.executable:
        tpl = f'"{cfg.executable}"'
    if not tpl:
        return ExecutionResult(text="", error="尚未配置自定义 CLI 命令模板，请在「AI 员工团队」中填写。")

    model = (employee.model or cfg.default_model).strip()
    rendered = tpl.replace("{cwd}", cwd).replace("{model}", model)
    send_stdin = "{prompt}" not in rendered
    if not send_stdin:
        rendered = rendered.replace("{prompt}", prompt)

    try:
        parts = shlex.split(rendered, posix=(sys.platform != "win32"))
    except ValueError as exc:
        return ExecutionResult(text="", error=f"自定义命令模板解析失败: {exc}")

    if not parts:
        return ExecutionResult(text="", error="自定义命令为空。")

    cmd = _wrap_command(parts[0], parts[1:])
    collected: list[str] = []
    started_at = time.monotonic()

    def handle_line(line: str) -> None:
        collected.append(line + "\n")
        on_delta(line + "\n")

    code, stderr_text, timed_out = _run_subprocess_stream(
        cmd, prompt if send_stdin else "", cwd, timeout, cancel_token, handle_line
    )
    elapsed = f"{time.monotonic() - started_at:.1f}s"
    text = "".join(collected).strip()
    if cancel_token.cancelled:
        return ExecutionResult(text=text, meta=elapsed, stopped=True)
    if timed_out:
        return ExecutionResult(text=text, meta=elapsed, error=f"自定义 CLI 无新输出超时（连续 {timeout}s 无进展）")
    if code != 0:
        return ExecutionResult(text=text, meta=elapsed, error=stderr_text or f"命令退出码 {code}")
    return ExecutionResult(text=text, meta=elapsed)


def _run_simulated(
    employee: Employee,
    user_latest: str,
    cwd: str,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    live_handle: LiveTurnHandle | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult:
    """Explicit opt-in simulation mode for testing (supports live mid-turn steer for CLI engines)."""
    engine_label = ENGINE_META.get(employee.engine, {}).get("label", employee.engine)
    steered_msgs: list[str] = []
    if live_handle is not None and employee.engine in ("codex", "claude", "antigravity"):
        def _sim_inject(txt: str, _imgs: list[str]) -> bool:
            if cancel_token.cancelled:
                return False
            steered_msgs.append(txt)
            on_tool(f"⚡ 模拟实时插话: {txt[:40]}")
            return True

        live_handle.attach(_sim_inject, mode_label=f"{employee.engine}_sim_live")

    def _emit_tl(ev_obj: dict[str, Any]) -> None:
        if on_timeline is not None:
            on_timeline(ev_obj)

    try:
        snippet = user_latest.strip().replace("\n", " ")[:48]
        _emit_tl({"op": "thinking_delta", "id": "sim_th_1", "delta": f"正在分析需求「{snippet}」，检查项目目录 {Path(cwd).name or cwd} 中的上下文文件。"})
        time.sleep(0.12)
        _emit_tl({"op": "thinking_done", "id": "sim_th_1"})
        step_title = f"读取  {Path(cwd).name or cwd}"
        _emit_tl({"op": "tool_start", "id": "sim_t_1", "name": "Read", "title": step_title, "detail": cwd})
        on_tool(f"模拟读取工作区: {Path(cwd).name or cwd}")
        time.sleep(0.18)
        _emit_tl({"op": "tool_update", "id": "sim_t_1", "status": "done", "output": f"工作目录已就绪: {cwd}"})
        if cancel_token.cancelled:
            return ExecutionResult(text="", stopped=True, simulated=True)

        reply = (
            f"收到「{snippet}」（模拟演示模式 · {employee.name} / {engine_label}）。\n"
            f"关闭「软件设置」中的模拟演示开关后将直接调用真实引擎。"
        )
        acc: list[str] = []
        for idx in range(0, len(reply), 6):
            if cancel_token.cancelled:
                return ExecutionResult(text="".join(acc), stopped=True, simulated=True)
            chunk = reply[idx:idx + 6]
            acc.append(chunk)
            _emit_tl({"op": "text_delta", "id": "sim_txt_1", "delta": chunk})
            on_delta(chunk)
            time.sleep(0.02)

        while steered_msgs and not cancel_token.cancelled:
            s_txt = steered_msgs.pop(0).strip().replace("\n", " ")[:48]
            extra = f"\n\n[已按实时插话调整] {s_txt}"
            acc.append(extra)
            _emit_tl({"op": "text_delta", "id": "sim_txt_1", "delta": extra})
            on_delta(extra)
            time.sleep(0.05)

        return ExecutionResult(text="".join(acc), meta="模拟演示", simulated=True)
    finally:
        if live_handle is not None:
            live_handle.detach()


def run_employee_turn(
    employee: Employee,
    settings: AppSettings,
    prompt: str,
    user_latest: str,
    cwd: str,
    session_id: str,
    cancel_token: CancelToken,
    on_delta: Callable[[str], None],
    on_tool: Callable[[str], None],
    extra_dirs: list[str] | None = None,
    fallback_prompt: str = "",
    image_paths: list[str] | None = None,
    project_binding: str = "",
    live_handle: LiveTurnHandle | None = None,
    on_turn_split: Callable[[str, str, str], None] | None = None,
    on_timeline: Callable[[dict[str, Any]], None] | None = None,
    on_interaction: Callable[[InteractionRequest], InteractionResponse] | None = None,
) -> ExecutionResult:
    """Execute one turn for an AI employee via its configured engine."""
    try:
        cwd = _validate_workdir(cwd)
    except WorkdirUnavailableError as exc:
        return ExecutionResult(text="", error=str(exc))

    if settings.simulation_mode:
        return _run_simulated(
            employee, user_latest, cwd, cancel_token, on_delta, on_tool,
            live_handle=live_handle, on_timeline=on_timeline, on_interaction=on_interaction,
        )

    cfg = settings.engines.get(employee.engine) or EngineConfig(engine=employee.engine)
    raw_timeout = int(settings.timeout_seconds or 0)
    timeout = max(30, raw_timeout) if raw_timeout > 0 else 0
    use_resume = bool(settings.use_session_resume)
    dirs = [d for d in (extra_dirs or []) if d and os.path.isdir(d)]

    if employee.engine == "custom":
        return _run_custom(employee, cfg, prompt, cwd, timeout, cancel_token, on_delta)

    if employee.engine == "antigravity" and cfg.backend == "sdk":
        if importlib.util.find_spec("google.antigravity") is None:
            return ExecutionResult(
                text="",
                error="当前 Antigravity 后端设为 Python SDK，但尚未安装 `google-antigravity`。\n可执行 `pip install google-antigravity`，或在「AI 员工团队」切回 `agy` CLI。",
            )
        return _run_antigravity(
            "", employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
            live_handle=live_handle, on_timeline=on_timeline, on_interaction=on_interaction,
        )

    exe, _src = resolve_executable(employee.engine, cfg.executable, allow_powershell=True)
    if not exe:
        if employee.engine == "antigravity":
            app_exe, _ = find_antigravity_app()
            if app_exe:
                return ExecutionResult(
                    text="",
                    error=(
                        f"已检测到本机 Antigravity App（{app_exe}），但桌面 App 为 Electron GUI，无法直接无头传参调用。\n"
                        f"如需自动调用 Antigravity，请在 PowerShell 安装官方 agy CLI：\n"
                        f"irm https://antigravity.google/cli/install.ps1 | iex\n"
                        f"安装后在「AI 员工团队」点击「重新检测本机配置」即可自动识别。"
                    ),
                )
        hint = ENGINE_META.get(employee.engine, {}).get("install_hint", "请先安装对应 CLI 工具")
        label = ENGINE_META.get(employee.engine, {}).get("label", employee.engine)
        return ExecutionResult(
            text="",
            error=(
                f"未在系统中检测到 {label} 可执行文件。\n"
                f"{hint}\n"
                f"可在左侧「AI 员工团队」检查路径，或在「软件设置」开启模拟演示模式。"
            ),
        )

    proxy_env = _proxy_env(resolve_effective_proxy(settings, employee.engine))

    try:
        if employee.engine == "claude":
            want_interactive = (cfg.backend or "interactive") != "cli"
            if want_interactive and _has_winpty():
                return _run_claude_interactive(
                    exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token,
                    on_delta, on_tool, extra_env=proxy_env, fallback_prompt=fallback_prompt,
                    live_handle=live_handle, on_turn_split=on_turn_split,
                    on_timeline=on_timeline, on_interaction=on_interaction,
                )
            return _run_claude(
                exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
                extra_env=proxy_env, fallback_prompt=fallback_prompt, live_handle=live_handle,
                on_turn_split=on_turn_split, on_timeline=on_timeline, on_interaction=on_interaction,
            )
        if employee.engine == "codex":
            return _run_codex(
                exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
                extra_env=proxy_env, fallback_prompt=fallback_prompt, image_paths=image_paths, live_handle=live_handle,
                on_turn_split=on_turn_split, on_timeline=on_timeline, on_interaction=on_interaction,
            )
        if employee.engine == "antigravity":
            return _run_antigravity(
                exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
                extra_env=proxy_env, fallback_prompt=fallback_prompt, project_binding=project_binding,
                image_paths=image_paths, live_handle=live_handle, on_turn_split=on_turn_split,
                on_timeline=on_timeline, on_interaction=on_interaction,
            )
        if employee.engine == "deepseek":
            return _run_deepseek(
                exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
                extra_env=proxy_env, fallback_prompt=fallback_prompt, on_timeline=on_timeline,
                on_interaction=on_interaction,
            )
    except WorkdirUnavailableError as exc:
        return ExecutionResult(text="", error=str(exc))

    return ExecutionResult(text="", error=f"不支持的引擎类型: {employee.engine}")
