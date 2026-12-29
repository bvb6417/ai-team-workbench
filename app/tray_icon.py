"""Native Windows system tray icon and single-instance coordinator (pure ctypes, zero external deps)."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Callable


DEFAULT_MUTEX_NAME = "Local\\AITeamWorkbench_SingleInstance_v1"
DEFAULT_TRAY_CLASS = "AITeamWorkbench_TrayHost_v1"

# Win32 constants
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_CONTEXTMENU = 0x007B
WM_DISPLAYCHANGE = 0x007E
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_DPICHANGED = 0x02E0
WM_USER = 0x0400

WM_TRAYICON = WM_USER + 20
WM_TRAY_STOP = WM_USER + 21
WM_ACTIVATE_INSTANCE = WM_USER + 22
WM_TRAY_NOTIFY = WM_USER + 23

NIN_BALLOONSHOW = WM_USER + 2
NIN_BALLOONHIDE = WM_USER + 3
NIN_BALLOONTIMEOUT = WM_USER + 4
NIN_BALLOONUSERCLICK = WM_USER + 5

WS_POPUP = 0x80000000

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

NIIF_NONE = 0x00000000
NIIF_INFO = 0x00000001
NIIF_WARNING = 0x00000002
NIIF_ERROR = 0x00000003
NIIF_USER = 0x00000004
NIIF_NOSOUND = 0x00000010
NIIF_LARGE_ICON = 0x00000020
NIIF_RESPECT_QUIET_TIME = 0x00000080

SM_CXICON = 11
SM_CYICON = 12

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

SM_CXSMICON = 49
SM_CYSMICON = 50

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800

TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

MSGFLT_ALLOW = 1
ERROR_ALREADY_EXISTS = 183
ASFW_ANY = 0xFFFFFFFF

SW_RESTORE = 9
SW_SHOW = 5
SW_SHOWMAXIMIZED = 3
WPF_RESTORETOMAXIMIZED = 0x0002
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040

CMD_SHOW = 1001
CMD_HIDE = 1002
CMD_QUIT = 1003


if sys.platform == "win32":
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uTimeoutOrVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.UINT),
            ("flags", wintypes.UINT),
            ("showCmd", wintypes.UINT),
            ("ptMinPosition", wintypes.POINT),
            ("ptMaxPosition", wintypes.POINT),
            ("rcNormalPosition", wintypes.RECT),
        ]

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # kernel32 prototypes
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    # user32 prototypes
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM
    _user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    _user32.UnregisterClassW.restype = wintypes.BOOL
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = LRESULT
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _user32.GetMessageW.restype = wintypes.BOOL
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = LRESULT
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.PostQuitMessage.restype = None
    _user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    _user32.RegisterWindowMessageW.restype = wintypes.UINT
    _user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _user32.FindWindowW.restype = wintypes.HWND
    _user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.LoadImageW.restype = wintypes.HANDLE
    _user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    _user32.LoadIconW.restype = wintypes.HICON
    _user32.DestroyIcon.argtypes = [wintypes.HICON]
    _user32.DestroyIcon.restype = wintypes.BOOL
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.CreatePopupMenu.argtypes = []
    _user32.CreatePopupMenu.restype = wintypes.HMENU
    _user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    _user32.AppendMenuW.restype = wintypes.BOOL
    _user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    _user32.SetMenuDefaultItem.restype = wintypes.BOOL
    _user32.DestroyMenu.argtypes = [wintypes.HMENU]
    _user32.DestroyMenu.restype = wintypes.BOOL
    _user32.TrackPopupMenuEx.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        ctypes.c_void_p,
    ]
    _user32.TrackPopupMenuEx.restype = wintypes.BOOL
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL
    _user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    _user32.AllowSetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
    _user32.GetWindowPlacement.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL

    if hasattr(_user32, "ChangeWindowMessageFilterEx"):
        _user32.ChangeWindowMessageFilterEx.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        _user32.ChangeWindowMessageFilterEx.restype = wintypes.BOOL

    # shell32 prototypes
    _shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    _shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def allow_multi_instance() -> bool:
    return os.environ.get("AITEAM_ALLOW_MULTI_INSTANCE", "").strip() == "1"


def activate_existing_instance(window_class: str = DEFAULT_TRAY_CLASS, retries: int = 10) -> bool:
    """Ask an already running instance (including one hidden in tray) to restore and focus."""
    if sys.platform != "win32":
        return False
    for attempt in range(max(1, retries)):
        hwnd = _user32.FindWindowW(window_class, None)
        if hwnd:
            try:
                _user32.AllowSetForegroundWindow(ASFW_ANY)
            except Exception:
                pass
            return bool(_user32.PostMessageW(hwnd, WM_ACTIVATE_INSTANCE, 0, 0))
        if attempt + 1 < retries:
            time.sleep(0.05)
    return False


class SingleInstanceGuard:
    """Named Windows mutex preventing duplicate tray-resident instances."""

    def __init__(
        self,
        mutex_name: str = DEFAULT_MUTEX_NAME,
        tray_class: str = DEFAULT_TRAY_CLASS,
    ) -> None:
        self.mutex_name = mutex_name
        self.tray_class = tray_class
        self._handle: int | None = None

    def acquire(self) -> bool:
        """Acquire ownership; if another instance exists, activate it and return False."""
        if sys.platform != "win32" or allow_multi_instance():
            return True
        if self._handle is not None:
            return True
        ctypes.set_last_error(0)
        handle = _kernel32.CreateMutexW(None, False, self.mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == ERROR_ALREADY_EXISTS:
            _kernel32.CloseHandle(handle)
            activate_existing_instance(self.tray_class)
            return False
        self._handle = int(handle)
        return True

    def release(self) -> None:
        if sys.platform != "win32":
            return
        handle = self._handle
        self._handle = None
        if handle:
            try:
                _kernel32.CloseHandle(handle)
            except Exception:
                pass


def is_window_maximized(hwnd: int) -> bool:
    """Return True if hwnd is zoomed or minimized-from-zoomed."""
    if sys.platform != "win32" or not hwnd or not _user32.IsWindow(hwnd):
        return False
    try:
        if _user32.IsZoomed(hwnd):
            return True
        if _user32.IsIconic(hwnd):
            wp = WINDOWPLACEMENT()
            wp.length = ctypes.sizeof(WINDOWPLACEMENT)
            if _user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
                return bool(wp.flags & WPF_RESTORETOMAXIMIZED) or wp.showCmd == SW_SHOWMAXIMIZED
    except Exception:
        pass
    return False


def is_window_foreground(hwnd: int) -> bool:
    """Return True if hwnd is visible, not minimized, and currently the foreground window."""
    if sys.platform != "win32" or not hwnd or not _user32.IsWindow(hwnd):
        return False
    try:
        if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
            return False
        fg = _user32.GetForegroundWindow()
        return bool(fg and int(fg) == int(hwnd))
    except Exception:
        return False


def bring_window_to_front(hwnd: int, *, keep_topmost: bool = False) -> None:
    """Reliably bring a restored/visible Win32 top-level window to the foreground."""
    if sys.platform != "win32" or not hwnd or not _user32.IsWindow(hwnd):
        return
    try:
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, SW_RESTORE)
        elif not _user32.IsWindowVisible(hwnd):
            _user32.ShowWindow(hwnd, SW_SHOW)

        fg_hwnd = _user32.GetForegroundWindow()
        cur_tid = _kernel32.GetCurrentThreadId()
        fg_tid = _user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(_user32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
            if _user32.GetForegroundWindow() != hwnd:
                flags = SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
                _user32.SetWindowPos(hwnd, wintypes.HWND(HWND_TOPMOST), 0, 0, 0, 0, flags)
                if not keep_topmost:
                    _user32.SetWindowPos(hwnd, wintypes.HWND(HWND_NOTOPMOST), 0, 0, 0, 0, flags)
                _user32.BringWindowToTop(hwnd)
                _user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(fg_tid, cur_tid, False)
    except Exception:
        pass


class WindowsTrayIcon:
    """Lightweight Win32 Shell_NotifyIconW system tray icon with native right-click menu."""

    def __init__(
        self,
        *,
        tooltip: str = "AI 员工工作台",
        icon_path: Path | str | None = None,
        on_show: Callable[[], None],
        on_hide: Callable[[], None],
        on_quit: Callable[[], None],
        is_window_visible: Callable[[], bool],
        on_notification_click: Callable[[str], None] | None = None,
        window_class: str = DEFAULT_TRAY_CLASS,
    ) -> None:
        self._tooltip = (tooltip or "AI 员工工作台")[:127]
        self._icon_path = Path(icon_path) if icon_path else None
        self._on_show = on_show
        self._on_hide = on_hide
        self._on_quit = on_quit
        self._is_window_visible = is_window_visible
        self._on_notification_click = on_notification_click
        self._base_class = window_class or DEFAULT_TRAY_CLASS
        self._class_name = self._base_class

        self._uid = 1
        self._hwnd: int = 0
        self._hicon: int = 0
        self._owns_hicon: bool = False
        self._hballoon_icon: int = 0
        self._owns_hballoon_icon: bool = False
        self._hinst: int = 0
        self._wm_taskbar_created: int = 0
        self._wndproc = None
        self._icon_added: bool = False
        self._menu_open: bool = False
        self._last_click_ts: float = 0.0
        self._notify_queue: "queue.SimpleQueue[tuple[str, str, str, int]]" = queue.SimpleQueue()
        self._last_notify_payload: str = ""

        self._started_ok: bool = False
        self._stopping: bool = False
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        return (
            sys.platform == "win32"
            and self._started_ok
            and not self._stopping
            and self._thread is not None
            and self._thread.is_alive()
        )

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def start(self, timeout: float = 3.0) -> bool:
        if sys.platform != "win32":
            return False
        if self._thread is not None and self._thread.is_alive():
            return self._started_ok
        self._stopping = False
        self._started_ok = False
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="AITeamTrayThread", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=timeout)
        return self._started_ok

    def stop(self) -> None:
        if sys.platform != "win32":
            return
        self._stopping = True
        hwnd = self._hwnd
        if hwnd and _user32.IsWindow(hwnd):
            try:
                _user32.PostMessageW(hwnd, WM_TRAY_STOP, 0, 0)
            except Exception:
                pass
        t = self._thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.5)
        if self._icon_added and hwnd:
            try:
                nid = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=hwnd, uID=self._uid)
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                self._icon_added = False
            except Exception:
                pass

    def show_notification(
        self,
        title: str,
        body: str,
        *,
        payload: str = "",
        silent: bool = False,
    ) -> bool:
        """Queue a native Windows bottom-right tray toast notification (thread-safe)."""
        if not self.active or not self._hwnd:
            return False
        clean_title = (title or "AI 员工群").replace("\r", " ").replace("\n", " ").strip()[:63]
        clean_body = (body or "回复已完成").replace("\r", " ").replace("\n", " ").strip()[:250]
        flags = NIIF_USER | NIIF_LARGE_ICON | NIIF_RESPECT_QUIET_TIME
        if silent:
            flags |= NIIF_NOSOUND
        self._notify_queue.put((clean_title, clean_body, str(payload or ""), flags))
        try:
            return bool(_user32.PostMessageW(self._hwnd, WM_TRAY_NOTIFY, 0, 0))
        except Exception:
            return False

    def _load_balloon_icon(self) -> tuple[int, bool]:
        cx = _user32.GetSystemMetrics(SM_CXICON) or 32
        cy = _user32.GetSystemMetrics(SM_CYICON) or 32
        if self._icon_path is not None and self._icon_path.is_file():
            hicon = _user32.LoadImageW(
                None,
                str(self._icon_path),
                IMAGE_ICON,
                cx,
                cy,
                LR_LOADFROMFILE,
            )
            if hicon:
                return int(hicon), True
        return self._hicon, False

    def _drain_notifications(self) -> None:
        latest: tuple[str, str, str, int] | None = None
        while True:
            try:
                latest = self._notify_queue.get_nowait()
            except queue.Empty:
                break
        if latest is None or not self._hwnd or not self._icon_added:
            return
        title, body, payload, info_flags = latest
        self._last_notify_payload = payload
        if not self._hballoon_icon:
            self._hballoon_icon, self._owns_hballoon_icon = self._load_balloon_icon()
        nid = self._build_nid(NIF_INFO)
        nid.szInfoTitle = title
        nid.szInfo = body
        nid.uTimeoutOrVersion = 6000
        if self._hballoon_icon:
            nid.dwInfoFlags = info_flags
            nid.hBalloonIcon = self._hballoon_icon
        else:
            nid.dwInfoFlags = (info_flags & ~(NIIF_USER | NIIF_LARGE_ICON)) | NIIF_INFO
        _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _load_icon(self) -> tuple[int, bool]:
        cx = _user32.GetSystemMetrics(SM_CXSMICON) or 16
        cy = _user32.GetSystemMetrics(SM_CYSMICON) or 16
        if self._icon_path is not None and self._icon_path.is_file():
            hicon = _user32.LoadImageW(
                None,
                str(self._icon_path),
                IMAGE_ICON,
                cx,
                cy,
                LR_LOADFROMFILE,
            )
            if hicon:
                return int(hicon), True
            hicon = _user32.LoadImageW(
                None,
                str(self._icon_path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if hicon:
                return int(hicon), True
        fallback = _user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
        return int(fallback or 0), False

    def _release_icon(self) -> None:
        if self._hballoon_icon and self._owns_hballoon_icon:
            try:
                _user32.DestroyIcon(self._hballoon_icon)
            except Exception:
                pass
        self._hballoon_icon = 0
        self._owns_hballoon_icon = False
        if self._hicon and self._owns_hicon:
            try:
                _user32.DestroyIcon(self._hicon)
            except Exception:
                pass
        self._hicon = 0
        self._owns_hicon = False

    def _build_nid(self, flags: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = self._uid
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = self._tooltip
        return nid

    def _add_tray_icon(self) -> bool:
        if not self._hwnd:
            return False
        if not self._hicon:
            self._hicon, self._owns_hicon = self._load_icon()
        nid = self._build_nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        for attempt in range(3):
            if _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                self._icon_added = True
                return True
            if attempt < 2:
                time.sleep(0.15)
        return False

    def _reload_tray_icon(self) -> None:
        if not self._hwnd or not self._icon_added:
            return
        self._release_icon()
        self._hicon, self._owns_hicon = self._load_icon()
        nid = self._build_nid(NIF_ICON | NIF_TIP)
        _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _delete_tray_icon(self) -> None:
        if not self._hwnd or not self._icon_added:
            return
        nid = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=self._hwnd, uID=self._uid)
        try:
            _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        finally:
            self._icon_added = False

    def _show_context_menu(self, hwnd: int) -> None:
        if self._menu_open or self._stopping:
            return
        self._menu_open = True
        hmenu = 0
        cmd = 0
        try:
            hmenu = _user32.CreatePopupMenu()
            if not hmenu:
                return
            try:
                visible = bool(self._is_window_visible())
            except Exception:
                visible = False

            _user32.AppendMenuW(hmenu, MF_STRING, CMD_SHOW, "打开主界面")
            _user32.SetMenuDefaultItem(hmenu, CMD_SHOW, 0)
            if visible:
                _user32.AppendMenuW(hmenu, MF_STRING, CMD_HIDE, "隐藏到托盘")
            _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(hmenu, MF_STRING, CMD_QUIT, "退出")

            pt = wintypes.POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetForegroundWindow(hwnd)
            cmd = int(
                _user32.TrackPopupMenuEx(
                    hmenu,
                    TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                    pt.x,
                    pt.y,
                    hwnd,
                    None,
                )
            )
            _user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            if hmenu:
                try:
                    _user32.DestroyMenu(hmenu)
                except Exception:
                    pass
            self._menu_open = False

        if cmd == CMD_SHOW:
            try:
                _user32.AllowSetForegroundWindow(ASFW_ANY)
            except Exception:
                pass
            self._safe_call(self._on_show)
        elif cmd == CMD_HIDE:
            self._safe_call(self._on_hide)
        elif cmd == CMD_QUIT:
            self._safe_call(self._on_quit)

    @staticmethod
    def _safe_call(fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:
            pass

    def _wnd_proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == WM_TRAYICON:
                ev = lparam & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    now = time.monotonic()
                    if now - self._last_click_ts >= 0.12:
                        self._last_click_ts = now
                        try:
                            _user32.AllowSetForegroundWindow(ASFW_ANY)
                        except Exception:
                            pass
                        self._safe_call(self._on_show)
                    return 0
                if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_context_menu(hwnd)
                    return 0
                if ev == NIN_BALLOONUSERCLICK:
                    try:
                        _user32.AllowSetForegroundWindow(ASFW_ANY)
                    except Exception:
                        pass
                    cb = self._on_notification_click
                    if cb is not None:
                        payload = self._last_notify_payload
                        self._safe_call(lambda: cb(payload))
                    else:
                        self._safe_call(self._on_show)
                    return 0
            elif msg == WM_TRAY_NOTIFY:
                self._drain_notifications()
                return 0
            elif msg == WM_ACTIVATE_INSTANCE:
                self._safe_call(self._on_show)
                return 0
            elif msg == WM_TRAY_STOP:
                self._delete_tray_icon()
                _user32.PostQuitMessage(0)
                return 0
            elif self._wm_taskbar_created and msg == self._wm_taskbar_created:
                if not self._stopping:
                    self._icon_added = False
                    self._add_tray_icon()
                return 0
            elif msg in (WM_DISPLAYCHANGE, WM_DPICHANGED):
                self._reload_tray_icon()
                return 0
            elif msg == WM_QUERYENDSESSION:
                return 1
            elif msg == WM_ENDSESSION:
                if wparam:
                    self._safe_call(self._on_quit)
                return 0
            elif msg == WM_DESTROY:
                self._delete_tray_icon()
                _user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self) -> None:
        registered = False
        try:
            self._hinst = int(_kernel32.GetModuleHandleW(None) or 0)
            self._wndproc = WNDPROC(self._wnd_proc)
            self._wm_taskbar_created = int(_user32.RegisterWindowMessageW("TaskbarCreated") or 0)

            candidates = [self._base_class]
            if allow_multi_instance():
                candidates = [f"{self._base_class}_{os.getpid()}_{id(self)}"]
            else:
                candidates.append(f"{self._base_class}_{os.getpid()}_{id(self)}")

            for cand in candidates:
                wc = WNDCLASSEXW()
                wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
                wc.lpfnWndProc = self._wndproc
                wc.hInstance = self._hinst
                wc.lpszClassName = cand
                if _user32.RegisterClassExW(ctypes.byref(wc)):
                    self._class_name = cand
                    registered = True
                    break

            if not registered:
                return

            hwnd = _user32.CreateWindowExW(
                0,
                self._class_name,
                self._tooltip,
                WS_POPUP,
                0,
                0,
                0,
                0,
                None,
                None,
                self._hinst,
                None,
            )
            if not hwnd:
                return
            self._hwnd = int(hwnd)

            if hasattr(_user32, "ChangeWindowMessageFilterEx"):
                for allowed_msg in (self._wm_taskbar_created, WM_ACTIVATE_INSTANCE):
                    if allowed_msg:
                        try:
                            _user32.ChangeWindowMessageFilterEx(self._hwnd, allowed_msg, MSGFLT_ALLOW, None)
                        except Exception:
                            pass

            self._started_ok = self._add_tray_icon()
            self._ready.set()
            if not self._started_ok:
                return

            msg = wintypes.MSG()
            while True:
                res = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            self._ready.set()
            self._delete_tray_icon()
            hwnd = self._hwnd
            self._hwnd = 0
            if hwnd and _user32.IsWindow(hwnd):
                try:
                    _user32.DestroyWindow(hwnd)
                except Exception:
                    pass
            if registered:
                try:
                    _user32.UnregisterClassW(self._class_name, self._hinst)
                except Exception:
                    pass
            self._release_icon()
