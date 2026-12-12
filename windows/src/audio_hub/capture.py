"""Windows WASAPI Loopback audio capture, 48 kHz stereo PCM normalization, and silence pacing."""

from __future__ import annotations

import math
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import sounddevice as sd

from audio_hub.protocol import (
    BYTES_PER_SAMPLE,
    CHANNELS,
    FRAME_MS,
    PAYLOAD_BYTES,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
)

import inspect

SILENCE_FRAME = b"\x00" * PAYLOAD_BYTES
_INV_SQRT2 = 0.7071067811865475


class AudioCaptureError(RuntimeError):
    """Raised when Windows WASAPI Loopback devices or capture streams fail."""


@dataclass(frozen=True, slots=True)
class LoopbackDeviceInfo:
    """Metadata describing a Windows WASAPI playback device eligible for loopback capture."""

    index: int
    name: str
    hostapi: int
    hostapi_name: str
    max_output_channels: int
    default_samplerate: float
    is_default: bool = False


@dataclass(frozen=True, slots=True)
class PublisherCaptureConfig:
    """Validated WASAPI Loopback capture settings for the Windows Publisher."""

    device: int | str | None = None
    blocksize: int = 0
    latency: str | float = "low"
    max_queue_frames: int = 200
    silence_pause_threshold_ms: float = 15.0

    def __post_init__(self) -> None:
        if (
            isinstance(self.blocksize, bool)
            or not isinstance(self.blocksize, int)
            or self.blocksize < 0
        ):
            raise ValueError("blocksize must be a non-negative integer (0 for host default)")
        if (
            isinstance(self.max_queue_frames, bool)
            or not isinstance(self.max_queue_frames, int)
            or self.max_queue_frames < 1
        ):
            raise ValueError("max_queue_frames must be a positive integer")
        if (
            isinstance(self.silence_pause_threshold_ms, bool)
            or not isinstance(self.silence_pause_threshold_ms, (int, float))
            or not math.isfinite(self.silence_pause_threshold_ms)
            or self.silence_pause_threshold_ms < FRAME_MS
        ):
            raise ValueError(f"silence_pause_threshold_ms must be >= {FRAME_MS} ms")


@dataclass(frozen=True, slots=True)
class AudioCaptureStats:
    """Point-in-time diagnostics for the WASAPI Loopback capture engine."""

    running: bool
    disconnected: bool
    device: int | str | None
    device_name: str
    device_sample_rate: int
    device_channels: int
    callbacks_total: int
    frames_emitted: int
    audio_frames_captured: int
    silence_frames_generated: int
    queue_overflow_drops: int
    portaudio_overflows: int
    device_disconnects: int
    last_status: str


def _resolve_sd_module(sd_module: Any | None) -> Any:
    return sd if sd_module is None else sd_module


def _portaudio_error_types(sd_module: Any) -> tuple[type[BaseException], ...]:
    pa_err = getattr(sd_module, "PortAudioError", None)
    if isinstance(pa_err, type) and issubclass(pa_err, BaseException):
        return (pa_err, OSError, RuntimeError)
    return (OSError, RuntimeError)


def _get_global_default_output_index(sd_module: Any) -> int | None:
    default_obj = getattr(sd_module, "default", None)
    default_dev = getattr(default_obj, "device", None)
    if isinstance(default_dev, int) and not isinstance(default_dev, bool):
        return default_dev if default_dev >= 0 else None
    if isinstance(default_dev, (tuple, list)) and len(default_dev) >= 2:
        out_idx = default_dev[1]
        if isinstance(out_idx, int) and not isinstance(out_idx, bool) and out_idx >= 0:
            return out_idx
    return None


def _build_wasapi_loopback_settings(sd_module: Any) -> Any:
    wasapi_cls = getattr(sd_module, "WasapiSettings", None)
    if wasapi_cls is None:
        raise AudioCaptureError(
            "sounddevice build does not expose WasapiSettings for Windows WASAPI loopback"
        )
    accepts_auto_convert = False
    try:
        params = inspect.signature(wasapi_cls).parameters
        accepts_auto_convert = "auto_convert" in params
    except (TypeError, ValueError):
        accepts_auto_convert = False

    kwargs: dict[str, Any] = {"loopback": True}
    if accepts_auto_convert:
        kwargs["auto_convert"] = True
    try:
        return wasapi_cls(**kwargs)
    except TypeError:
        fallback_kwargs: dict[str, Any] = {}
        if accepts_auto_convert:
            fallback_kwargs["auto_convert"] = True
        settings = wasapi_cls(**fallback_kwargs)
        settings.loopback = True
        return settings


def list_loopback_devices(*, sd_module: Any | None = None) -> list[LoopbackDeviceInfo]:
    """Query active Windows WASAPI playback devices eligible for non-destructive loopback."""
    module = _resolve_sd_module(sd_module)
    err_types = _portaudio_error_types(module)
    try:
        raw_devices = module.query_devices()
    except err_types as exc:
        raise AudioCaptureError(f"Failed to query audio devices: {exc}") from exc

    hostapi_names: dict[int, str] = {}
    wasapi_hostapi_indices: set[int] = set()
    wasapi_default_out: int | None = None

    try:
        raw_hostapis = module.query_hostapis()
        for idx, api in enumerate(raw_hostapis):
            if not isinstance(api, dict):
                continue
            api_name = api.get("name")
            if isinstance(api_name, str):
                hostapi_names[idx] = api_name
                if "wasapi" in api_name.lower():
                    wasapi_hostapi_indices.add(idx)
                    candidate_out = api.get("default_output_device")
                    if (
                        wasapi_default_out is None
                        and isinstance(candidate_out, int)
                        and not isinstance(candidate_out, bool)
                        and candidate_out >= 0
                    ):
                        wasapi_default_out = candidate_out
    except err_types:
        hostapi_names = {}

    if not wasapi_hostapi_indices:
        return []

    global_default_out = _get_global_default_output_index(module)
    candidates: list[tuple[int, str, int, str, int, float]] = []

    for idx, dev in enumerate(raw_devices):
        if not isinstance(dev, dict):
            continue
        hostapi_idx = int(dev.get("hostapi", -1))
        if hostapi_idx not in wasapi_hostapi_indices:
            continue
        max_out = int(dev.get("max_output_channels", 0))
        if max_out < 1:
            continue
        name = str(dev.get("name", f"WASAPI Output {idx}"))
        default_sr = float(dev.get("default_samplerate", float(SAMPLE_RATE)))
        candidates.append(
            (
                idx,
                name,
                hostapi_idx,
                hostapi_names.get(hostapi_idx, "Windows WASAPI"),
                max_out,
                default_sr,
            )
        )

    if not candidates:
        return []

    candidate_indices = {item[0] for item in candidates}
    if wasapi_default_out in candidate_indices:
        default_index = wasapi_default_out
    elif global_default_out in candidate_indices:
        default_index = global_default_out
    else:
        default_index = candidates[0][0]

    return [
        LoopbackDeviceInfo(
            index=idx,
            name=name,
            hostapi=hostapi_idx,
            hostapi_name=hostapi_name,
            max_output_channels=max_out,
            default_samplerate=default_sr,
            is_default=(idx == default_index),
        )
        for idx, name, hostapi_idx, hostapi_name, max_out, default_sr in candidates
    ]


def resolve_loopback_device(
    device: int | str | None,
    *,
    sd_module: Any | None = None,
) -> LoopbackDeviceInfo:
    """Resolve an optional device index or substring name into a WASAPI LoopbackDeviceInfo."""
    devices = list_loopback_devices(sd_module=sd_module)
    if not devices:
        raise AudioCaptureError("No Windows WASAPI output devices are available for loopback capture")

    if device is None:
        for item in devices:
            if item.is_default:
                return item
        return devices[0]

    if isinstance(device, int) and not isinstance(device, bool):
        for item in devices:
            if item.index == device:
                return item
        raise AudioCaptureError(
            f"Device index {device} is not an available Windows WASAPI playback device"
        )

    if isinstance(device, str):
        query = device.strip()
        if not query:
            raise AudioCaptureError("Loopback device name must not be empty")
        lowered = query.lower()
        for item in devices:
            if item.name.lower() == lowered:
                return item
        for item in devices:
            if lowered in item.name.lower():
                return item
        raise AudioCaptureError(f"WASAPI loopback device matching {device!r} was not found")

    raise AudioCaptureError("Loopback device must be an int index, str name, or None")


def _clamp_int16(value: int) -> int:
    if value > 32767:
        return 32767
    if value < -32768:
        return -32768
    return value


def _downmix_to_stereo_s16le(raw_pcm: bytes | bytearray | memoryview, channels: int) -> array:
    """Convert interleaved s16le PCM of any channel count into interleaved 2-channel stereo."""
    in_samples = array("h")
    in_samples.frombytes(raw_pcm)

    if channels == CHANNELS:
        return in_samples

    out = array("h")
    if channels == 1:
        for sample in in_samples:
            out.append(sample)
            out.append(sample)
        return out

    total_samples = len(in_samples)
    if channels >= 6:
        # Standard 5.1 / 7.1 layout: FL=0, FR=1, FC=2, LFE=3, BL=4, BR=5, [SL=6, SR=7]
        has_side = channels >= 8
        for base in range(0, total_samples, channels):
            fl = in_samples[base]
            fr = in_samples[base + 1]
            fc = in_samples[base + 2]
            bl = in_samples[base + 4]
            br = in_samples[base + 5]
            left = fl + _INV_SQRT2 * fc + 0.5 * bl
            right = fr + _INV_SQRT2 * fc + 0.5 * br
            if has_side:
                left += 0.5 * in_samples[base + 6]
                right += 0.5 * in_samples[base + 7]
            out.append(_clamp_int16(int(round(left))))
            out.append(_clamp_int16(int(round(right))))
        return out

    # General N-channel (3..5) downmix: preserve FL/FR and distribute extra channels evenly
    for base in range(0, total_samples, channels):
        extra_sum = 0
        for ch in range(2, channels):
            extra_sum += in_samples[base + ch]
        extra_contrib = 0.5 * extra_sum
        left = int(round(in_samples[base] + extra_contrib))
        right = int(round(in_samples[base + 1] + extra_contrib))
        out.append(_clamp_int16(left))
        out.append(_clamp_int16(right))
    return out


class Stereo48kConverter:
    """Stateful pure-stdlib PCM converter normalizing arbitrary rate/channels to 48 kHz stereo."""

    def __init__(self, input_sample_rate: int, input_channels: int) -> None:
        if isinstance(input_sample_rate, bool) or input_sample_rate <= 0:
            raise ValueError("input_sample_rate must be a positive integer")
        if isinstance(input_channels, bool) or input_channels < 1:
            raise ValueError("input_channels must be a positive integer")

        self._input_sample_rate = int(input_sample_rate)
        self._input_channels = int(input_channels)
        self._input_frame_bytes = self._input_channels * SAMPLE_WIDTH

        self._pending_pcm = bytearray()
        self._has_prev = False
        self._prev_left = 0
        self._prev_right = 0
        self._phase = 0.0

    @property
    def input_sample_rate(self) -> int:
        return self._input_sample_rate

    @property
    def input_channels(self) -> int:
        return self._input_channels

    def reset(self) -> None:
        """Clear buffered partial frame bytes and resampler phase state."""
        self._pending_pcm.clear()
        self._has_prev = False
        self._prev_left = 0
        self._prev_right = 0
        self._phase = 0.0

    def process(self, pcm_bytes: bytes | bytearray | memoryview) -> list[bytes]:
        """Convert an incoming device PCM buffer into zero or more 960-byte 5 ms protocol frames."""
        view = memoryview(pcm_bytes)
        if len(view) == 0:
            return []
        if len(view) % self._input_frame_bytes != 0:
            raise ValueError(
                f"PCM byte length {len(view)} is not aligned to {self._input_frame_bytes}-byte frames"
            )

        if self._input_sample_rate == SAMPLE_RATE and self._input_channels == CHANNELS:
            self._pending_pcm.extend(view)
        else:
            stereo = _downmix_to_stereo_s16le(view, self._input_channels)
            resampled = self._resample_stereo(stereo)
            self._pending_pcm.extend(resampled.tobytes())

        frames: list[bytes] = []
        offset = 0
        total = len(self._pending_pcm)
        while offset + PAYLOAD_BYTES <= total:
            frames.append(bytes(self._pending_pcm[offset : offset + PAYLOAD_BYTES]))
            offset += PAYLOAD_BYTES

        if offset > 0:
            del self._pending_pcm[:offset]

        return frames

    def _resample_stereo(self, stereo: array) -> array:
        if self._input_sample_rate == SAMPLE_RATE:
            return stereo

        in_frames = len(stereo) // CHANNELS
        if in_frames == 0:
            return array("h")

        if self._has_prev:
            ext = array("h", [self._prev_left, self._prev_right])
            ext.extend(stereo)
            total_frames = in_frames + 1
            pos = self._phase
        else:
            ext = stereo
            total_frames = in_frames
            pos = 0.0

        step = self._input_sample_rate / SAMPLE_RATE
        limit = total_frames - 1
        out = array("h")

        while pos < limit:
            idx = int(pos)
            frac = pos - idx
            base0 = idx * 2
            base1 = base0 + 2
            l0 = ext[base0]
            r0 = ext[base0 + 1]
            l1 = ext[base1]
            r1 = ext[base1 + 1]
            out.append(_clamp_int16(int(round(l0 + (l1 - l0) * frac))))
            out.append(_clamp_int16(int(round(r0 + (r1 - r0) * frac))))
            pos += step

        last_base = limit * 2
        self._prev_left = ext[last_base]
        self._prev_right = ext[last_base + 1]
        self._has_prev = True
        self._phase = pos - limit
        return out


class AudioCapture:
    """Thread-safe Windows WASAPI Loopback capture engine emitting 5 ms 48 kHz stereo PCM frames."""

    def __init__(
        self,
        *,
        config: PublisherCaptureConfig | None = None,
        sd_module: Any | None = None,
        on_frame: Callable[[bytes], None] | None = None,
        on_device_disconnected: Callable[[str], None] | None = None,
    ) -> None:
        self._config = PublisherCaptureConfig() if config is None else config
        self._sd = _resolve_sd_module(sd_module)
        self._on_frame = on_frame
        self._on_device_disconnected = on_device_disconnected

        self._lock = threading.Lock()
        self._stream: Any | None = None
        self._converter: Stereo48kConverter | None = None
        self._raw_queue: deque[bytes] = deque()
        self._ready_queue: deque[bytes] = deque()

        self._running = False
        self._disconnected = False
        self._active_device_name = ""
        self._active_sample_rate = SAMPLE_RATE
        self._active_channels = CHANNELS
        self._last_audio_monotonic = 0.0

        self._callbacks_total = 0
        self._frames_emitted = 0
        self._audio_frames_captured = 0
        self._silence_frames_generated = 0
        self._queue_overflow_drops = 0
        self._portaudio_overflows = 0
        self._device_disconnects = 0
        self._last_status = ""

        self._stop_event = threading.Event()
        self._wakeup_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

    @property
    def config(self) -> PublisherCaptureConfig:
        with self._lock:
            return self._config

    @property
    def device(self) -> int | str | None:
        with self._lock:
            return self._config.device

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def disconnected(self) -> bool:
        with self._lock:
            return self._disconnected

    def start(self) -> None:
        """Open and start the WASAPI Loopback capture stream and silence-pacing dispatcher."""
        with self._lock:
            if self._running:
                return
            device_spec = self._config.device

        dev_info = resolve_loopback_device(device_spec, sd_module=self._sd)
        wasapi_settings = _build_wasapi_loopback_settings(self._sd)

        native_sr = int(round(dev_info.default_samplerate))
        if native_sr <= 0:
            native_sr = SAMPLE_RATE

        channel_candidates = [CHANNELS, dev_info.max_output_channels] if dev_info.max_output_channels >= 2 else [1]
        dedup_channels: list[int] = []
        for ch in channel_candidates:
            if ch >= 1 and ch not in dedup_channels:
                dedup_channels.append(ch)

        sr_candidates: list[int] = [native_sr]
        if SAMPLE_RATE not in sr_candidates:
            sr_candidates.append(SAMPLE_RATE)

        latency_candidates: list[str | float | None] = [self._config.latency]
        if self._config.latency == "low":
            latency_candidates.extend(["high", None])
        elif None not in latency_candidates:
            latency_candidates.append(None)

        err_types = _portaudio_error_types(self._sd)
        opened_stream: Any | None = None
        opened_sr = native_sr
        opened_channels = CHANNELS
        last_exc: BaseException | None = None

        for sr in sr_candidates:
            for ch in dedup_channels:
                for lat in latency_candidates:
                    stream: Any | None = None
                    try:
                        stream_kwargs: dict[str, Any] = {
                            "samplerate": sr,
                            "blocksize": self._config.blocksize,
                            "device": dev_info.index,
                            "channels": ch,
                            "dtype": "int16",
                            "extra_settings": wasapi_settings,
                            "callback": self._audio_callback,
                            "finished_callback": self._handle_stream_finished,
                        }
                        if lat is not None:
                            stream_kwargs["latency"] = lat
                        stream = self._sd.RawInputStream(**stream_kwargs)
                        stream.start()
                        opened_stream = stream
                        opened_sr = sr
                        opened_channels = ch
                        break
                    except err_types as exc:
                        last_exc = exc
                        self._close_stream_quietly(stream)
                if opened_stream is not None:
                    break
            if opened_stream is not None:
                break

        if opened_stream is None:
            raise AudioCaptureError(f"Unable to start WASAPI loopback stream: {last_exc}") from last_exc

        with self._lock:
            self._stream = opened_stream
            self._converter = Stereo48kConverter(
                input_sample_rate=opened_sr,
                input_channels=opened_channels,
            )
            self._raw_queue.clear()
            self._ready_queue.clear()
            self._running = True
            self._disconnected = False
            self._active_device_name = dev_info.name
            self._active_sample_rate = opened_sr
            self._active_channels = opened_channels
            self._last_audio_monotonic = time.monotonic()
            self._last_status = ""

            self._stop_event.clear()
            self._wakeup_event.clear()
            worker = threading.Thread(
                target=self._dispatch_loop,
                name="audiohub-wasapi-capture",
                daemon=True,
            )
            self._worker_thread = worker

        worker.start()

    def stop(self) -> None:
        """Stop the WASAPI Loopback stream and background dispatcher cleanly."""
        self._stop_event.set()
        self._wakeup_event.set()

        with self._lock:
            self._running = False
            self._disconnected = False
            stream = self._stream
            self._stream = None
            worker = self._worker_thread
            self._worker_thread = None

        self._close_stream_quietly(stream)

        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)

        with self._lock:
            self._raw_queue.clear()
            self._ready_queue.clear()
            self._converter = None

    def set_device(self, device: int | str | None) -> None:
        """Select a new playback endpoint for loopback capture, restarting if active."""
        with self._lock:
            was_running = self._running
            self._config = replace(self._config, device=device)

        if was_running:
            self.stop()
            self.start()

    def pop_frame(self) -> bytes | None:
        """Pop the next 960-byte 5 ms PCM frame without blocking (used when on_frame is None)."""
        with self._lock:
            if not self._ready_queue:
                return None
            return self._ready_queue.popleft()

    def read_frame(self, timeout: float | None = 0.05) -> bytes | None:
        """Wait up to `timeout` seconds for the next 960-byte 5 ms PCM frame."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while not self._stop_event.is_set():
            frame = self.pop_frame()
            if frame is not None:
                return frame
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return None
                time.sleep(min(0.001, remaining))
            else:
                time.sleep(0.001)
        return None

    def stats(self) -> AudioCaptureStats:
        """Return a thread-safe snapshot of WASAPI capture metrics."""
        with self._lock:
            return AudioCaptureStats(
                running=self._running,
                disconnected=self._disconnected,
                device=self._config.device,
                device_name=self._active_device_name,
                device_sample_rate=self._active_sample_rate,
                device_channels=self._active_channels,
                callbacks_total=self._callbacks_total,
                frames_emitted=self._frames_emitted,
                audio_frames_captured=self._audio_frames_captured,
                silence_frames_generated=self._silence_frames_generated,
                queue_overflow_drops=self._queue_overflow_drops,
                portaudio_overflows=self._portaudio_overflows,
                device_disconnects=self._device_disconnects,
                last_status=self._last_status,
            )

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
        indata: Any,
        frames: int,
        _time_info: Any,
        status: Any,
    ) -> None:
        """PortAudio real-time callback: non-blocking PCM normalization and queue append only."""
        if frames <= 0:
            return

        with self._lock:
            if not self._running or self._converter is None:
                return

            self._callbacks_total += 1
            if status:
                self._last_status = str(status)
                if getattr(status, "input_overflow", False):
                    self._portaudio_overflows += 1

            expected_bytes = frames * self._active_channels * SAMPLE_WIDTH
            raw_view = memoryview(indata)[:expected_bytes]
            normalized_frames = self._converter.process(raw_view)

            self._last_audio_monotonic = time.monotonic()
            max_q = self._config.max_queue_frames

            for frame in normalized_frames:
                while len(self._raw_queue) >= max_q:
                    self._raw_queue.popleft()
                    self._queue_overflow_drops += 1
                self._raw_queue.append(frame)
                self._audio_frames_captured += 1

        if normalized_frames:
            self._wakeup_event.set()

    def _dispatch_loop(self) -> None:
        """Background worker dispatching captured frames and pacing 5 ms silence during pauses."""
        frame_interval = FRAME_MS / 1000.0
        silence_threshold_sec = self._config.silence_pause_threshold_ms / 1000.0
        next_tick = time.monotonic() + frame_interval

        while not self._stop_event.is_set():
            emitted_real = False
            while not self._stop_event.is_set():
                with self._lock:
                    if not self._raw_queue:
                        break
                    frame = self._raw_queue.popleft()
                self._emit_frame(frame, is_silence=False)
                emitted_real = True

            now = time.monotonic()
            if emitted_real:
                next_tick = now + frame_interval
            else:
                with self._lock:
                    running = self._running
                    last_audio = self._last_audio_monotonic
                    raw_empty = len(self._raw_queue) == 0

                if running and raw_empty and (now - last_audio) >= silence_threshold_sec:
                    if now - next_tick > 4.0 * frame_interval:
                        next_tick = now
                    while now >= next_tick and not self._stop_event.is_set():
                        with self._lock:
                            if self._raw_queue or not self._running:
                                break
                        self._emit_frame(SILENCE_FRAME, is_silence=True)
                        next_tick += frame_interval
                        now = time.monotonic()
                elif now >= next_tick:
                    next_tick = now + frame_interval

            wait_sec = max(0.0005, min(frame_interval, next_tick - time.monotonic()))
            self._wakeup_event.wait(timeout=wait_sec)
            self._wakeup_event.clear()

    def _emit_frame(self, frame: bytes, *, is_silence: bool) -> None:
        with self._lock:
            self._frames_emitted += 1
            if is_silence:
                self._silence_frames_generated += 1
            if self._on_frame is None:
                max_q = self._config.max_queue_frames
                while len(self._ready_queue) >= max_q:
                    self._ready_queue.popleft()
                    self._queue_overflow_drops += 1
                self._ready_queue.append(frame)

        if self._on_frame is not None:
            self._on_frame(frame)

    def _handle_stream_finished(self) -> None:
        """Handle unexpected PortAudio stream termination (e.g., playback device unplugged)."""
        notify_cb: Callable[[str], None] | None = None
        reason = "Audio capture device disconnected"
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._disconnected = True
            self._device_disconnects += 1
            self._last_status = reason
            self._raw_queue.clear()
            notify_cb = self._on_device_disconnected

        self._wakeup_event.set()
        if notify_cb is not None:
            notify_cb(reason)