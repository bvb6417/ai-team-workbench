"""Entry point for AI Employee Group Chat (double-clickable directly with system Python)."""
from __future__ import annotations

import ctypes
from pathlib import Path
import sys

# Import tkwebui before tkinter so tkwebui[native] activates patched tk86t.dll automatically.
from tkwebui import enable_dpi_awareness, reveal_window
import tkinter as tk


def main() -> None:
    app_root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    if str(app_root) not in sys.path:
        sys.path.insert(0, str(app_root))

    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AITeamWorkbench.Desktop.1")
        except Exception:
            pass

    from app.tray_icon import SingleInstanceGuard

    instance_guard = SingleInstanceGuard()
    if not instance_guard.acquire():
        return

    try:
        enable_dpi_awareness()
        root = tk.Tk()
        root.withdraw()

        from app.ui_main import AITeamChatApp

        app = AITeamChatApp(root, instance_guard=instance_guard)

        def _settle_chrome() -> None:
            chrome = getattr(app, "chrome", None)
            if chrome is not None:
                chrome.attach()
                chrome.refresh_cache()

        reveal_window(root, _settle_chrome)
        root.mainloop()
    finally:
        instance_guard.release()


if __name__ == "__main__":
    main()
