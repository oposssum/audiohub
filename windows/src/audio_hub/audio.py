"""Adaptive JitterBuffer, zero-crossing clock-drift compensation, and PCM utilities."""

from __future__ import annotations

import math
import threading
from array import array
from collections import deque
from dataclasses import dataclass
from enum import Enum

from audio_hub.protocol import BYTES_PER_SAMPLE, MAX_UINT32, PAYLOAD_BYTES


class BufferProfile(str, Enum):
    """Preconfigured listener jitter-buffer latency profiles."""

    LOW_LATENCY = "low_latency"
    STABLE_WIFI = "stable_wifi"

    @property
    def target_frames(self) -> int:
        """Target pre-buffer depth in 5 ms frames."""
        return 9 if self is BufferProfile.LOW_LATENCY else 20

    @property
    def max_frames(self) -> int:
        """Maximum queue depth in 5 ms frames before dropping oldest audio."""
        return 27 if self is BufferProfile.LOW_LATENCY else 60

    @property
    def display_name(self) -> str:
        """Human-readable label for UI selection."""
        if self is BufferProfile.LOW_LATENCY:
            return "Low Latency (~45 ms)"
        return "Stable Wi-Fi (~100 ms)"


@dataclass(frozen=True, slots=True)
class JitterBufferStats:
    """Point-in-time diagnostic counters for the listener jitter buffer."""

    buffered_frames: int
    target_frames: int
    max_frames: int
    ready: bool
    lost_packets: int
    late_or_duplicate_packets: int
    overflow_drops: int
    underruns: int
    drift_samples_inserted: int
    drift_samples_dropped: int


def _find_zero_crossing_stereo_index(samples: array) -> int:
    """Locate the stereo sample index closest to a zero-crossing with minimum energy."""
    num_stereo = len(samples) // 2
    if num_stereo <= 2:
        return 0

    margin = min(16, num_stereo // 4)
    search_ranges = (
        range(margin, max(margin + 1, num_stereo - margin - 1)),
        range(0, num_stereo - 1),
    )

    for idx_range in search_ranges:
        best_idx = -1
        best_energy = 1_000_000_000
        for idx in idx_range:
            base = idx * 2
            l0 = samples[base]
            r0 = samples[base + 1]
            l1 = samples[base + 2]
            r1 = samples[base + 3]
            left_cross = (l0 <= 0 <= l1) or (l0 >= 0 >= l1)
            right_cross = (r0 <= 0 <= r1) or (r0 >= 0 >= r1)
            if left_cross or right_cross:
                energy = abs(l0) + abs(r0)
                if energy < best_energy:
                    best_energy = energy
                    best_idx = idx
        if best_idx >= 0:
            return best_idx

    best_idx = 0
    best_energy = 1_000_000_000
    for idx in range(num_stereo):
        base = idx * 2
        energy = abs(samples[base]) + abs(samples[base + 1])
        if energy < best_energy:
            best_energy = energy
            best_idx = idx
    return best_idx


def drop_one_stereo_sample_zero_crossing(pcm_bytes: bytes) -> bytes:
    """Remove a single 4-byte stereo sample at a zero-crossing to relieve buffer buildup."""
    if len(pcm_bytes) < 2 * BYTES_PER_SAMPLE or len(pcm_bytes) % BYTES_PER_SAMPLE != 0:
        return pcm_bytes
    samples = array("h")
    samples.frombytes(pcm_bytes)
    idx = _find_zero_crossing_stereo_index(samples)
    byte_offset = idx * BYTES_PER_SAMPLE
    return pcm_bytes[:byte_offset] + pcm_bytes[byte_offset + BYTES_PER_SAMPLE :]


def insert_one_stereo_sample_zero_crossing(pcm_bytes: bytes) -> bytes:
    """Duplicate a single 4-byte stereo sample at a zero-crossing to prevent buffer drain."""
    if len(pcm_bytes) < BYTES_PER_SAMPLE or len(pcm_bytes) % BYTES_PER_SAMPLE != 0:
        return pcm_bytes
    samples = array("h")
    samples.frombytes(pcm_bytes)
    idx = _find_zero_crossing_stereo_index(samples)
    byte_offset = idx * BYTES_PER_SAMPLE
    sample_slice = pcm_bytes[byte_offset : byte_offset + BYTES_PER_SAMPLE]
    return (
        pcm_bytes[: byte_offset + BYTES_PER_SAMPLE]
        + sample_slice
        + pcm_bytes[byte_offset + BYTES_PER_SAMPLE :]
    )


def apply_volume_pcm16(pcm_bytes: bytes, gain: float) -> bytes:
    """Scale interleaved s16le PCM samples by a non-negative linear gain with int16 clamping."""
    if len(pcm_bytes) % BYTES_PER_SAMPLE != 0:
        raise ValueError(f"PCM buffer length must be divisible by {BYTES_PER_SAMPLE} bytes")
    if isinstance(gain, bool) or not math.isfinite(gain) or gain < 0.0:
        raise ValueError("Volume gain must be a finite non-negative number")
    if gain == 0.0:
        return b"\x00" * len(pcm_bytes)
    if gain == 1.0:
        return bytes(pcm_bytes)

    samples = array("h")
    samples.frombytes(pcm_bytes)
    for i, sample in enumerate(samples):
        scaled = int(round(sample * gain))
        if scaled > 32767:
            scaled = 32767
        elif scaled < -32768:
            scaled = -32768
        samples[i] = scaled
    return samples.tobytes()


class JitterBuffer:
    """Thread-safe bounded jitter buffer with pre-buffer gating and clock-drift compensation."""

    def __init__(
        self,
        profile: BufferProfile = BufferProfile.STABLE_WIFI,
        *,
        target_frames: int | None = None,
        max_frames: int | None = None,
        max_loss_concealment_frames: int = 4,
        drift_threshold_frames: float = 2.0,
        drift_cooldown_frames: int = 25,
    ) -> None:
        resolved_target = profile.target_frames if target_frames is None else target_frames
        resolved_max = profile.max_frames if max_frames is None else max_frames
        if resolved_target < 1 or resolved_max < resolved_target:
            raise ValueError("Require 1 <= target_frames <= max_frames")
        if max_loss_concealment_frames < 0:
            raise ValueError("max_loss_concealment_frames must be non-negative")
        if drift_threshold_frames <= 0.0 or drift_cooldown_frames < 1:
            raise ValueError("Invalid drift compensation thresholds")

        self._profile = profile
        self._target_frames = resolved_target
        self._max_frames = resolved_max
        self._max_loss_concealment_frames = max_loss_concealment_frames
        self._drift_threshold_frames = drift_threshold_frames
        self._drift_cooldown_frames = drift_cooldown_frames

        self._lock = threading.Lock()
        self._queue: deque[bytes] = deque()
        self._ready = False
        self._last_sequence: int | None = None
        self._ema_depth = float(resolved_target)
        self._frames_since_drift_adjust = 0

        self._lost_packets = 0
        self._late_or_duplicate = 0
        self._overflow_drops = 0
        self._underruns = 0
        self._drift_samples_inserted = 0
        self._drift_samples_dropped = 0

    @property
    def profile(self) -> BufferProfile:
        with self._lock:
            return self._profile

    @property
    def target_frames(self) -> int:
        with self._lock:
            return self._target_frames

    @property
    def max_frames(self) -> int:
        with self._lock:
            return self._max_frames

    def set_profile(self, profile: BufferProfile) -> None:
        """Switch latency profile on the fly, trimming excess frames when latency is lowered."""
        if not isinstance(profile, BufferProfile):
            raise ValueError("profile must be a BufferProfile instance")
        with self._lock:
            previous_target = self._target_frames
            self._profile = profile
            self._target_frames = profile.target_frames
            self._max_frames = profile.max_frames
            # Lowering latency drains oldest frames down to the new target so delay drops immediately.
            trim_limit = (
                self._target_frames
                if self._target_frames < previous_target
                else self._max_frames
            )
            while len(self._queue) > trim_limit:
                self._queue.popleft()
                self._overflow_drops += 1
            depth_cap = float(max(len(self._queue), self._target_frames))
            if self._ema_depth > depth_cap:
                self._ema_depth = depth_cap
            if not self._ready and len(self._queue) >= self._target_frames:
                self._ready = True
                self._ema_depth = float(len(self._queue))

    @property
    def ready(self) -> bool:
        with self._lock:
            return self._ready

    @property
    def buffered_frames(self) -> int:
        with self._lock:
            return len(self._queue)

    def reset(self) -> None:
        """Clear queued audio and reset sequence tracking and statistics."""
        with self._lock:
            self._queue.clear()
            self._ready = False
            self._last_sequence = None
            self._ema_depth = float(self._target_frames)
            self._frames_since_drift_adjust = 0
            self._lost_packets = 0
            self._late_or_duplicate = 0
            self._overflow_drops = 0
            self._underruns = 0
            self._drift_samples_inserted = 0
            self._drift_samples_dropped = 0

    def push_packet(self, sequence: int, payload: bytes) -> bool:
        """Insert an incoming PCM frame, concealing bounded sequence gaps with silence."""
        if isinstance(sequence, bool) or not isinstance(sequence, int):
            raise ValueError("Sequence number must be an integer")
        if sequence < 0 or sequence > MAX_UINT32:
            raise ValueError(f"Sequence number out of uint32 range: {sequence}")
        if (
            not isinstance(payload, (bytes, bytearray, memoryview))
            or len(payload) < 1
            or len(payload) > PAYLOAD_BYTES
            or len(payload) % BYTES_PER_SAMPLE != 0
        ):
            raise ValueError(
                f"Payload must be 1..{PAYLOAD_BYTES} bytes and aligned to {BYTES_PER_SAMPLE}-byte stereo samples"
            )

        frame = bytes(payload)
        with self._lock:
            if self._last_sequence is None:
                self._last_sequence = sequence
                self._append_bounded_locked(frame)
            else:
                delta = ((sequence - self._last_sequence + 0x80000000) & 0xFFFFFFFF) - 0x80000000
                if delta <= 0:
                    self._late_or_duplicate += 1
                    return False

                if delta > 1:
                    missing = delta - 1
                    self._lost_packets += missing
                    conceal_count = min(missing, self._max_loss_concealment_frames)
                    silence = b"\x00" * len(frame)
                    for _ in range(conceal_count):
                        self._append_bounded_locked(silence)

                self._last_sequence = sequence
                self._append_bounded_locked(frame)

            if not self._ready and len(self._queue) >= self._target_frames:
                self._ready = True
                self._ema_depth = float(len(self._queue))

            return True

    def pop_frame(self) -> bytes | None:
        """Pop the next PCM frame if pre-buffer threshold is met, applying drift compensation."""
        with self._lock:
            if not self._ready:
                return None

            if not self._queue:
                self._ready = False
                self._underruns += 1
                return None

            depth_before_pop = len(self._queue)
            frame = self._queue.popleft()

            self._ema_depth = 0.9 * self._ema_depth + 0.1 * depth_before_pop
            self._frames_since_drift_adjust += 1

            if (
                self._frames_since_drift_adjust >= self._drift_cooldown_frames
                and len(frame) >= 2 * BYTES_PER_SAMPLE
            ):
                if self._ema_depth >= self._target_frames + self._drift_threshold_frames:
                    frame = drop_one_stereo_sample_zero_crossing(frame)
                    self._drift_samples_dropped += 1
                    self._frames_since_drift_adjust = 0
                elif (
                    self._ema_depth <= self._target_frames - self._drift_threshold_frames
                    and len(self._queue) >= 1
                ):
                    frame = insert_one_stereo_sample_zero_crossing(frame)
                    self._drift_samples_inserted += 1
                    self._frames_since_drift_adjust = 0

            return frame

    def stats(self) -> JitterBufferStats:
        """Return a thread-safe snapshot of jitter-buffer metrics."""
        with self._lock:
            return JitterBufferStats(
                buffered_frames=len(self._queue),
                target_frames=self._target_frames,
                max_frames=self._max_frames,
                ready=self._ready,
                lost_packets=self._lost_packets,
                late_or_duplicate_packets=self._late_or_duplicate,
                overflow_drops=self._overflow_drops,
                underruns=self._underruns,
                drift_samples_inserted=self._drift_samples_inserted,
                drift_samples_dropped=self._drift_samples_dropped,
            )

    def _append_bounded_locked(self, frame: bytes) -> None:
        while len(self._queue) >= self._max_frames:
            self._queue.popleft()
            self._overflow_drops += 1
        self._queue.append(frame)