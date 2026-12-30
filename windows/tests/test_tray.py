"""Unit tests for Windows system tray helper and AudioHubApp tray lifecycle."""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from pathlib import Path
from typing import Any

import pytest

from audio_hub.network import DiscoveredPublisher
from audio_hub.tray import (
    MENU_ID_QUIT,
    MENU_ID_RESTORE,
    NOTIFYICONDATAW,
    SystemTrayIcon,
    resolve_menu_action,
)
from audio_hub.ui import AudioHubApp


class _FakeTray:
    def __init__(self, *, on_restore: Any, on_quit: Any, tooltip: str, start_ok: bool = True) -> None:
        self.on_restore = on_restore
        self.on_quit = on_quit
        self.tooltip = tooltip
        self.start_ok = start_ok
        self.started = False
        self.stopped = False

    def start(self) -> bool:
        if self.start_ok:
            self.started = True
        return self.start_ok

    def stop(self) -> None:
        self.stopped = True
        self.started = False


class _FakeSoundDevice:
    PortAudioError = RuntimeError

    def query_hostapis(self) -> list[dict[str, Any]]:
        return []

    def query_devices(self) -> list[dict[str, Any]]:
        return []


def _create_tk_root() -> tk.Tk:
    try:
        root = tk.Tk()
        root.withdraw()
        return root
    except tk.TclError as exc:
        pytest.skip(f"Tkinter display unavailable in test environment: {exc}")


def test_resolve_menu_action_maps_restore_and_quit() -> None:
    assert resolve_menu_action(MENU_ID_RESTORE) == "restore"
    assert resolve_menu_action(MENU_ID_QUIT) == "quit"
    assert resolve_menu_action(9999) is None


def test_notifyicondataw_struct_has_valid_size_and_tooltip_limit() -> None:
    data = NOTIFYICONDATAW()
    data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    data.szTip = "AudioHub v1.0.0"
    assert data.cbSize >= 500
    assert data.szTip == "AudioHub v1.0.0"


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 tray smoke test requires Windows")
def test_system_tray_icon_starts_and_stops_cleanly() -> None:
    restored = False
    quit_called = False

    def _on_restore() -> None:
        nonlocal restored
        restored = True

    def _on_quit() -> None:
        nonlocal quit_called
        quit_called = True

    tray = SystemTrayIcon(
        tooltip="AudioHub Test",
        on_restore=_on_restore,
        on_quit=_on_quit,
    )
    assert tray.start() is True
    assert tray.is_running is True
    tray.stop()
    assert tray.is_running is False
    assert restored is False
    assert quit_called is False


def test_ui_close_minimizes_to_tray_and_restore_or_quit_works(tmp_path: Path) -> None:
    root = _create_tk_root()
    created: list[_FakeTray] = []

    def _tray_factory(*, tooltip: str, on_restore: Any, on_quit: Any) -> _FakeTray:
        tray = _FakeTray(tooltip=tooltip, on_restore=on_restore, on_quit=on_quit)
        created.append(tray)
        return tray

    async def _empty_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return []

    app = AudioHubApp(
        root,
        config_path=tmp_path / "config.json",
        sd_module=_FakeSoundDevice(),
        discover_fn=_empty_discover,
        poll_interval_ms=25,
        tray_factory=_tray_factory,
    )
    try:
        assert len(created) == 1
        tray = created[0]
        assert tray.started is True

        # Clicking close (X) minimizes to tray instead of shutting down
        app.minimize_to_tray()
        assert app.is_in_tray is True
        assert root.state() == "withdrawn"

        # Restore from tray brings window back
        tray.on_restore()
        app.flush_ui()
        assert app.is_in_tray is False
        assert root.state() == "normal"

        # Minimize again, then quit from tray shuts down completely and stops tray
        app.minimize_to_tray()
        assert app.is_in_tray is True
        tray.on_quit()
        app.flush_ui()
        assert tray.stopped is True
    finally:
        app.shutdown()


def test_ui_falls_back_to_shutdown_when_tray_unavailable(tmp_path: Path) -> None:
    root = _create_tk_root()

    def _failing_tray_factory(*, tooltip: str, on_restore: Any, on_quit: Any) -> _FakeTray:
        return _FakeTray(tooltip=tooltip, on_restore=on_restore, on_quit=on_quit, start_ok=False)

    async def _empty_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return []

    app = AudioHubApp(
        root,
        config_path=tmp_path / "config.json",
        sd_module=_FakeSoundDevice(),
        discover_fn=_empty_discover,
        poll_interval_ms=25,
        tray_factory=_failing_tray_factory,
    )
    app.minimize_to_tray()
    assert app.is_in_tray is False
    assert app.is_shutting_down is True
