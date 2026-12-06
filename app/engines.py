"""CLI/App/config auto-detection and streaming execution adapters for Antigravity, Codex, Claude Code, and DeepSeek Harness CLI."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import importlib.util
import json
import mimetypes
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]
from typing import Callable

from .models import DEEPSEEK_MODELS, ENGINE_META, AppSettings, Employee, EngineConfig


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

    def efforts_for_model(self, model: str) -> list[str]:
        m = (model or "").strip() or self.default_model
        if m and m in self.model_efforts:
            return list(self.model_efforts[m])
        return list(self.efforts)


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
                    check=False,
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


def detect_antigravity_vbs_proxy() -> str:
    """Auto-detect PROXY_URL / HTTPS_PROXY from any launcher .vbs beside Antigravity.exe."""
    app_exe, _ = find_antigravity_app()
    if not app_exe:
        return ""
    app_dir = Path(app_exe).parent
    try:
        vbs_files = sorted(app_dir.glob("*.vbs"))
    except OSError:
        return ""
    for vf in vbs_files:
        try:
            txt = vf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for pat in (
            r'PROXY_URL\s*=\s*"([^"]+)"',
            r'HTTPS_PROXY["\']?\)\s*=\s*"([^"]+)"',
            r'--proxy-server=(?:"([^"]+)"|([^\s"]+))',
        ):
            m = re.search(pat, txt, flags=re.IGNORECASE)
            if m:
                val = (m.group(1) or (m.group(2) if m.lastindex and m.lastindex >= 2 else "") or "").strip()
                if val and "://" in val:
                    return val
    return ""


def resolve_effective_proxy(settings: AppSettings | None, engine: str) -> str:
    """Resolve effective proxy URL for CLI subprocesses (explicit setting, or auto-inherit .vbs proxy launcher for agy)."""
    explicit = (getattr(settings, "proxy_url", "") or "").strip() if settings is not None else ""
    if explicit:
        return explicit
    if engine == "antigravity":
        return detect_antigravity_vbs_proxy()
    return ""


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
            Path(r"D:\DeepSeek Harness"),
            local / "Programs" / "DeepSeek Harness",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "DeepSeek Harness",
            Path(r"E:\DeepSeek Harness"),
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
        return DetectionResult(
            engine=engine,
            available=True,
            path=exe,
            version=f"{prefix}{ver}".strip() if ver else ("Codex App 内置 CLI" if src == "Codex App" else "CLI 已就绪"),
            backend="cli",
            app_detected=(src == "Codex App"),
            app_path=exe if src == "Codex App" else "",
            source_label=src or "CLI",
            note=(f"{prefix}{ver}".strip() if ver else f"{src or 'CLI'} 已就绪"),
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
    work_path = cwd if cwd and os.path.isdir(cwd) else os.getcwd()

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
    live_handle: LiveTurnHandle | None = None,
    steer_formatter: Callable[[str, list[str]], str] | None = None,
    on_steer_sent: Callable[[str], None] | None = None,
    mode_label: str = "live",
) -> tuple[int, str, bool]:
    """Run a bidirectional NDJSON CLI process keeping stdin open for live mid-turn steering."""
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    work_path = cwd if cwd and os.path.isdir(cwd) else os.getcwd()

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
) -> ExecutionResult:
    """Run DeepSeek Harness CLI (`dsh --profile headless --json`) with local credentials, streaming, and session resume."""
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

    # Overlay patch re-enables local Harness credentials store and applies selected model/effort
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
    patch_yaml = "\n".join(patch_lines) + "\n"

    patch_path = ""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".yml", prefix="dsh_patch_", delete=False, encoding="utf-8") as tf:
            tf.write(patch_yaml)
            patch_path = tf.name
    except OSError as exc:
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
        dsh_args = [
            "--profile", "headless",
            "--patch", patch_path,
            "--permission-mode", dsh_perm,
            "--approval-policy", "never",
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
                    on_tool(f"DeepSeek 深度思考（{len(t_txt.strip())} 字）")
            elif ev_type == "tool_call":
                cid = str(ev.get("callId") or "")
                if cid:
                    active_tools.add(cid)
                on_tool(_format_dsh_tool_call(str(ev.get("tool") or ""), ev.get("input")))
            elif ev_type == "tool_result":
                cid = str(ev.get("callId") or "")
                active_tools.discard(cid)
                if ev.get("status") == "error":
                    err_obj = ev.get("error")
                    err_s = err_obj.get("message", "") if isinstance(err_obj, dict) else str(err_obj or "")
                    if err_s:
                        on_tool(f"工具返回异常: {err_s[:52]}")
            elif ev_type == "text":
                chunk = ev.get("text")
                if isinstance(chunk, str) and chunk:
                    sep = "\n\n" if (streamed_parts and not streamed_parts[-1].endswith("\n") and not chunk.startswith("\n")) else ""
                    piece = sep + chunk
                    streamed_parts.append(piece)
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
        if patch_path:
            try:
                os.unlink(patch_path)
            except OSError:
                pass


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
) -> ExecutionResult:
    args = [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
    ]
    if use_stream_input:
        args.extend(["--input-format", "stream-json", "--replay-user-messages"])

    model = (employee.model or cfg.default_model).strip()
    if model:
        args.extend(["--model", model])

    effort = (employee.reasoning_effort or "").strip()
    if effort:
        args.extend(["--effort", effort])

    perm = (employee.permission_mode or cfg.permission_mode or "default").strip()
    if perm == "accept_edit":
        args.extend(["--permission-mode", "acceptEdits"])
    elif perm == "plan":
        args.extend(["--permission-mode", "plan"])
    elif perm == "full_auto":
        args.append("--dangerously-skip-permissions")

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
    started_at = time.monotonic()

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
            on_delta(line + "\n")
            streamed_any = True
            return

        if not isinstance(ev, dict):
            return
        if isinstance(ev.get("session_id"), str) and ev["session_id"]:
            new_session = ev["session_id"]

        ev_type = ev.get("type", "")
        if ev_type == "user":
            # Tool result or replayed user/steered message
            active_tools.clear()
            if _is_replayed_user_text(ev):
                if not saw_initial_user[0]:
                    saw_initial_user[0] = True
                elif ctrl is not None and ctrl.pending_steers > 0:
                    # Claude merged the mid-turn steer directly into the active turn:
                    # split the bubble right here so the steered reply appears BELOW the user's steer message
                    # and consume pending_steers so the upcoming `result` closes cleanly without a 15s stall.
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
            if itype == "content_block_delta":
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    chunk = str(delta["text"])
                    if need_turn_sep[0]:
                        need_turn_sep[0] = False
                        chunk = "\n\n" + chunk
                    collected.append(chunk)
                    on_delta(chunk)
                    streamed_any = True
                elif delta.get("type") == "thinking_delta":
                    on_tool("深度思考中…")
            elif itype == "content_block_start":
                cb = inner.get("content_block") or {}
                if cb.get("type") == "tool_use" and cb.get("name"):
                    tid = str(cb.get("id") or cb["name"])
                    active_tools.add(tid)
                    had_tool[0] = True
                    on_tool(f"调用工具: {cb['name']}")
        elif ev_type == "assistant":
            msg = ev.get("message") or {}
            content = msg.get("content") or []
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use" and block.get("name"):
                        tid = str(block.get("id") or block["name"])
                        active_tools.add(tid)
                        had_tool[0] = True
                        on_tool(f"调用工具: {block['name']}")
                    elif btype == "text" and block.get("text") and not streamed_any:
                        chunk = str(block["text"])
                        if need_turn_sep[0]:
                            need_turn_sep[0] = False
                            chunk = "\n\n" + chunk
                        collected.append(chunk)
                        on_delta(chunk)
                        streamed_any = True
        elif ev_type == "result":
            active_tools.clear()
            if ev.get("is_error"):
                err_txt = str(ev.get("result") or ev.get("error") or "Claude 执行出错")
                error_lines.append(err_txt)
            elif isinstance(ev.get("result"), str) and ev["result"]:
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
                    # Generous grace so Turn 2 server-side thinking never prematurely detaches live_handle
                    ctrl.schedule_close_if_idle(15.0)
                else:
                    ctrl.close_stdin()

    tool_grace = 0 if timeout <= 0 else max(timeout * 4, 1800)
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
            live_handle=live_handle,
            steer_formatter=_fmt_claude_user,
            on_steer_sent=_on_steer_sent,
            mode_label="claude_stream",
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
        on_delta(final_text)

    if code != 0 or error_lines:
        if use_stream_input and not final_text and not new_session:
            return _run_claude(
                exe, employee, cfg, prompt, cwd, extra_dirs, session_id, use_resume,
                timeout, cancel_token, on_delta, on_tool,
                extra_env=extra_env, fallback_prompt=fallback_prompt,
                live_handle=live_handle, use_stream_input=False,
            )
        if use_resume and session_id and not final_text:
            return _run_claude(
                exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool,
                extra_env=extra_env, live_handle=live_handle, use_stream_input=use_stream_input,
            )
        err = "\n".join(error_lines) or stderr_text or f"Claude Code 退出码 {code}"
        return ExecutionResult(text=final_text, session_id=new_session, meta=" · ".join(meta_parts), error=err)

    return ExecutionResult(text=final_text, session_id=new_session, meta=" · ".join(meta_parts))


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
) -> ExecutionResult | None:
    """Run Codex via `codex app-server --stdio` JSON-RPC 2.0 for native `turn/steer` live steering & token deltas.

    Returns `None` only when `app-server` cannot start/initialize (caller falls back cleanly to `codex exec`).
    """
    model = (employee.model or cfg.default_model).strip()
    effort = (employee.reasoning_effort or "").strip()
    valid_imgs = [p for p in (image_paths or []) if p and os.path.isfile(p)][:4]
    perm = (employee.permission_mode or cfg.permission_mode or "full_auto").strip()
    work_path = cwd if cwd and os.path.isdir(cwd) else os.getcwd()

    args = ["app-server", "--stdio"]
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
    ordered_ids: list[str] = []
    active_items: set[str] = set()
    is_image_task = [bool(valid_imgs) or bool(_IMAGEGEN_HINT_RE.search(prompt or ""))]
    timed_out = [False]
    stdin_closed = [False]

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

    def _handle_server_request(rid: Any, method: str, _params: dict[str, Any]) -> None:
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            dec = "acceptForSession" if perm in ("full_auto", "accept_edit") else "decline"
            _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": dec}})
        elif method in ("execCommandApproval", "applyPatchApproval"):
            dec = "approved" if perm in ("full_auto", "accept_edit") else "denied"
            _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"decision": dec}})
        elif method == "item/permissions/requestApproval":
            _send_raw({"jsonrpc": "2.0", "id": rid, "result": {"permissions": {}}})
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
            turn_id_ref[0] = ""
            turn_done.set()
        elif method == "error":
            err = params.get("error") or params
            msg = err.get("message") if isinstance(err, dict) else str(err)
            if msg:
                errors.append(str(msg))
        elif method == "item/agentMessage/delta":
            iid = str(params.get("itemId") or "msg_0")
            delta = str(params.get("delta") or "")
            if delta:
                with io_lock:
                    prev = item_texts.get(iid, "")
                    add_sep = False
                    if iid not in item_texts:
                        ordered_ids.append(iid)
                        add_sep = len(ordered_ids) > 1
                    item_texts[iid] = prev + delta
                if add_sep:
                    on_delta("\n\n")
                on_delta(delta)
        elif method in ("item/started", "item/completed"):
            item = params.get("item")
            if not isinstance(item, dict):
                return
            itype = str(item.get("type") or "")
            iid = str(item.get("id") or f"item_{len(ordered_ids)}")
            if method == "item/started":
                active_items.add(iid)
            else:
                active_items.discard(iid)
            if itype in ("agentMessage", "agent_message"):
                txt = str(item.get("text") or "")
                emit_chunk = ""
                with io_lock:
                    prev = item_texts.get(iid, "")
                    if iid not in item_texts:
                        ordered_ids.append(iid)
                    if txt and len(txt) > len(prev) and txt.startswith(prev):
                        delta = txt[len(prev):]
                        if prev == "" and len(ordered_ids) > 1:
                            delta = "\n\n" + delta
                        emit_chunk = delta
                        item_texts[iid] = txt
                    elif txt and not prev:
                        prefix = "\n\n" if len(ordered_ids) > 1 else ""
                        emit_chunk = prefix + txt
                        item_texts[iid] = txt
                if emit_chunk:
                    on_delta(emit_chunk)
            elif itype == "reasoning":
                on_tool("Codex 推理中…")
            elif itype in ("imageGeneration", "image_generation", "image_generation_call"):
                is_image_task[0] = True
                on_tool("Codex 图片生成完成" if method == "item/completed" else "Codex 正在生成图片…")
            elif itype in ("webSearch", "web_search", "web_search_call"):
                on_tool("Codex 联网搜索中…")
            elif itype in ("commandExecution", "command_execution"):
                cmd_str = str(item.get("command") or "").strip()
                if cmd_str:
                    on_tool(f"执行命令: {cmd_str[:64]}")
            elif itype in ("fileChange", "file_change"):
                on_tool("更新工作区文件")
            elif itype in ("mcpToolCall", "mcp_tool_call"):
                tname = str(item.get("tool") or item.get("name") or "MCP")
                on_tool(f"调用工具: {tname}")
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            on_tool("Codex 推理中…")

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
                    _handle_server_request(msg["id"], str(msg["method"]), msg.get("params") or {})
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
        # 1. Initialize handshake
        ok, _resp = _rpc_call(
            "initialize",
            {"clientInfo": {"name": "aiteam-workbench", "version": "1.2.0"}},
            wait_sec=10.0,
        )
        if not ok:
            return None
        _send_raw({"jsonrpc": "2.0", "method": "initialized"})

        # 2. Thread start or resume
        approval_policy = "never" if perm in ("full_auto", "plan") else "on-request"
        sandbox_str = "read-only" if perm == "plan" else "workspace-write"
        base_thread_params: dict[str, Any] = {
            "cwd": work_path,
            "approvalPolicy": approval_policy,
            "sandbox": sandbox_str,
        }
        if model:
            base_thread_params["model"] = model

        active_prompt = prompt
        if use_resume and session_id:
            res_params = {**base_thread_params, "threadId": session_id, "excludeTurns": True}
            ok, resp = _rpc_call("thread/resume", res_params, wait_sec=15.0)
            if ok and isinstance((resp.get("result") or {}).get("thread"), dict):
                thread_id_ref[0] = str(resp["result"]["thread"].get("id") or session_id)
            else:
                active_prompt = fallback_prompt or prompt
                ok, resp = _rpc_call("thread/start", base_thread_params, wait_sec=15.0)
                if not ok:
                    return None
                thread_id_ref[0] = str(((resp.get("result") or {}).get("thread") or {}).get("id") or "")
        else:
            ok, resp = _rpc_call("thread/start", base_thread_params, wait_sec=15.0)
            if not ok:
                return None
            thread_id_ref[0] = str(((resp.get("result") or {}).get("thread") or {}).get("id") or "")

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
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort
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
                        prev_txt = "\n\n".join(item_texts[k] for k in ordered_ids if item_texts.get(k)).strip()
                        if on_turn_split is not None:
                            item_texts.clear()
                            ordered_ids.clear()
                    if on_turn_split is not None:
                        on_turn_split(prev_txt, tid, f"{time.monotonic() - started_at:.1f}s")
                    on_tool(f"⚡ Codex 已实时接收插话: {snippet}")
                return s_ok

            live_handle.attach(_do_codex_steer, mode_label="codex_steer")

        # 5. Wait for turn completion
        while not turn_done.wait(0.25):
            if cancel_token.cancelled:
                break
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
    full_text = "\n\n".join(item_texts[k] for k in ordered_ids if item_texts.get(k)).strip()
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
    if errors or turn_status[0] == "failed":
        err = "\n".join(errors) or "".join(stderr_chunks).strip() or "Codex 执行失败"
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
) -> ExecutionResult:
    # Prefer native `codex app-server --stdio` for true `turn/steer` live steering & token deltas
    # when no custom `codex exec`-only CLI flags were configured.
    has_custom_exec_args = bool(_split_extra_args(cfg.extra_args) or _split_extra_args(employee.extra_args))
    if not has_custom_exec_args:
        app_res = _run_codex_app_server(
            exe, employee, cfg, prompt, cwd, extra_dirs, session_id, use_resume,
            timeout, cancel_token, on_delta, on_tool,
            extra_env=extra_env, fallback_prompt=fallback_prompt,
            image_paths=image_paths, live_handle=live_handle,
            on_turn_split=on_turn_split,
        )
        if app_res is not None:
            return app_res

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
        args.extend(["--", session_id, "-"])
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
        args.extend(["--", "-"])

    cmd = _wrap_command(exe, args)
    item_texts: dict[str, str] = {}
    ordered_ids: list[str] = []
    plain_chunks: list[str] = []
    new_session = session_id
    errors: list[str] = []
    active_items: set[str] = set()
    is_image_task = [bool(valid_imgs) or bool(_IMAGEGEN_HINT_RE.search(prompt or ""))]
    started_at = time.monotonic()

    def handle_line(line: str) -> None:
        nonlocal new_session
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
            on_tool("Codex 思考与规划中…")
            return
        if ev_type in ("error", "turn.failed"):
            msg = ev.get("message") or (ev.get("error") or {}).get("message") or str(ev)
            errors.append(str(msg))
            return

        item = ev.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "")
            iid = str(item.get("id") or f"item_{len(ordered_ids)}")
            if ev_type == "item.started":
                active_items.add(iid)
            elif ev_type == "item.completed":
                active_items.discard(iid)
            if itype == "agent_message":
                txt = str(item.get("text") or "")
                prev = item_texts.get(iid, "")
                if iid not in item_texts:
                    ordered_ids.append(iid)
                if len(txt) > len(prev) and txt.startswith(prev):
                    delta = txt[len(prev):]
                    if prev == "" and len(ordered_ids) > 1:
                        delta = "\n\n" + delta
                    on_delta(delta)
                elif txt and txt != prev:
                    prefix = "\n\n" if (prev == "" and len(ordered_ids) > 1) else ""
                    on_delta(prefix + txt)
                item_texts[iid] = txt
            elif itype == "reasoning":
                on_tool("Codex 推理中…")
            elif itype in ("image_generation", "image_generation_call"):
                is_image_task[0] = True
                on_tool("Codex 图片生成完成" if ev_type == "item.completed" else "Codex 正在生成图片…")
            elif itype in ("web_search", "web_search_call"):
                on_tool("Codex 联网搜索中…")
            elif itype == "command_execution":
                cmd_str = str(item.get("command") or "").strip()
                if cmd_str:
                    on_tool(f"执行命令: {cmd_str[:64]}")
            elif itype == "file_change":
                on_tool("更新工作区文件")
            elif itype == "mcp_tool_call":
                tname = str(item.get("tool") or item.get("name") or "MCP")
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
    full_text = "\n\n".join(item_texts[k] for k in ordered_ids if item_texts.get(k)).strip()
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
    if code != 0 or errors:
        if use_resume and session_id and not full_text:
            return _run_codex(
                exe, employee, cfg, fallback_prompt or prompt, cwd, extra_dirs, "", False,
                timeout, cancel_token, on_delta, on_tool,
                extra_env=extra_env, image_paths=image_paths,
            )
        err = "\n".join(errors) or stderr_text or f"Codex 退出码 {code}"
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
    work_path = cwd if cwd and os.path.isdir(cwd) else os.getcwd()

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
            if perm == "full_auto":
                chosen = next(
                    (o.get("optionId") for o in opts if isinstance(o, dict) and "allow" in str(o.get("kind", "")).lower()),
                    None,
                )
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
                    emit = delta
                    with state_lock:
                        if not collected:
                            emit = emit.lstrip("\n")
                        if emit:
                            collected.append(emit)
                    if emit:
                        on_delta(emit)
        elif ut == "agent_thought_chunk":
            on_tool("Antigravity 思考中…")
        elif ut in ("tool_call", "tool_call_update"):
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
            if ut == "tool_call" or first_seen:
                on_tool(_format_agy_tool_label(tool_name, t_params, title))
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
                    _handle_server_request(msg["id"], str(msg["method"]), msg.get("params") or {})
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
        # 1. ACP initialize handshake
        ok, _init_resp = _rpc_call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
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
        elif perm != "full_auto" and "auto" in mode_choices:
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
        "--print-timeout",
        "0s",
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
                on_tool("Antigravity 思考中…")
            if st_type == "agent_response":
                delta_txt = su.get("text_delta")
                if isinstance(delta_txt, str) and delta_txt:
                    collected.append(delta_txt)
                    on_delta(delta_txt)
                    streamed_any = True
            elif st_type not in ("", "user_input"):
                had_tool_or_bg[0] = True
                sid = str(su.get("step_index") if su.get("step_index") is not None else (su.get("id") or st_type))
                if st_state in ("DONE", "COMPLETED", "ERROR", "FAILED", "CANCELED", "CANCELLED"):
                    active_steps.discard(sid)
                else:
                    active_steps.add(sid)

                tool_name = str(su.get("tool_name") or tool_info.get("name") or su.get("name") or st_type)
                params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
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

    try:
        on_tool(f"模拟读取工作区: {Path(cwd).name or cwd}")
        time.sleep(0.2)
        if cancel_token.cancelled:
            return ExecutionResult(text="", stopped=True, simulated=True)

        snippet = user_latest.strip().replace("\n", " ")[:48]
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
            on_delta(chunk)
            time.sleep(0.02)

        while steered_msgs and not cancel_token.cancelled:
            s_txt = steered_msgs.pop(0).strip().replace("\n", " ")[:48]
            extra = f"\n\n[已按实时插话调整] {s_txt}"
            acc.append(extra)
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
) -> ExecutionResult:
    """Execute one turn for an AI employee via its configured engine."""
    if settings.simulation_mode:
        return _run_simulated(employee, user_latest, cwd, cancel_token, on_delta, on_tool, live_handle=live_handle)

    cfg = settings.engines.get(employee.engine) or EngineConfig(engine=employee.engine)
    raw_timeout = settings.timeout_seconds
    timeout = 0 if raw_timeout == 0 else max(30, int(raw_timeout if raw_timeout is not None else 240))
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
            live_handle=live_handle,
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

    if employee.engine == "claude":
        return _run_claude(
            exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
            extra_env=proxy_env, fallback_prompt=fallback_prompt, live_handle=live_handle,
            on_turn_split=on_turn_split,
        )
    if employee.engine == "codex":
        return _run_codex(
            exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
            extra_env=proxy_env, fallback_prompt=fallback_prompt, image_paths=image_paths, live_handle=live_handle,
            on_turn_split=on_turn_split,
        )
    if employee.engine == "antigravity":
        return _run_antigravity(
            exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
            extra_env=proxy_env, fallback_prompt=fallback_prompt, project_binding=project_binding,
            image_paths=image_paths, live_handle=live_handle, on_turn_split=on_turn_split,
        )
    if employee.engine == "deepseek":
        return _run_deepseek(
            exe, employee, cfg, prompt, cwd, dirs, session_id, use_resume, timeout, cancel_token, on_delta, on_tool,
            extra_env=proxy_env, fallback_prompt=fallback_prompt,
        )

    return ExecutionResult(text="", error=f"不支持的引擎类型: {employee.engine}")
