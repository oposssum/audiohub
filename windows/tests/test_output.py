"""Unit tests for Windows audio output device selection, PortAudio callback, and config."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

import pytest

from audio_hub.audio import BufferProfile, JitterBuffer
from audio_hub.config import ListenerAudioConfig, get_default_config_path
from audio_hub.output import (
    AudioOutput,
    AudioOutputError,
    list_output_devices,
    resolve_output_device,
)
from audio_hub.protocol import BYTES_PER_SAMPLE, PAYLOAD_BYTES, SAMPLES_PER_FRAME


class FakePortAudioError(Exception):
    """Test double for sounddevice.PortAudioError."""


class FakeRawOutputStream:
    """In-memory stub for sounddevice.RawOutputStream."""

    def __init__(
        self,
        *,
        samplerate: int,
        blocksize: int,
        device: int | str | None,
        channels: int,
        dtype: str,
        latency: str | float,
        callback: Any,
        finished_callback: Any = None,
        fail_on_start: bool = False,
    ) -> None:
        self.samplerate = samplerate
        self.blocksize = blocksize
        self.device = device
        self.channels = channels
        self.dtype = dtype
        self.latency = latency
        self.callback = callback
        self.finished_callback = finished_callback
        self._fail_on_start = fail_on_start
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        if self._fail_on_start:
            raise FakePortAudioError("Failed to start audio stream")
        self.started = True
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True
        self.started = False

    def close(self) -> None:
        self.closed = True
        self.started = False

    def render_frames(self, frames: int, status: Any = 0) -> bytes:
        """Simulate PortAudio invoking the audio callback for `frames` stereo samples."""
        outdata = bytearray(frames * self.channels * 2)
        self.callback(outdata, frames, None, status)
        return bytes(outdata)

    def simulate_disconnect(self) -> None:
        """Simulate PortAudio stopping the stream when hardware is unplugged."""
        self.started = False
        if self.finished_callback is not None:
            self.finished_callback()


class FakeDefaultDevice:
    def __init__(self, input_idx: int, output_idx: int) -> None:
        self.device = (input_idx, output_idx)


class FakeSoundDevice:
    """Configurable test double for the sounddevice module."""

    PortAudioError = FakePortAudioError

    def __init__(
        self,
        devices: list[dict[str, Any]] | None = None,
        *,
        default_output: int = 1,
        hostapis: list[dict[str, Any]] | None = None,
        fail_query: bool = False,
        failing_devices: set[int | str] | None = None,
    ) -> None:
        self._devices = (
            [
                {
                    "name": "Microphone (Realtek)",
                    "hostapi": 0,
                    "max_input_channels": 2,
                    "max_output_channels": 0,
                    "default_samplerate": 48000.0,
                },
                {
                    "name": "Speakers (Realtek)",
                    "hostapi": 0,
                    "max_input_channels": 0,
                    "max_output_channels": 2,
                    "default_samplerate": 48000.0,
                },
                {
                    "name": "Headphones (USB DAC)",
                    "hostapi": 1,
                    "max_input_channels": 0,
                    "max_output_channels": 2,
                    "default_samplerate": 44100.0,
                },
                {
                    "name": "Mono Beeper",
                    "hostapi": 0,
                    "max_input_channels": 0,
                    "max_output_channels": 1,
                    "default_samplerate": 48000.0,
                },
            ]
            if devices is None
            else devices
        )
        self._hostapis = (
            [{"name": "MME"}, {"name": "Windows WASAPI"}]
            if hostapis is None
            else hostapis
        )
        self.default = FakeDefaultDevice(-1, default_output)
        self.fail_query = fail_query
        self.failing_devices: set[int | str] = set(failing_devices or ())
        self.created_streams: list[FakeRawOutputStream] = []

    def query_devices(self) -> list[dict[str, Any]]:
        if self.fail_query:
            raise FakePortAudioError("PortAudio host API unavailable")
        return list(self._devices)

    def query_hostapis(self) -> list[dict[str, Any]]:
        if self.fail_query:
            raise FakePortAudioError("PortAudio host API unavailable")
        return list(self._hostapis)

    def RawOutputStream(self, **kwargs: Any) -> FakeRawOutputStream:
        device = kwargs.get("device")
        if device in self.failing_devices:
            raise FakePortAudioError(f"Cannot open device: {device!r}")
        stream = FakeRawOutputStream(**kwargs)
        self.created_streams.append(stream)
        return stream


def test_listener_audio_config_defaults_and_validation() -> None:
    cfg = ListenerAudioConfig()
    assert cfg.sample_rate == 48_000
    assert cfg.channels == 2
    assert cfg.blocksize == SAMPLES_PER_FRAME
    assert cfg.latency == "low"
    assert cfg.output_device is None
    assert cfg.buffer_profile is BufferProfile.STABLE_WIFI
    assert cfg.volume == 1.0

    config_path = get_default_config_path()
    assert isinstance(config_path, Path)
    assert config_path.name == "config.json"

    with pytest.raises(ValueError):
        ListenerAudioConfig(sample_rate=44_100)
    with pytest.raises(ValueError):
        ListenerAudioConfig(channels=1)
    with pytest.raises(ValueError):
        ListenerAudioConfig(blocksize=-1)
    with pytest.raises(ValueError):
        ListenerAudioConfig(blocksize=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ListenerAudioConfig(volume=-0.05)
    with pytest.raises(ValueError):
        ListenerAudioConfig(volume=2.5)
    with pytest.raises(ValueError):
        ListenerAudioConfig(volume=float("nan"))
    with pytest.raises(ValueError):
        ListenerAudioConfig(volume=True)  # type: ignore[arg-type]


def test_list_and_resolve_output_devices() -> None:
    fake_sd = FakeSoundDevice(default_output=1)
    devices = list_output_devices(sd_module=fake_sd)

    # Microphone (0 output channels) and Mono Beeper (1 output channel) are filtered out
    assert [d.index for d in devices] == [1, 2]
    assert devices[0].name == "Speakers (Realtek)"
    assert devices[0].hostapi_name == "MME"
    assert devices[0].is_default is True
    assert devices[1].name == "Headphones (USB DAC)"
    assert devices[1].hostapi_name == "Windows WASAPI"
    assert devices[1].is_default is False

    assert resolve_output_device(None, sd_module=fake_sd) == devices[0]
    assert resolve_output_device(2, sd_module=fake_sd) == devices[1]
    assert resolve_output_device("usb dac", sd_module=fake_sd) == devices[1]

    with pytest.raises(AudioOutputError):
        resolve_output_device(0, sd_module=fake_sd)
    with pytest.raises(AudioOutputError):
        resolve_output_device(99, sd_module=fake_sd)
    with pytest.raises(AudioOutputError):
        resolve_output_device("Nonexistent Speakers", sd_module=fake_sd)


def test_list_output_devices_wraps_portaudio_errors() -> None:
    fake_sd = FakeSoundDevice(fail_query=True)
    with pytest.raises(AudioOutputError):
        list_output_devices(sd_module=fake_sd)


def test_audio_output_callback_handles_gating_volume_and_arbitrary_blocksizes() -> None:
    fake_sd = FakeSoundDevice(default_output=1)
    jb = JitterBuffer(target_frames=2, max_frames=10)
    output = AudioOutput(jb, config=ListenerAudioConfig(volume=0.5), sd_module=fake_sd)

    output.start()
    assert output.is_running is True
    assert len(fake_sd.created_streams) == 1
    stream = fake_sd.created_streams[0]
    assert stream.started is True
    assert stream.samplerate == 48_000
    assert stream.channels == 2
    assert stream.dtype == "int16"

    # Before pre-buffer target (2 frames) is reached, callback outputs silence
    raw_frame = struct.pack("<2h", 1000, -1000) * SAMPLES_PER_FRAME
    jb.push_packet(0, raw_frame)
    silent_block = stream.render_frames(SAMPLES_PER_FRAME)
    assert silent_block == b"\x00" * PAYLOAD_BYTES
    assert output.stats().silence_callbacks == 1

    # Pushing the 2nd frame unlocks playback; request arbitrary non-240 blocksizes (100 + 140)
    jb.push_packet(1, raw_frame)
    part1 = stream.render_frames(100)
    part2 = stream.render_frames(140)
    assert len(part1) == 100 * BYTES_PER_SAMPLE
    assert len(part2) == 140 * BYTES_PER_SAMPLE

    expected_scaled = struct.pack("<2h", 500, -500) * SAMPLES_PER_FRAME
    assert part1 + part2 == expected_scaled

    output.stop()
    assert output.is_running is False
    assert stream.stopped is True
    assert stream.closed is True


def test_audio_output_stitches_drift_compensated_frames_seamlessly() -> None:
    fake_sd = FakeSoundDevice(default_output=1)
    jb = JitterBuffer(target_frames=2, max_frames=10)
    output = AudioOutput(jb, sd_module=fake_sd)
    output.start()
    stream = fake_sd.created_streams[0]

    # Simulate a 239-sample frame (956 bytes, after zero-crossing sample drop) + full 240-sample frame
    short_frame = struct.pack("<2h", 300, -300) * (SAMPLES_PER_FRAME - 1)
    full_frame = struct.pack("<2h", 700, -700) * SAMPLES_PER_FRAME
    jb.push_packet(0, short_frame)
    jb.push_packet(1, full_frame)

    rendered = stream.render_frames(SAMPLES_PER_FRAME)
    assert len(rendered) == PAYLOAD_BYTES
    assert rendered == short_frame + struct.pack("<2h", 700, -700)
    output.stop()


def test_audio_output_device_switch_and_error_cleanup() -> None:
    fake_sd = FakeSoundDevice(default_output=1, failing_devices={99})
    jb = JitterBuffer(target_frames=2, max_frames=10)
    output = AudioOutput(jb, sd_module=fake_sd)

    output.start()
    first_stream = fake_sd.created_streams[0]
    assert first_stream.device is None

    # Switch to USB DAC (device index 2)
    output.set_device(2)
    assert first_stream.stopped is True
    assert first_stream.closed is True
    assert output.is_running is True
    assert output.device == 2
    second_stream = fake_sd.created_streams[1]
    assert second_stream.device == 2
    assert second_stream.started is True

    # Switching to an unavailable device raises AudioOutputError and leaves stream closed
    with pytest.raises(AudioOutputError):
        output.set_device(99)
    assert second_stream.closed is True
    assert output.is_running is False


def test_audio_output_handles_disconnect_callback_and_default_recovery() -> None:
    fake_sd = FakeSoundDevice(default_output=1)
    jb = JitterBuffer(target_frames=2, max_frames=10)
    disconnect_events: list[str] = []

    output = AudioOutput(
        jb,
        config=ListenerAudioConfig(output_device=2),
        sd_module=fake_sd,
        on_device_disconnected=disconnect_events.append,
    )
    output.start()
    stream = fake_sd.created_streams[0]
    assert output.is_running is True

    # Simulate USB device unplugged while playing
    stream.simulate_disconnect()
    assert output.is_running is False
    assert output.disconnected is True
    assert output.stats().device_disconnects == 1
    assert len(disconnect_events) == 1

    # Recover onto system default output device
    assert output.recover_default_device() is True
    assert output.is_running is True
    assert output.disconnected is False
    assert output.device is None
    assert fake_sd.created_streams[-1].device is None
    output.stop()