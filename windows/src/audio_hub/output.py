"""PortAudio output device enumeration and low-latency PCM playback for Windows."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import sounddevice as sd

from audio_hub.audio import BufferProfile, JitterBuffer, apply_volume_pcm16
from audio_hub.config import MAX_VOLUME, MIN_VOLUME, ListenerAudioConfig
from audio_hub.protocol import BYTES_PER_SAMPLE, CHANNELS
from audio_hub.audio import BufferProfile, JitterBuffer, apply_volume_pcm16


class AudioOutputError(RuntimeError):
    """Raised when PortAudio output devices or streams fail."""


@dataclass(frozen=True, slots=True)
class OutputDeviceInfo:
    """Metadata describing an available playback audio device."""

    index: int
    name: str
    hostapi: int
    hostapi_name: str
    max_output_channels: int
    default_samplerate: float
    is_default: bool = False


@dataclass(frozen=True, slots=True)
class AudioOutputStats:
    """Point-in-time playback diagnostics for the PortAudio output stream."""

    running: bool
    disconnected: bool
    device: int | str | None
    volume: float
    callbacks_total: int
    silence_callbacks: int
    portaudio_underflows: int
    device_disconnects: int
    last_status: str


def _resolve_sd_module(sd_module: Any | None) -> Any:
    return sd if sd_module is None else sd_module


def _portaudio_error_types(sd_module: Any) -> tuple[type[BaseException], ...]:
    pa_err = getattr(sd_module, "PortAudioError", None)
    if isinstance(pa_err, type) and issubclass(pa_err, BaseException):
        return (pa_err, OSError, RuntimeError)
    return (OSError, RuntimeError)


def _get_default_output_index(sd_module: Any) -> int | None:
    default_obj = getattr(sd_module, "default", None)
    default_dev = getattr(default_obj, "device", None)
    if isinstance(default_dev, int) and not isinstance(default_dev, bool):
        return default_dev if default_dev >= 0 else None
    if isinstance(default_dev, (tuple, list)) and len(default_dev) >= 2:
        out_idx = default_dev[1]
        if isinstance(out_idx, int) and not isinstance(out_idx, bool) and out_idx >= 0:
            return out_idx
    return None


def list_output_devices(
    *,
    min_channels: int = CHANNELS,
    sd_module: Any | None = None,
) -> list[OutputDeviceInfo]:
    """Query active audio output devices supporting at least `min_channels` channels."""
    module = _resolve_sd_module(sd_module)
    err_types = _portaudio_error_types(module)
    try:
        raw_devices = module.query_devices()
    except err_types as exc:
        raise AudioOutputError(f"Failed to query audio output devices: {exc}") from exc

    hostapi_names: dict[int, str] = {}
    try:
        raw_hostapis = module.query_hostapis()
        for idx, api in enumerate(raw_hostapis):
            if isinstance(api, dict) and isinstance(api.get("name"), str):
                hostapi_names[idx] = api["name"]
    except err_types:
        hostapi_names = {}

    default_out = _get_default_output_index(module)
    devices: list[OutputDeviceInfo] = []

    for idx, dev in enumerate(raw_devices):
        if not isinstance(dev, dict):
            continue
        max_out = int(dev.get("max_output_channels", 0))
        if max_out < min_channels:
            continue
        hostapi_idx = int(dev.get("hostapi", -1))
        name = str(dev.get("name", f"Output Device {idx}"))
        default_sr = float(dev.get("default_samplerate", 48000.0))
        devices.append(
            OutputDeviceInfo(
                index=idx,
                name=name,
                hostapi=hostapi_idx,
                hostapi_name=hostapi_names.get(hostapi_idx, f"HostAPI {hostapi_idx}"),
                max_output_channels=max_out,
                default_samplerate=default_sr,
                is_default=(default_out == idx),
            )
        )

    return devices


def resolve_output_device(
    device: int | str | None,
    *,
    sd_module: Any | None = None,
) -> OutputDeviceInfo | None:
    """Resolve an optional device index or substring name into an OutputDeviceInfo."""
    devices = list_output_devices(sd_module=sd_module)
    if device is None:
        for item in devices:
            if item.is_default:
                return item
        return devices[0] if devices else None

    if isinstance(device, int) and not isinstance(device, bool):
        for item in devices:
            if item.index == device:
                return item
        raise AudioOutputError(f"Output device index {device} is unavailable or has no output channels")

    if isinstance(device, str):
        query = device.strip()
        if not query:
            raise AudioOutputError("Output device name must not be empty")
        lowered = query.lower()
        for item in devices:
            if item.name.lower() == lowered:
                return item
        for item in devices:
            if lowered in item.name.lower():
                return item
        raise AudioOutputError(f"Output device matching {device!r} was not found")

    raise AudioOutputError("Output device must be an int index, str name, or None")


class AudioOutput:
    """Thread-safe PortAudio output engine fed by an adaptive JitterBuffer."""

    def __init__(
        self,
        jitter_buffer: JitterBuffer,
        *,
        config: ListenerAudioConfig | None = None,
        sd_module: Any | None = None,
        on_device_disconnected: Callable[[str], None] | None = None,
    ) -> None:
        self._jitter_buffer = jitter_buffer
        self._config = ListenerAudioConfig() if config is None else config
        self._sd = _resolve_sd_module(sd_module)
        self._on_device_disconnected = on_device_disconnected

        self._lock = threading.Lock()
        self._stream: Any | None = None
        self._running = False
        self._disconnected = False
        self._volume = self._config.volume
        self._pending_pcm = bytearray()

        self._callbacks_total = 0
        self._silence_callbacks = 0
        self._portaudio_underflows = 0
        self._device_disconnects = 0
        self._last_status = ""

    @property
    def config(self) -> ListenerAudioConfig:
        with self._lock:
            return self._config

    @property
    def device(self) -> int | str | None:
        with self._lock:
            return self._config.output_device

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def disconnected(self) -> bool:
        with self._lock:
            return self._disconnected

    @property
    def volume(self) -> float:
        with self._lock:
            return self._volume

    def set_volume(self, volume: float) -> None:
        """Update playback linear gain safely without restarting the audio stream."""
        if (
            isinstance(volume, bool)
            or not isinstance(volume, (int, float))
            or not math.isfinite(volume)
            or volume < MIN_VOLUME
            or volume > MAX_VOLUME
        ):
            raise ValueError(f"volume must be between {MIN_VOLUME} and {MAX_VOLUME}")
        with self._lock:
            self._volume = float(volume)
            self._config = replace(self._config, volume=float(volume))

    def set_buffer_profile(self, profile: BufferProfile) -> None:
        """Update buffer profile metadata without restarting the active PortAudio stream."""
        if not isinstance(profile, BufferProfile):
            raise ValueError("profile must be a BufferProfile instance")
        with self._lock:
            self._config = replace(self._config, buffer_profile=profile)

    def start(self) -> None:
        """Open and start the PortAudio output stream."""
        with self._lock:
            if self._running:
                return
            self._open_and_start_locked(self._config.output_device)

    def stop(self) -> None:
        """Stop and close the PortAudio output stream cleanly."""
        with self._lock:
            self._running = False
            self._disconnected = False
            self._pending_pcm.clear()
            stream = self._stream
            self._stream = None
        self._close_stream_quietly(stream)

    def set_device(self, device: int | str | None) -> None:
        """Select a new playback device, seamlessly restarting if currently active."""
        with self._lock:
            was_running = self._running
            old_stream = self._stream
            self._stream = None
            self._running = False
            self._disconnected = False
            self._pending_pcm.clear()
            self._config = replace(self._config, output_device=device)

        self._close_stream_quietly(old_stream)

        if was_running:
            with self._lock:
                self._open_and_start_locked(device)

    def recover_default_device(self) -> bool:
        """Attempt to recover playback onto the system default output device after disconnect."""
        with self._lock:
            old_stream = self._stream
            self._stream = None
            self._running = False
            self._pending_pcm.clear()
            self._config = replace(self._config, output_device=None)

        self._close_stream_quietly(old_stream)

        try:
            with self._lock:
                self._open_and_start_locked(None)
            return True
        except AudioOutputError:
            return False

    def stats(self) -> AudioOutputStats:
        """Return a thread-safe snapshot of output stream metrics."""
        with self._lock:
            return AudioOutputStats(
                running=self._running,
                disconnected=self._disconnected,
                device=self._config.output_device,
                volume=self._volume,
                callbacks_total=self._callbacks_total,
                silence_callbacks=self._silence_callbacks,
                portaudio_underflows=self._portaudio_underflows,
                device_disconnects=self._device_disconnects,
                last_status=self._last_status,
            )

    def _open_and_start_locked(self, device: int | str | None) -> None:
        err_types = _portaudio_error_types(self._sd)
        stream: Any | None = None
        try:
            stream = self._sd.RawOutputStream(
                samplerate=self._config.sample_rate,
                blocksize=self._config.blocksize,
                device=device,
                channels=self._config.channels,
                dtype="int16",
                latency=self._config.latency,
                callback=self._audio_callback,
                finished_callback=self._handle_stream_finished,
            )
            stream.start()
        except err_types as exc:
            self._close_stream_quietly(stream)
            self._stream = None
            self._running = False
            raise AudioOutputError(f"Unable to start audio output stream: {exc}") from exc

        self._stream = stream
        self._running = True
        self._disconnected = False
        self._pending_pcm.clear()

    def _close_stream_quietly(self, stream: Any | None) -> None:
        if stream is None:
            return
        err_types = _portaudio_error_types(self._sd)
        try:
            stream.stop()
        except err_types:
            pass
        try:
            stream.close()
        except err_types:
            pass

    def _audio_callback(
        self,
        outdata: Any,
        frames: int,
        _time_info: Any,
        status: Any,
    ) -> None:
        """PortAudio real-time callback: non-blocking PCM pull with silence fallback."""
        needed_bytes = frames * BYTES_PER_SAMPLE
        if needed_bytes <= 0:
            return

        with self._lock:
            self._callbacks_total += 1
            if status:
                self._last_status = str(status)
                if getattr(status, "output_underflow", False):
                    self._portaudio_underflows += 1

            gain = self._volume
            had_underrun = False

            while len(self._pending_pcm) < needed_bytes:
                chunk = self._jitter_buffer.pop_frame()
                if chunk is None:
                    had_underrun = True
                    break
                if gain != 1.0:
                    chunk = apply_volume_pcm16(chunk, gain)
                self._pending_pcm.extend(chunk)

            if len(self._pending_pcm) < needed_bytes:
                missing = needed_bytes - len(self._pending_pcm)
                self._pending_pcm.extend(b"\x00" * missing)
                if had_underrun:
                    self._silence_callbacks += 1

            outdata[:needed_bytes] = self._pending_pcm[:needed_bytes]
            del self._pending_pcm[:needed_bytes]

    def _handle_stream_finished(self) -> None:
        """Handle unexpected PortAudio stream termination (e.g., device unplugged)."""
        notify_cb: Callable[[str], None] | None = None
        reason = "Audio output device disconnected"
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._disconnected = True
            self._device_disconnects += 1
            self._last_status = reason
            self._pending_pcm.clear()
            notify_cb = self._on_device_disconnected

        if notify_cb is not None:
            notify_cb(reason)