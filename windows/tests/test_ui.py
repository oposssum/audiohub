"""Unit tests for Windows Tkinter UI, mode isolation, discovery list, and persistence."""

from __future__ import annotations

import asyncio
import time
import tkinter as tk
from pathlib import Path
from typing import Any

import pytest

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
        _pump_tk(root, app, delay_sec=0.08)
        assert app.current_mode is AppMode.LISTEN
        assert len(app.discovered_publishers) == 1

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
        _pump_tk(root, app, delay_sec=0.12)

        assert app.is_broadcasting is True
        assert "Listeners: 0/5" in app.listeners_count_var.get()
        assert len(fake_sd.input_streams) == 1
        assert fake_sd.input_streams[0].started is True

        # Switching back to Listen mode MUST stop the active Broadcast automatically
        app.switch_mode(AppMode.LISTEN)
        _pump_tk(root, app, delay_sec=0.12)

        assert app.current_mode is AppMode.LISTEN
        assert app.is_broadcasting is False
        assert fake_sd.input_streams[0].stopped is True
        assert fake_sd.input_streams[0].closed is True

        app.shutdown()
        saved = load_settings(cfg_path)
        assert saved.publisher_name == "DeskStation"
    finally:
        app.shutdown()