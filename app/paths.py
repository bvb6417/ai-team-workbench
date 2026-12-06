"""Frozen- and source-compatible path utilities isolating app code, DB, and workspaces."""
from __future__ import annotations

import re
import sys
from pathlib import Path


def get_app_dir() -> Path:
    """Return the writable application root directory (works from any CWD)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_resource_dir() -> Path:
    """Return the bundled read-only resource directory."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """Ensure and return the isolated runtime data directory."""
    data_dir = get_app_dir() / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_db_file() -> Path:
    """Return the SQLite database path under data/."""
    return get_data_dir() / "app.db"


def get_legacy_state_file() -> Path:
    """Return the legacy JSON state path for one-time migration."""
    return get_data_dir() / "workspace_state.json"


def get_workspaces_root() -> Path:
    """Return the isolated managed workspaces directory (never the software root)."""
    ws = get_data_dir() / "workspaces"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def get_default_workspace_dir() -> Path:
    """Return the default isolated workspace directory for the starter General project."""
    general = get_workspaces_root() / "general"
    general.mkdir(parents=True, exist_ok=True)
    return general


def create_managed_workspace_dir(project_name: str) -> Path:
    """Create a dedicated folder under data/workspaces/ for a managed project."""
    slug = re.sub(r'[<>:"/\\|?*\s]+', "_", (project_name or "project").strip()).strip("_")[:36] or "project"
    base = get_workspaces_root()
    cand = base / slug
    idx = 2
    while cand.exists():
        cand = base / f"{slug}_{idx}"
        idx += 1
    cand.mkdir(parents=True, exist_ok=True)
    return cand


def get_avatars_dir() -> Path:
    """Return the bundled brand avatars directory."""
    return get_resource_dir() / "assets" / "avatars"


def get_app_icon_ico() -> Path:
    """Return the multi-size Windows .ico application icon path."""
    return get_resource_dir() / "assets" / "app_icon.ico"


def get_app_icon_png() -> Path:
    """Return the transparent PNG application icon path."""
    return get_resource_dir() / "assets" / "app_icon.png"


def resolve_engine_avatar(engine: str, custom_path: str = "") -> str:
    """Return an existing avatar image path for an employee/engine, or empty string."""
    if custom_path:
        p = Path(custom_path)
        if p.is_file():
            return str(p)
    cand = get_avatars_dir() / f"{engine}.png"
    if cand.is_file():
        return str(cand)
    return ""


def resolve_user_avatar(custom_path: str = "") -> str:
    """Return an existing avatar image path for the user ('我'), or empty string."""
    if custom_path:
        p = Path(custom_path)
        if p.is_file():
            return str(p)
    cand = get_avatars_dir() / "user.png"
    if cand.is_file():
        return str(cand)
    return ""
