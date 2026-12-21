"""Unit tests for Windows WASAPI Loopback audio capture, resampling, and silence pacing."""

from __future__ import annotations

import math
import sys
import threading
import time
from array import array
from typing import Any

import pytest

from audio_hub.capture import (
    SILENCE_FRAME,
    AudioCapture,
    AudioCaptureError,
    PublisherCaptureConfig,
    Stereo48kConverter,
    list_loopback_devices,
    resolve_loopback_device,
)
from audio_hub.protocol import (
    BYTES_PER_SAMPLE,
    CHANNELS,
    PAYLOAD_BYTES,
    SAMPLES_PER_FRAME,
    SAMPLE_RATE,
)


class _FakePortAudioError(RuntimeError):
    """Simulated PortAudio exception for unit tests."""


class _FakeWasapiSettings:
    """Simulated sounddevice.WasapiSettings helper."""

    def __init__(self, *, exclusive: bool = False, loopback: bool = False) -> None:
        self.exclusive = exclusive
        self.loopback = loopback


class _FakeRawInputStream:
    """Simulated PortAudio RawInputStream capturing constructor kwargs and lifecycle."""

    def __init__(self, sd_module: _FakeSoundDeviceModule, **kwargs: Any) -> None:
        self._sd = sd_module
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.closed = False
        self.callback = kwargs.get("callback")
        self.finished_callback = kwargs.get("finished_callback")

        if sd_module.fail_open_channels is not None and kwargs.get("channels") in sd_module.fail_open_channels:
            raise _FakePortAudioError("Invalid number of channels")
        if sd_module.fail_open_always:
            raise _FakePortAudioError("Simulated WASAPI open failure")

        sd_module.opened_streams.append(self)

    def start(self) -> None:
        if self._sd.fail_start:
            raise _FakePortAudioError("Simulated WASAPI start failure")
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def close(self) -> None:
        self.closed = True


class _FakeDefault:
    def __init__(self, device: tuple[int, int]) -> None:
        self.device = device


class _FakeSoundDeviceModule:
    """In-memory fake sounddevice module for deterministic WASAPI loopback tests."""

    PortAudioError = _FakePortAudioError
    WasapiSettings = _FakeWasapiSettings

    def __init__(self) -> None:
        self.default = _FakeDefault((0, 1))
        self.hostapis = [
            {"name": "MME", "default_input_device": 0, "default_output_device": 1},
            {"name": "Windows WASAPI", "default_input_device": 2, "default_output_device": 4},
        ]
        self.devices = [
            {
                "name": "MME Mic",
                "hostapi": 0,
                "max_input_channels": 2,
                "max_output_channels": 0,
                "default_samplerate": 44100.0,
            },
            {
                "name": "MME Speakers",
                "hostapi": 0,
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 44100.0,
            },
            {
                "name": "WASAPI Microphone",
                "hostapi": 1,
                "max_input_channels": 1,
                "max_output_channels": 0,
                "default_samplerate": 48000.0,
            },
            {
                "name": "Headphones (Realtek WASAPI)",
                "hostapi": 1,
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 44100.0,
            },
            {
                "name": "Speakers (USB DAC WASAPI)",
                "hostapi": 1,
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 48000.0,
            },
            {
                "name": "AVR Surround (HDMI WASAPI)",
                "hostapi": 1,
                "max_input_channels": 0,
                "max_output_channels": 6,
                "default_samplerate": 96000.0,
            },
        ]
        self.opened_streams: list[_FakeRawInputStream] = []
        self.fail_open_channels: set[int] | None = None
        self.fail_open_always = False
        self.fail_start = False

    def query_devices(self) -> list[dict[str, Any]]:
        return list(self.devices)

    def query_hostapis(self) -> list[dict[str, Any]]:
        return list(self.hostapis)

    def RawInputStream(self, **kwargs: Any) -> _FakeRawInputStream:
        return _FakeRawInputStream(self, **kwargs)


def _generate_sine_pcm16(
    sample_rate: int,
    channels: int,
    num_frames: int,
    *,
    freq_hz: float = 1000.0,
    amplitude: int = 12000,
    start_frame: int = 0,
) -> bytes:
    samples = array("h")
    for i in range(num_frames):
        val = int(round(amplitude * math.sin(2.0 * math.pi * freq_hz * (start_frame + i) / sample_rate)))
        for ch in range(channels):
            samples.append(val if ch % 2 == 0 else -val)
    return samples.tobytes()


def test_publisher_capture_config_validation() -> None:
    default_cfg = PublisherCaptureConfig()
    assert default_cfg.device is None
    assert default_cfg.blocksize == 0
    assert default_cfg.max_queue_frames == 200
    assert default_cfg.silence_pause_threshold_ms == 15.0

    with pytest.raises(ValueError):
        PublisherCaptureConfig(blocksize=-1)
    with pytest.raises(ValueError):
        PublisherCaptureConfig(blocksize=True)
    with pytest.raises(ValueError):
        PublisherCaptureConfig(max_queue_frames=0)
    with pytest.raises(ValueError):
        PublisherCaptureConfig(silence_pause_threshold_ms=2.0)
    with pytest.raises(ValueError):
        PublisherCaptureConfig(silence_pause_threshold_ms=float("nan"))


def test_list_and_resolve_loopback_devices_filters_wasapi_outputs() -> None:
    fake_sd = _FakeSoundDeviceModule()
    devices = list_loopback_devices(sd_module=fake_sd)

    # Only WASAPI playback devices (indices 3, 4, 5) are eligible for loopback
    assert [d.index for d in devices] == [3, 4, 5]
    assert all("WASAPI" in d.hostapi_name for d in devices)
    assert [d.is_default for d in devices] == [False, True, False]

    default_dev = resolve_loopback_device(None, sd_module=fake_sd)
    assert default_dev.index == 4
    assert default_dev.name == "Speakers (USB DAC WASAPI)"

    by_index = resolve_loopback_device(3, sd_module=fake_sd)
    assert by_index.name == "Headphones (Realtek WASAPI)"

    by_substring = resolve_loopback_device("hdmi", sd_module=fake_sd)
    assert by_substring.index == 5

    # Reject non-WASAPI output device, input-only microphone, and unknown names
    with pytest.raises(AudioCaptureError):
        resolve_loopback_device(1, sd_module=fake_sd)
    with pytest.raises(AudioCaptureError):
        resolve_loopback_device(2, sd_module=fake_sd)
    with pytest.raises(AudioCaptureError):
        resolve_loopback_device("non-existent-device", sd_module=fake_sd)
    with pytest.raises(AudioCaptureError):
        resolve_loopback_device("   ", sd_module=fake_sd)


def test_stereo_48k_converter_passthrough_and_partial_chunk_buffering() -> None:
    converter = Stereo48kConverter(input_sample_rate=48_000, input_channels=2)
    pcm = _generate_sine_pcm16(48_000, 2, SAMPLES_PER_FRAME)
    assert len(pcm) == PAYLOAD_BYTES

    # Feed 100 frames (400 B), then 140 frames (560 B) -> emits one exact 960 B frame
    part1 = pcm[: 100 * BYTES_PER_SAMPLE]
    part2 = pcm[100 * BYTES_PER_SAMPLE :]

    assert converter.process(part1) == []
    frames = converter.process(part2)
    assert len(frames) == 1
    assert frames[0] == pcm


def test_stereo_48k_converter_mono_and_surround_downmix_with_clamping() -> None:
    # Mono -> Stereo duplication
    mono_conv = Stereo48kConverter(input_sample_rate=48_000, input_channels=1)
    mono_samples = array("h", [1234, -5678] * 120)  # 240 mono samples = 5 ms
    stereo_frames = mono_conv.process(mono_samples.tobytes())
    assert len(stereo_frames) == 1
    out_stereo = array("h")
    out_stereo.frombytes(stereo_frames[0])
    assert len(out_stereo) == SAMPLES_PER_FRAME * CHANNELS
    assert list(out_stereo[:4]) == [1234, 1234, -5678, -5678]

    # 5.1 Surround (6 channels: FL, FR, FC, LFE, BL, BR) -> Stereo downmix with int16 clamp
    surround_conv = Stereo48kConverter(input_sample_rate=48_000, input_channels=6)
    six_ch = array("h")
    for _ in range(SAMPLES_PER_FRAME):
        six_ch.extend([30000, -30000, 20000, 15000, 10000, -10000])
    downmixed = surround_conv.process(six_ch.tobytes())
    assert len(downmixed) == 1
    dm_samples = array("h")
    dm_samples.frombytes(downmixed[0])
    assert dm_samples[0] == 32767  # Clamped positive
    assert dm_samples[1] == -20858  # -30000 + round(0.7071*20000) + round(0.5*(-10000)) = -20858

def test_stereo_48k_converter_resamples_44100_and_96000_smoothly() -> None:
    # 100 ms of 44,100 Hz stereo audio delivered in ten 10 ms (441-frame) callbacks
    conv_44k = Stereo48kConverter(input_sample_rate=44_100, input_channels=2)
    emitted_44k: list[bytes] = []
    for chunk_idx in range(10):
        chunk = _generate_sine_pcm16(
            44_100,
            2,
            441,
            freq_hz=440.0,
            amplitude=10000,
            start_frame=chunk_idx * 441,
        )
        emitted_44k.extend(conv_44k.process(chunk))

    # Causal linear interpolation holds 1 sample of lookahead (4,799 samples = 19 frames + 239 samples);
    # feeding the next boundary sample completes the exact 20th frame (4,800 samples).
    assert len(emitted_44k) == 19
    next_boundary_sample = _generate_sine_pcm16(
        44_100,
        2,
        1,
        freq_hz=440.0,
        amplitude=10000,
        start_frame=4410,
    )
    emitted_44k.extend(conv_44k.process(next_boundary_sample))
    assert len(emitted_44k) == 20
    assert all(len(frame) == PAYLOAD_BYTES for frame in emitted_44k)

    # Verify waveform continuity across chunk boundaries (no clicks/discontinuities)
    joined = array("h")
    joined.frombytes(b"".join(emitted_44k))
    max_step = max(abs(joined[i + 2] - joined[i]) for i in range(len(joined) - 2))
    assert max_step < 1000

    # 10 ms of 96,000 Hz stereo audio (960 input frames -> 2 x 5 ms frames at 48 kHz)
    conv_96k = Stereo48kConverter(input_sample_rate=96_000, input_channels=2)
    chunk_96k = _generate_sine_pcm16(96_000, 2, 960, freq_hz=1000.0, amplitude=8000)
    emitted_96k = conv_96k.process(chunk_96k)
    assert len(emitted_96k) == 2
    assert all(len(frame) == PAYLOAD_BYTES for frame in emitted_96k)
    
def test_audio_capture_opens_wasapi_loopback_non_destructively() -> None:
    fake_sd = _FakeSoundDeviceModule()
    capture = AudioCapture(
        config=PublisherCaptureConfig(device="Headphones"),
        sd_module=fake_sd,
    )
    capture.start()
    try:
        assert capture.is_running is True
        assert len(fake_sd.opened_streams) == 1
        stream = fake_sd.opened_streams[0]
        assert stream.started is True
        assert stream.kwargs["device"] == 3
        assert stream.kwargs["samplerate"] == 44100
        assert stream.kwargs["channels"] == 2
        assert stream.kwargs["dtype"] == "int16"
        extra = stream.kwargs["extra_settings"]
        assert isinstance(extra, _FakeWasapiSettings)
        assert extra.loopback is True
    finally:
        capture.stop()

    assert capture.is_running is False
    assert fake_sd.opened_streams[0].stopped is True
    assert fake_sd.opened_streams[0].closed is True


def test_audio_capture_falls_back_to_native_surround_channels_when_stereo_rejected() -> None:
    fake_sd = _FakeSoundDeviceModule()
    fake_sd.fail_open_channels = {2}

    capture = AudioCapture(
        config=PublisherCaptureConfig(device=5),
        sd_module=fake_sd,
    )
    capture.start()
    try:
        assert len(fake_sd.opened_streams) == 1
        stream = fake_sd.opened_streams[0]
        assert stream.kwargs["device"] == 5
        assert stream.kwargs["channels"] == 6
        assert stream.kwargs["samplerate"] == 96000
    finally:
        capture.stop()


def test_audio_capture_emits_5ms_silence_during_wasapi_pause_and_resumes_live_audio() -> None:
    fake_sd = _FakeSoundDeviceModule()
    received: list[bytes] = []
    received_lock = threading.Lock()

    def on_frame(frame: bytes) -> None:
        with received_lock:
            received.append(frame)

    capture = AudioCapture(
        config=PublisherCaptureConfig(device=4, silence_pause_threshold_ms=10.0),
        sd_module=fake_sd,
        on_frame=on_frame,
    )
    capture.start()
    try:
        # Simulate Windows WASAPI pause (no callbacks fired for ~35 ms)
        time.sleep(0.035)
        with received_lock:
            silence_snapshot = list(received)

        assert len(silence_snapshot) >= 2
        assert all(frame == SILENCE_FRAME and len(frame) == PAYLOAD_BYTES for frame in silence_snapshot)

        # Resume live audio via PortAudio callback (480 stereo frames = 10 ms = 2 frames)
        stream = fake_sd.opened_streams[0]
        live_pcm = _generate_sine_pcm16(48_000, 2, 480, freq_hz=1000.0, amplitude=14000)
        stream.callback(live_pcm, 480, None, None)

        time.sleep(0.015)
        with received_lock:
            all_frames = list(received)

        non_silent = [f for f in all_frames if f != SILENCE_FRAME]
        assert len(non_silent) == 2
        assert all(len(f) == PAYLOAD_BYTES for f in non_silent)

        stats = capture.stats()
        assert stats.silence_frames_generated >= 2
        assert stats.audio_frames_captured == 2
        assert stats.frames_emitted == len(all_frames)
    finally:
        capture.stop()


def test_audio_callback_is_isolated_from_on_frame_and_handles_disconnect() -> None:
    fake_sd = _FakeSoundDeviceModule()
    callback_threads: list[int] = []
    disconnect_reasons: list[str] = []

    def on_frame(_frame: bytes) -> None:
        callback_threads.append(threading.get_ident())

    capture = AudioCapture(
        config=PublisherCaptureConfig(device=4, silence_pause_threshold_ms=500.0),
        sd_module=fake_sd,
        on_frame=on_frame,
        on_device_disconnected=disconnect_reasons.append,
    )
    capture.start()
    try:
        stream = fake_sd.opened_streams[0]
        caller_thread_id = threading.get_ident()
        pcm = _generate_sine_pcm16(48_000, 2, SAMPLES_PER_FRAME)
        stream.callback(pcm, SAMPLES_PER_FRAME, None, None)

        time.sleep(0.02)
        assert len(callback_threads) == 1
        # on_frame must execute on the background dispatcher thread, NEVER inside PortAudio callback
        assert callback_threads[0] != caller_thread_id

        # Simulate unexpected WASAPI endpoint removal
        stream.finished_callback()
        assert capture.is_running is False
        assert capture.disconnected is True
        assert disconnect_reasons == ["Audio capture device disconnected"]
    finally:
        capture.stop()

def test_audio_capture_falls_back_when_low_latency_rejected_by_wasapi_driver() -> None:
    fake_sd = _FakeSoundDeviceModule()
    original_raw_input = fake_sd.RawInputStream

    def _reject_low_latency(**kwargs: Any) -> _FakeRawInputStream:
        if kwargs.get("latency") == "low":
            raise _FakePortAudioError("Invalid device latency for WASAPI loopback")
        return original_raw_input(**kwargs)

    fake_sd.RawInputStream = _reject_low_latency  # type: ignore[method-assign]

    capture = AudioCapture(
        config=PublisherCaptureConfig(device=4, latency="low"),
        sd_module=fake_sd,
    )
    capture.start()
    try:
        assert capture.is_running is True
        assert len(fake_sd.opened_streams) == 1
        assert fake_sd.opened_streams[0].kwargs.get("latency") == "high"
    finally:
        capture.stop()


class _FakePyAudioStream:
    def __init__(self, pa_instance: _FakePyAudioInstance, **kwargs: Any) -> None:
        self._pa = pa_instance
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.closed = False
        self.active = True
        self.callback = kwargs.get("stream_callback")

    def start_stream(self) -> None:
        self.started = True

    def stop_stream(self) -> None:
        self.stopped = True
        self.active = False

    def close(self) -> None:
        self.closed = True
        self.active = False

    def is_active(self) -> bool:
        return self.active


class _FakePyAudioInstance:
    def __init__(self, module: _FakePyAudioModule) -> None:
        self._module = module
        self.terminated = False
        self.opened_streams: list[_FakePyAudioStream] = []

    def get_default_wasapi_loopback(self) -> dict[str, Any]:
        return dict(self._module.devices[1])

    def get_loopback_device_info_generator(self) -> Any:
        for dev in self._module.devices:
            if dev.get("isLoopbackDevice"):
                yield dict(dev)

    def get_host_api_info_by_index(self, index: int) -> dict[str, Any]:
        return dict(self._module.hostapis[index])

    def open(self, **kwargs: Any) -> _FakePyAudioStream:
        stream = _FakePyAudioStream(self, **kwargs)
        self.opened_streams.append(stream)
        return stream

    def terminate(self) -> None:
        self.terminated = True


class _FakePyAudioModule:
    paInt16 = 8
    paContinue = 0
    paInputOverflow = 1

    def __init__(self) -> None:
        self.hostapis = [{"name": "Windows WASAPI"}]
        self.devices = [
            {
                "index": 10,
                "name": "Speakers (Realtek) [Loopback]",
                "hostApi": 0,
                "maxInputChannels": 2,
                "defaultSampleRate": 48000.0,
                "isLoopbackDevice": True,
            },
            {
                "index": 11,
                "name": "Headphones (USB DAC) [Loopback]",
                "hostApi": 0,
                "maxInputChannels": 2,
                "defaultSampleRate": 44100.0,
                "isLoopbackDevice": True,
            },
        ]
        self.instances: list[_FakePyAudioInstance] = []

    def PyAudio(self) -> _FakePyAudioInstance:
        inst = _FakePyAudioInstance(self)
        self.instances.append(inst)
        return inst


def test_sounddevice_without_loopback_support_raises_clear_error() -> None:
    class _StockStyleWasapiSettings:
        def __init__(self, exclusive: bool = False, auto_convert: bool = False) -> None:
            self.exclusive = exclusive
            self.auto_convert = auto_convert

    fake_sd = _FakeSoundDeviceModule()
    fake_sd.WasapiSettings = _StockStyleWasapiSettings  # type: ignore[assignment]

    capture = AudioCapture(config=PublisherCaptureConfig(device="Headphones"), sd_module=fake_sd)
    with pytest.raises(AudioCaptureError, match="loopback"):
        capture.start()


def test_pyaudiowpatch_backend_lists_opens_captures_and_detects_disconnect() -> None:
    fake_pa = _FakePyAudioModule()
    devices = list_loopback_devices(pa_module=fake_pa)  # type: ignore[call-arg]
    assert [d.index for d in devices] == [10, 11]
    assert [d.is_default for d in devices] == [False, True]
    assert fake_pa.instances[-1].terminated is True

    received: list[bytes] = []
    disconnects: list[str] = []
    capture = AudioCapture(
        config=PublisherCaptureConfig(device="Headphones", silence_pause_threshold_ms=500.0),
        pa_module=fake_pa,  # type: ignore[call-arg]
        on_frame=received.append,
        on_device_disconnected=disconnects.append,
    )
    capture.start()
    try:
        pa_inst = fake_pa.instances[-1]
        assert len(pa_inst.opened_streams) == 1
        stream = pa_inst.opened_streams[0]
        assert stream.started is True
        assert stream.kwargs["input"] is True
        assert stream.kwargs["input_device_index"] == 11
        assert stream.kwargs["format"] == fake_pa.paInt16
        assert stream.kwargs["channels"] == 2
        assert stream.kwargs["rate"] == 44100

        pcm_44k = _generate_sine_pcm16(44_100, 2, 441, freq_hz=440.0, amplitude=10000)
        cb_result = stream.callback(pcm_44k, 441, {}, 0)
        assert cb_result == (None, fake_pa.paContinue)

        deadline = time.monotonic() + 0.5
        while len(received) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(received) >= 1
        assert all(len(frame) == PAYLOAD_BYTES for frame in received)

        # Simulate endpoint unplugged (stream becomes inactive)
        stream.active = False
        deadline = time.monotonic() + 0.5
        while not disconnects and time.monotonic() < deadline:
            time.sleep(0.01)
        assert disconnects == ["Audio capture device disconnected"]
        assert capture.disconnected is True
    finally:
        capture.stop()

    assert fake_pa.instances[-1].terminated is True
    assert fake_pa.instances[-1].opened_streams[0].stopped is True
    assert fake_pa.instances[-1].opened_streams[0].closed is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows WASAPI loopback hardware check")
def test_real_windows_wasapi_loopback_opens_and_emits_5ms_frames() -> None:
    devices = list_loopback_devices()
    if not devices:
        pytest.skip("No Windows WASAPI loopback devices present on host")

    received: list[bytes] = []
    capture = AudioCapture(
        config=PublisherCaptureConfig(silence_pause_threshold_ms=15.0),
        on_frame=received.append,
    )
    capture.start()
    try:
        deadline = time.monotonic() + 0.5
        while len(received) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert capture.is_running is True
        assert len(received) >= 2
        assert all(len(frame) == PAYLOAD_BYTES for frame in received)
    finally:
        capture.stop()