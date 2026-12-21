"""Unit tests for Windows Tkinter UI, mode isolation, discovery list, and persistence."""

from __future__ import annotations

import asyncio
import contextlib
import time
import tkinter as tk
from pathlib import Path
from typing import Any

import pytest

from audio_hub import __version__
from audio_hub.audio import BufferProfile
from audio_hub.network import DiscoveredPublisher
from audio_hub.publisher_server import PublisherServer
from audio_hub.settings import AppMode, load_settings
from audio_hub.ui import AsyncioBridge, AudioHubApp


class _FakeRawStream:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def close(self) -> None:
        self.closed = True


class _FakeDefault:
    def __init__(self) -> None:
        self.device = (0, 1)


class _FakeSoundDevice:
    PortAudioError = RuntimeError

    class WasapiSettings:
        def __init__(self, *, loopback: bool = False) -> None:
            self.loopback = loopback

    def __init__(self) -> None:
        self.default = _FakeDefault()
        self.output_streams: list[_FakeRawStream] = []
        self.input_streams: list[_FakeRawStream] = []

    def query_hostapis(self) -> list[dict[str, Any]]:
        return [{"name": "Windows WASAPI", "default_output_device": 1}]

    def query_devices(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "Speakers (Realtek)",
                "hostapi": 0,
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 48000.0,
            },
            {
                "name": "Headphones (USB DAC)",
                "hostapi": 0,
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 48000.0,
            },
        ]

    def RawOutputStream(self, **kwargs: Any) -> _FakeRawStream:
        stream = _FakeRawStream(**kwargs)
        self.output_streams.append(stream)
        return stream

    def RawInputStream(self, **kwargs: Any) -> _FakeRawStream:
        stream = _FakeRawStream(**kwargs)
        self.input_streams.append(stream)
        return stream


def _create_tk_root() -> tk.Tk:
    try:
        root = tk.Tk()
        root.withdraw()
        return root
    except tk.TclError as exc:
        pytest.skip(f"Tkinter display unavailable in test environment: {exc}")


def _pump_tk(root: tk.Tk, app: AudioHubApp | None = None, *, delay_sec: float = 0.08) -> None:
    deadline = time.monotonic() + delay_sec
    while time.monotonic() < deadline:
        if app is not None:
            app.flush_ui()
        root.update()
        time.sleep(0.005)
    if app is not None:
        app.flush_ui()
    root.update()


def _wait_tk_until(
    root: tk.Tk,
    app: AudioHubApp,
    predicate: Any,
    *,
    timeout_sec: float = 1.5,
) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        app.flush_ui()
        root.update()
        if predicate():
            return
        time.sleep(0.01)
    app.flush_ui()
    root.update()
    assert predicate()


def test_ui_window_title_displays_app_version(tmp_path: Path) -> None:
    root = _create_tk_root()
    cfg_path = tmp_path / "config.json"
    fake_sd = _FakeSoundDevice()

    async def _empty_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return []

    app = AudioHubApp(
        root,
        config_path=cfg_path,
        sd_module=fake_sd,
        discover_fn=_empty_discover,
        poll_interval_ms=25,
    )
    try:
        assert root.title() == f"AudioHub v{__version__}"
    finally:
        app.shutdown()


def test_asyncio_bridge_executes_coroutines_and_stops_cleanly() -> None:
    bridge = AsyncioBridge()
    bridge.start()
    try:
        async def _add(a: int, b: int) -> int:
            await asyncio.sleep(0.01)
            return a + b

        fut = bridge.submit(_add(17, 25))
        assert fut.result(timeout=1.0) == 42
    finally:
        bridge.stop()


def test_ui_listen_discovery_controls_and_persistence(tmp_path: Path) -> None:
    root = _create_tk_root()
    cfg_path = tmp_path / "config.json"
    fake_sd = _FakeSoundDevice()

    discovered = [
        DiscoveredPublisher(
            stream_id="00112233-4455-6677-8899-aabbccddeeff",
            publisher_name="Pixel 8",
            platform="android",
            host="192.168.1.77",
            tcp_port=45800,
            listeners=1,
            max_listeners=5,
        )
    ]

    async def _fake_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return list(discovered)

    app = AudioHubApp(
        root,
        config_path=cfg_path,
        sd_module=fake_sd,
        discover_fn=_fake_discover,
        poll_interval_ms=25,
    )
    try:
        _wait_tk_until(root, app, lambda: len(app.discovered_publishers) == 1)
        assert app.current_mode is AppMode.LISTEN

        # Select discovered publisher -> populates Host and Port fields
        app.select_discovered_index(0)
        root.update()
        assert app.host_var.get() == "192.168.1.77"
        assert app.port_var.get() == "45800"

        # Adjust volume, buffer profile, auto-reconnect, and output device
        app.volume_var.set(140.0)
        app._on_volume_changed("140.0")
        app.buffer_profile_var.set(BufferProfile.LOW_LATENCY.display_name)
        app._on_buffer_profile_changed()
        app.auto_reconnect_var.set(False)
        app._on_auto_reconnect_changed()
        app.output_device_var.set("Headphones (USB DAC)")
        app._on_output_device_changed()
        root.update()

        app.shutdown()

        persisted = load_settings(cfg_path)
        assert persisted.mode is AppMode.LISTEN
        assert persisted.last_host == "192.168.1.77"
        assert persisted.last_port == 45800
        assert persisted.volume == pytest.approx(1.4)
        assert persisted.buffer_profile is BufferProfile.LOW_LATENCY
        assert persisted.auto_reconnect is False
        assert persisted.output_device == "Headphones (USB DAC)"
    finally:
        app.shutdown()


def test_ui_mutually_exclusive_modes_and_broadcast_lifecycle(tmp_path: Path) -> None:
    root = _create_tk_root()
    cfg_path = tmp_path / "config.json"
    fake_sd = _FakeSoundDevice()

    async def _empty_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return []

    def _ephemeral_server_factory(**kwargs: Any) -> PublisherServer:
        kwargs["bind_host"] = "127.0.0.1"
        kwargs["tcp_port"] = 0
        kwargs["discovery_port"] = 0
        kwargs["bye_broadcast_port"] = 0
        return PublisherServer(**kwargs)

    app = AudioHubApp(
        root,
        config_path=cfg_path,
        sd_module=fake_sd,
        discover_fn=_empty_discover,
        server_factory=_ephemeral_server_factory,
        poll_interval_ms=25,
    )
    try:
        # Switch to Broadcast mode and start streaming
        app.switch_mode(AppMode.BROADCAST)
        app.publisher_name_var.set("DeskStation")
        app.toggle_broadcast()
        _wait_tk_until(root, app, lambda: app.is_broadcasting)

        assert "Listeners: 0/5" in app.listeners_count_var.get()
        assert len(fake_sd.input_streams) == 1
        assert fake_sd.input_streams[0].started is True

        # Switching back to Listen mode MUST stop the active Broadcast automatically
        app.switch_mode(AppMode.LISTEN)
        _pump_tk(root, app, delay_sec=0.06)

        assert app.current_mode is AppMode.LISTEN
        assert app.is_broadcasting is False
        assert fake_sd.input_streams[0].stopped is True
        assert fake_sd.input_streams[0].closed is True

        app.shutdown()
        saved = load_settings(cfg_path)
        assert saved.publisher_name == "DeskStation"
    finally:
        app.shutdown()


def test_ui_broadcast_start_failure_reports_error_and_keeps_poll_loop_alive(tmp_path: Path) -> None:
    root = _create_tk_root()
    cfg_path = tmp_path / "config.json"
    fake_sd = _FakeSoundDevice()

    def _failing_raw_input(**_kwargs: Any) -> _FakeRawStream:
        raise RuntimeError("Simulated WASAPI loopback open failure")

    fake_sd.RawInputStream = _failing_raw_input  # type: ignore[method-assign]

    async def _empty_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return []

    def _ephemeral_server_factory(**kwargs: Any) -> PublisherServer:
        kwargs["bind_host"] = "127.0.0.1"
        kwargs["tcp_port"] = 0
        kwargs["discovery_port"] = 0
        kwargs["bye_broadcast_port"] = 0
        return PublisherServer(**kwargs)

    app = AudioHubApp(
        root,
        config_path=cfg_path,
        sd_module=fake_sd,
        discover_fn=_empty_discover,
        server_factory=_ephemeral_server_factory,
        poll_interval_ms=25,
    )
    try:
        app.switch_mode(AppMode.BROADCAST)
        app.toggle_broadcast()
        # Second immediate click while starting must be ignored
        app.toggle_broadcast()
        _wait_tk_until(
            root,
            app,
            lambda: (
                app.broadcast_button_var.get() == "Start Broadcast"
                and "Broadcast failed:" in app.broadcast_status_var.get()
            ),
        )

        assert app.is_broadcasting is False
        assert "Simulated WASAPI loopback open failure" in app.broadcast_status_var.get()
        assert app._poll_after_id is not None
    finally:
        app.shutdown()


def test_ui_buffer_profile_switch_to_low_latency_preserves_active_listener_session(
    tmp_path: Path,
) -> None:
    root = _create_tk_root()
    cfg_path = tmp_path / "config.json"
    fake_sd = _FakeSoundDevice()

    async def _empty_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return []

    server = PublisherServer(
        publisher_name="AndroidPub",
        bind_host="127.0.0.1",
        tcp_port=0,
        discovery_port=0,
        bye_broadcast_port=0,
    )
    app = AudioHubApp(
        root,
        config_path=cfg_path,
        sd_module=fake_sd,
        discover_fn=_empty_discover,
        poll_interval_ms=25,
    )
    try:
        app._bridge.submit(server.start()).result(timeout=1.0)
        app.host_var.set("127.0.0.1")
        app.port_var.set(str(server.tcp_port))

        app.start_listen()
        _wait_tk_until(root, app, lambda: app.is_listening and server.listeners_count == 1)
        assert app.listen_button_var.get() == "Disconnect"
        initial_streams_count = len(fake_sd.output_streams)

        # Hot-switch buffer profile to Low Latency during active stream
        app.buffer_profile_var.set(BufferProfile.LOW_LATENCY.display_name)
        app._on_buffer_profile_changed()
        _pump_tk(root, app, delay_sec=0.06)

        assert app.is_listening is True
        assert app.listen_button_var.get() == "Disconnect"
        assert app._audio_output.is_running is True
        assert app._jitter_buffer.profile is BufferProfile.LOW_LATENCY
        assert app._jitter_buffer.target_frames == 9
        assert app._jitter_buffer.max_frames == 27
        assert server.listeners_count == 1
        assert len(fake_sd.output_streams) == initial_streams_count

        # Manual disconnect and reconnect under Low Latency must also succeed cleanly
        app.stop_listen()
        _wait_tk_until(
            root,
            app,
            lambda: (
                not app.is_listening
                and app.listen_button_var.get() == "Connect"
                and server.listeners_count == 0
            ),
        )

        app.start_listen()
        _wait_tk_until(root, app, lambda: app.is_listening and server.listeners_count == 1)
        assert app.listen_button_var.get() == "Disconnect"
        assert app._audio_output.is_running is True
    finally:
        with contextlib.suppress(Exception):
            app._bridge.submit(server.stop()).result(timeout=1.0)
        app.shutdown()


def test_ui_rapid_disconnect_connect_waits_for_leave_flush(tmp_path: Path) -> None:
    root = _create_tk_root()
    cfg_path = tmp_path / "config.json"
    fake_sd = _FakeSoundDevice()

    async def _empty_discover(**_kwargs: Any) -> list[DiscoveredPublisher]:
        return []

    server = PublisherServer(
        publisher_name="AndroidPub",
        bind_host="127.0.0.1",
        tcp_port=0,
        discovery_port=0,
        bye_broadcast_port=0,
    )
    app = AudioHubApp(
        root,
        config_path=cfg_path,
        sd_module=fake_sd,
        discover_fn=_empty_discover,
        poll_interval_ms=25,
    )
    try:
        app._bridge.submit(server.start()).result(timeout=1.0)
        app.host_var.set("127.0.0.1")
        app.port_var.set(str(server.tcp_port))

        app.start_listen()
        _wait_tk_until(root, app, lambda: app.is_listening and server.listeners_count == 1)
        streams_before = len(fake_sd.output_streams)

        # Disconnect starts asynchronous LEAVE teardown; the button must reflect that
        app.stop_listen()
        assert app.listen_button_var.get() == "Disconnecting..."
        assert app._connect_btn.instate(["disabled"])
        assert app.is_listening is False

        # A rapid second click while disconnecting must be ignored
        app.toggle_listen()
        assert app.listen_button_var.get() == "Disconnecting..."
        assert app.is_listening is False
        assert app._audio_output.is_running is False
        assert len(fake_sd.output_streams) == streams_before

        # Button re-enables only after LEAVE is flushed and the publisher frees the slot
        _wait_tk_until(
            root,
            app,
            lambda: (
                app.listen_button_var.get() == "Connect"
                and server.listeners_count == 0
            ),
        )
        assert not app._connect_btn.instate(["disabled"])
        assert app.is_listening is False

        # A subsequent connect after teardown completes must work normally
        app.start_listen()
        _wait_tk_until(root, app, lambda: app.is_listening and server.listeners_count == 1)
        assert app.listen_button_var.get() == "Disconnect"
    finally:
        with contextlib.suppress(Exception):
            app._bridge.submit(server.stop()).result(timeout=1.0)
        app.shutdown()