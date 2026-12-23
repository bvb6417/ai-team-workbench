"""Read account quota through each provider's local CLI, without starting a model turn."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
import re
import subprocess
import tempfile
import threading

from .engines import (
    CREATE_NO_WINDOW, CancelToken, _proxy_env, _wrap_command,
    resolve_effective_proxy, resolve_executable,
)
from .models import AppSettings
from .external_history import _codex_home


@dataclass(frozen=True)
class QuotaWindow:
    group: str
    window: str
    remaining: str
    percent: float | None
    reset: str


@dataclass(frozen=True)
class QuotaReport:
    source: str
    windows: list[QuotaWindow]

    def mobile_payload(self) -> dict:
        # Earlier Android clients read the text field.
        lines = [self.source]
        for row in self.windows:
            reset = f" · {row.reset}" if row.reset else ""
            lines.append(f"{row.group} · {row.window}剩余 {row.remaining}{reset}")
        return {"ok": True, "text": "\n".join(lines), **asdict(self)}


def _reset_label(value: str | int | None) -> str:
    if not value:
        return ""
    stamp = (datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
             if isinstance(value, str) else value)
    if stamp <= 0:
        return ""
    return datetime.fromtimestamp(stamp).strftime("%m-%d %H:%M 重置")


def _codex_rows(result: dict) -> list[QuotaWindow]:
    buckets = result.get("rateLimitsByLimitId") or {"codex": result.get("rateLimits")}
    rows = []
    for key, bucket in buckets.items():
        if not bucket:
            continue
        name = bucket.get("limitName") or key
        for field, default in (("primary", "主窗口"), ("secondary", "次窗口")):
            window = bucket.get(field)
            if not window or window.get("usedPercent") is None:
                continue
            minutes = window.get("windowDurationMins")
            label = {300: "5 小时", 10080: "每周"}.get(minutes, f"{minutes} 分钟" if minutes else default)
            left = max(0., min(100., 100 - window["usedPercent"]))
            rows.append(QuotaWindow(name, label, f"{left:g}%", left, _reset_label(window.get("resetsAt"))))
    return rows


def _codex_usage(exe: str, env: dict, token: CancelToken) -> list[QuotaWindow]:
    init = {"id": 1, "method": "initialize", "params": {
        "clientInfo": {"name": "ai_team_workbench", "version": "1.0"}}}
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        _wrap_command(exe, ["app-server"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=errors, env={**os.environ, **env}, creationflags=CREATE_NO_WINDOW,
    ) as proc:
        token.register_process(proc)

        def send(request):
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", **request}) + "\n").encode())
            proc.stdin.flush()

        try:
            send(init)
            for line in proc.stdout:
                event = json.loads(line)
                if event.get("id") not in (1, 2) or "method" in event:
                    continue
                if "error" in event:
                    raise ValueError(str(event["error"].get("message") or "Codex 额度请求失败")[:250])
                if event["id"] == 2:
                    return _codex_rows(event["result"])
                send({"method": "initialized"})
                send({"id": 2, "method": "account/rateLimits/read", "params": {}})
        finally:
            token.unregister_process(proc)
            if proc.poll() is None:
                CancelToken._kill_proc(proc)
        errors.seek(0)
        stderr = errors.read().decode("utf-8", errors="replace")
        if "os error 5" in stderr or "Permission denied" in stderr:
            raise ValueError("Codex 无法访问本机配置目录，请检查该目录的读写权限")
        raise ValueError("Codex 未返回额度，请检查本机 Codex 版本与登录状态")


def _codex_session_snapshot() -> QuotaReport | None:
    """Read quota events from bounded tails of recent local rollouts; never display chat text."""
    sessions = _codex_home() / "sessions"
    files = sorted(sessions.glob("*/*/*/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime,
                   reverse=True)
    latest = None
    rows = []
    for path in files[:12]:
        with path.open("rb") as stream:
            offset = max(0, path.stat().st_size - 512 * 1024)
            stream.seek(offset)
            if offset:
                stream.readline(512 * 1024)
            lines = stream.readlines()
        for line in reversed(lines):
            if b'"rate_limits"' not in line:
                continue
            try:
                event = json.loads(line)
                payload = event.get("payload", {})
                if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                    continue
                limits = payload["rate_limits"]
                bucket = {"limitName": limits.get("limit_name")}
                for key in ("primary", "secondary"):
                    window = limits.get(key) or {}
                    bucket[key] = {"usedPercent": window.get("used_percent"),
                                   "windowDurationMins": window.get("window_minutes"),
                                   "resetsAt": window.get("resets_at")}
                found = _codex_rows({"rateLimitsByLimitId": {limits.get("limit_id") or "codex": bucket}})
                stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).astimezone()
            except (ValueError, KeyError, AttributeError, TypeError):
                continue
            if found:
                if latest is None or stamp > latest:
                    latest, rows = stamp, found
                break
    if latest:
        return QuotaReport(f"实时查询不可用 · 本机会话记录 · {latest:%m-%d %H:%M}", rows)
    return None


def _agy_usage(exe: str, env: dict, token: CancelToken) -> list[QuotaWindow]:
    cmd = _wrap_command(exe, ["usage", "--json"])
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, env={**os.environ, **env},
                          creationflags=CREATE_NO_WINDOW) as proc:
        token.register_process(proc)
        try:
            output, _ = proc.communicate()
        finally:
            token.unregister_process(proc)
        if proc.returncode:
            raise ValueError("请确认 agy 版本 ≥ 1.5.22，并使用订阅账号登录")
    data = json.loads(output)
    if data.get("status") != "SUCCESS":
        raise ValueError(str(data.get("response") or "Antigravity 额度请求失败")[:250])
    # The CLI's text table also supports count-based limits.
    rows = []
    for line in data["response"].splitlines():
        fields = line.split("\t")
        if len(fields) == 4:
            group, label, left, reset = fields
            label = {"Weekly Limit Remaining": "每周",
                     "Five Hour Limit Remaining": "5 小时"}.get(label, label)
            match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", left.strip())
            percent = min(100., float(match[1])) if match else None
            rows.append(QuotaWindow(group, label, left, percent, _reset_label(reset)))
    return rows


def query_quota(engine: str, settings: AppSettings, token: CancelToken) -> QuotaReport:
    reader = {"codex": _codex_usage, "antigravity": _agy_usage}[engine]
    exe, _ = resolve_executable(engine, settings.engines[engine].executable, allow_powershell=True)
    if not exe:
        raise ValueError("未找到本机 CLI，请检查引擎设置")
    env = _proxy_env(resolve_effective_proxy(settings, engine))
    timed_out = threading.Event()

    def expire():
        timed_out.set()
        token.cancel()

    timer = threading.Timer(35, expire)
    timer.daemon = True
    timer.start()
    try:
        try:
            rows = reader(exe, env, token)
        finally:
            timer.cancel()
        if timed_out.is_set():
            raise ValueError("额度查询超时")
        if not rows:
            raise ValueError("当前账号未返回额度窗口")
    except (ValueError, OSError) as exc:
        if token.cancelled and not timed_out.is_set():
            raise ValueError("已取消查询") from exc
        if engine == "codex":
            snapshot = _codex_session_snapshot()
            if snapshot:
                return snapshot
        if timed_out.is_set():
            raise ValueError("额度查询超时，请检查代理或稍后重试") from exc
        raise
    if token.cancelled:
        raise ValueError("已取消查询")
    return QuotaReport(f"实时额度 · {datetime.now():%H:%M:%S}", rows)
