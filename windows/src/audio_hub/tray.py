"""Pure Win32 ctypes system tray icon controller for AudioHub on Windows."""

from __future__ import annotations

import ctypes
import sys
import threading
import uuid
from collections.abc import Callable
from typing import Any

# Win32 constants
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_APP = 0x8000
WM_TRAY_CALLBACK = WM_APP + 1

WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

MENU_ID_RESTORE = 1001
MENU_ID_QUIT = 1002

_PTR_SIZE = ctypes.sizeof(ctypes.c_void_p)
_WPARAM = ctypes.c_uint64 if _PTR_SIZE == 8 else ctypes.c_uint32
_LPARAM = ctypes.c_int64 if _PTR_SIZE == 8 else ctypes.c_int32
_LRESULT = ctypes.c_int64 if _PTR_SIZE == 8 else ctypes.c_int32
_HANDLE = ctypes.c_void_p
_HWND = ctypes.c_void_p
_HICON = ctypes.c_void_p
_HMENU = ctypes.c_void_p
_HINSTANCE = ctypes.c_void_p
_HBRUSH = ctypes.c_void_p
_HCURSOR = ctypes.c_void_p
_ATOM = ctypes.c_uint16
_UINT = ctypes.c_uint32
_DWORD = ctypes.c_uint32
_LONG = ctypes.c_int32


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", _DWORD),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", _LONG), ("y", _LONG)]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", _HWND),
        ("message", _UINT),
        ("wParam", _WPARAM),
        ("lParam", _LPARAM),
        ("time", _DWORD),
        ("pt", _POINT),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    """Win32 NOTIFYICONDATAW structure (Shell_NotifyIconW)."""

    _fields_ = [
        ("cbSize", _DWORD),
        ("hWnd", _HWND),
        ("uID", _UINT),
        ("uFlags", _UINT),
        ("uCallbackMessage", _UINT),
        ("hIcon", _HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", _DWORD),
        ("dwStateMask", _DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", _UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", _DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", _HICON),
    ]


_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, _HWND, _UINT, _WPARAM, _LPARAM) if sys.platform == "win32" else None


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", _UINT),
        ("style", _UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", _HINSTANCE),
        ("hIcon", _HICON),
        ("hCursor", _HCURSOR),
        ("hbrBackground", _HBRUSH),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", _HICON),
    ]


def resolve_menu_action(command_id: int) -> str | None:
    """Map a Win32 tray menu command ID to a high-level action name."""
    if command_id == MENU_ID_RESTORE:
        return "restore"
    if command_id == MENU_ID_QUIT:
        return "quit"
    return None


def _configure_win32_apis() -> tuple[Any, Any, Any]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetModuleHandleW.restype = _HINSTANCE

    user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    user32.RegisterClassExW.restype = _ATOM
    user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, _HINSTANCE]
    user32.UnregisterClassW.restype = ctypes.c_bool

    user32.CreateWindowExW.argtypes = [
        _DWORD,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        _DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        _HWND,
        _HMENU,
        _HINSTANCE,
        ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = _HWND
    user32.DestroyWindow.argtypes = [_HWND]
    user32.DestroyWindow.restype = ctypes.c_bool
    user32.DefWindowProcW.argtypes = [_HWND, _UINT, _WPARAM, _LPARAM]
    user32.DefWindowProcW.restype = _LRESULT
    user32.PostMessageW.argtypes = [_HWND, _UINT, _WPARAM, _LPARAM]
    user32.PostMessageW.restype = ctypes.c_bool
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None

    user32.GetMessageW.argtypes = [ctypes.POINTER(_MSG), _HWND, _UINT, _UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
    user32.TranslateMessage.restype = ctypes.c_bool
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
    user32.DispatchMessageW.restype = _LRESULT

    user32.LoadIconW.argtypes = [_HINSTANCE, ctypes.c_void_p]
    user32.LoadIconW.restype = _HICON

    user32.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
    user32.RegisterWindowMessageW.restype = _UINT

    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = _HMENU
    user32.AppendMenuW.argtypes = [_HMENU, _UINT, _WPARAM, ctypes.c_wchar_p]
    user32.AppendMenuW.restype = ctypes.c_bool
    user32.SetMenuDefaultItem.argtypes = [_HMENU, _UINT, _UINT]
    user32.SetMenuDefaultItem.restype = ctypes.c_bool
    user32.DestroyMenu.argtypes = [_HMENU]
    user32.DestroyMenu.restype = ctypes.c_bool
    user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
    user32.GetCursorPos.restype = ctypes.c_bool
    user32.SetForegroundWindow.argtypes = [_HWND]
    user32.SetForegroundWindow.restype = ctypes.c_bool
    user32.TrackPopupMenu.argtypes = [
        _HMENU,
        _UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        _HWND,
        ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = _UINT

    shell32.Shell_NotifyIconW.argtypes = [_DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = ctypes.c_bool

    return user32, shell32, kernel32


class SystemTrayIcon:
    """Hosts a native Windows notification-area icon on a dedicated Win32 message thread."""

    def __init__(
        self,
        *,
        tooltip: str = "AudioHub",
        on_restore: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._tooltip = tooltip[:127]
        self._on_restore = on_restore
        self._on_quit = on_quit

        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._started_ok = False
        self._running = False
        self._hwnd: int | None = None
        self._thread: threading.Thread | None = None
        self._class_name = f"AudioHubTray_{uuid.uuid4().hex}"
        self._taskbar_created_msg = 0
        self._wndproc_ref: Any = None
        self._icon_handle: Any = None
        self._nid: NOTIFYICONDATAW | None = None
        self._user32: Any = None
        self._shell32: Any = None
        self._kernel32: Any = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def start(self) -> bool:
        """Start the Win32 tray icon thread and register the notification-area icon."""
        if sys.platform != "win32" or _WNDPROC is None:
            return False

        with self._lock:
            if self._running:
                return True
            self._ready.clear()
            self._started_ok = False
            thread = threading.Thread(
                target=self._run_message_loop,
                name="audiohub-tray",
                daemon=True,
            )
            self._thread = thread

        thread.start()
        self._ready.wait(timeout=3.0)
        return self._started_ok

    def stop(self) -> None:
        """Remove the tray icon and shut down the hidden Win32 message thread cleanly."""
        with self._lock:
            hwnd = self._hwnd
            thread = self._thread
            user32 = self._user32

        if hwnd and user32 is not None:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

        with self._lock:
            self._running = False
            self._hwnd = None
            self._thread = None
            self._wndproc_ref = None
            self._nid = None

    def _build_nid(self, hwnd: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY_CALLBACK
        nid.hIcon = self._icon_handle
        nid.szTip = self._tooltip
        return nid

    def _add_icon(self, hwnd: int) -> bool:
        assert self._shell32 is not None
        nid = self._build_nid(hwnd)
        self._nid = nid
        return bool(self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def _remove_icon(self) -> None:
        if self._shell32 is not None and self._nid is not None:
            self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            self._nid = None

    def _show_context_menu(self, hwnd: int) -> None:
        user32 = self._user32
        assert user32 is not None
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            user32.AppendMenuW(menu, MF_STRING, MENU_ID_RESTORE, "Show AudioHub")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, MENU_ID_QUIT, "Quit")
            user32.SetMenuDefaultItem(menu, MENU_ID_RESTORE, 0)

            pt = _POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = int(
                user32.TrackPopupMenu(
                    menu,
                    TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                    pt.x,
                    pt.y,
                    0,
                    hwnd,
                    None,
                )
            )
            action = resolve_menu_action(cmd)
            if action == "restore":
                self._on_restore()
            elif action == "quit":
                self._on_quit()
        finally:
            user32.DestroyMenu(menu)

    def _handle_window_message(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        user32 = self._user32
        if msg == WM_TRAY_CALLBACK:
            event = lparam & 0xFFFF
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._on_restore()
                return 0
            if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_context_menu(hwnd)
                return 0
        elif msg == WM_COMMAND:
            action = resolve_menu_action(wparam & 0xFFFF)
            if action == "restore":
                self._on_restore()
                return 0
            if action == "quit":
                self._on_quit()
                return 0
        elif self._taskbar_created_msg and msg == self._taskbar_created_msg:
            self._add_icon(hwnd)
            return 0
        elif msg == WM_CLOSE:
            self._remove_icon()
            if user32 is not None:
                user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            self._remove_icon()
            if user32 is not None:
                user32.PostQuitMessage(0)
            return 0

        if user32 is not None:
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))
        return 0

    def _run_message_loop(self) -> None:
        assert _WNDPROC is not None
        hinstance = None
        class_registered = False
        hwnd = None

        try:
            user32, shell32, kernel32 = _configure_win32_apis()
            self._user32 = user32
            self._shell32 = shell32
            self._kernel32 = kernel32
            self._taskbar_created_msg = int(user32.RegisterWindowMessageW("TaskbarCreated"))
            self._icon_handle = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
            hinstance = kernel32.GetModuleHandleW(None)

            wndproc = _WNDPROC(self._handle_window_message)
            self._wndproc_ref = wndproc

            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = ctypes.cast(wndproc, ctypes.c_void_p).value
            wc.hInstance = hinstance
            wc.lpszClassName = self._class_name

            if not user32.RegisterClassExW(ctypes.byref(wc)):
                self._ready.set()
                return
            class_registered = True

            hwnd = user32.CreateWindowExW(
                0,
                self._class_name,
                "AudioHubTrayWindow",
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                hinstance,
                None,
            )
            if not hwnd:
                self._ready.set()
                return

            if not self._add_icon(hwnd):
                user32.DestroyWindow(hwnd)
                hwnd = None
                self._ready.set()
                return

            with self._lock:
                self._hwnd = hwnd
                self._running = True
            self._started_ok = True
            self._ready.set()

            msg = _MSG()
            while True:
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            self._started_ok = False
            self._ready.set()
        finally:
            self._remove_icon()
            if class_registered and self._user32 is not None and hinstance is not None:
                self._user32.UnregisterClassW(self._class_name, hinstance)
            with self._lock:
                self._running = False
                self._hwnd = None
