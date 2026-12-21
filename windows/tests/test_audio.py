"""Unit tests for the adaptive JitterBuffer, clock-drift compensation, and PCM helpers."""

from __future__ import annotations

import math
import struct
from array import array

import pytest

from audio_hub.audio import (
    BufferProfile,
    JitterBuffer,
    JitterBufferStats,
    apply_volume_pcm16,
    drop_one_stereo_sample_zero_crossing,
    insert_one_stereo_sample_zero_crossing,
)
from audio_hub.protocol import BYTES_PER_SAMPLE, MAX_UINT32, PAYLOAD_BYTES, SAMPLES_PER_FRAME


def _make_sine_frame(phase_offset: int = 0, amplitude: int = 12000) -> bytes:
    """Generate a 5 ms (240 stereo samples) 1 kHz stereo s16le PCM test frame."""
    samples = array("h")
    for i in range(SAMPLES_PER_FRAME):
        value = int(amplitude * math.sin(2.0 * math.pi * 1000.0 * (phase_offset + i) / 48_000.0))
        samples.append(value)
        samples.append(-value)
    return samples.tobytes()


def test_buffer_profiles_match_latency_targets() -> None:
    assert BufferProfile.LOW_LATENCY.target_frames == 9
    assert BufferProfile.LOW_LATENCY.max_frames == 27
    assert BufferProfile.STABLE_WIFI.target_frames == 20
    assert BufferProfile.STABLE_WIFI.max_frames == 60


def test_prebuffer_gating_holds_playback_until_target_frames() -> None:
    jb = JitterBuffer(profile=BufferProfile.LOW_LATENCY)
    frame = _make_sine_frame()

    for seq in range(BufferProfile.LOW_LATENCY.target_frames - 1):
        assert jb.push_packet(seq, frame) is True
        assert jb.ready is False
        assert jb.pop_frame() is None

    # Pushing the 9th frame (45 ms) unlocks playback
    assert jb.push_packet(BufferProfile.LOW_LATENCY.target_frames - 1, frame) is True
    assert jb.ready is True
    assert jb.buffered_frames == 9

    popped = jb.pop_frame()
    assert popped == frame
    assert jb.buffered_frames == 8


def test_underrun_resets_ready_gate_until_rebuffered() -> None:
    jb = JitterBuffer(target_frames=3, max_frames=10)
    frame = _make_sine_frame()

    for seq in range(3):
        jb.push_packet(seq, frame)
    assert jb.ready is True

    # Drain all 3 buffered frames
    for _ in range(3):
        assert jb.pop_frame() == frame

    # Popping from an empty queue triggers underrun and re-enables pre-buffer gating
    assert jb.pop_frame() is None
    assert jb.ready is False
    assert jb.stats().underruns == 1

    # A single frame is insufficient; playback stays gated until target_frames (3) accumulate
    jb.push_packet(3, frame)
    assert jb.ready is False
    assert jb.pop_frame() is None

    jb.push_packet(4, frame)
    assert jb.ready is False
    jb.push_packet(5, frame)
    assert jb.ready is True
    assert jb.pop_frame() == frame


def test_packet_loss_concealment_is_bounded_and_handles_uint32_wraparound() -> None:
    jb = JitterBuffer(target_frames=2, max_frames=20, max_loss_concealment_frames=4)
    f0 = _make_sine_frame(0)
    f1 = _make_sine_frame(240)

    # Start near uint32 wraparound boundary
    start_seq = MAX_UINT32 - 1
    assert jb.push_packet(start_seq, f0) is True
    # Duplicate and out-of-order late packets must be discarded
    assert jb.push_packet(start_seq, f0) is False
    assert jb.push_packet(start_seq - 1, f0) is False

    # Jump across uint32 wraparound with 50 lost packets; silence insertion must cap at 4 frames
    after_wrap_seq = 49
    assert jb.push_packet(after_wrap_seq, f1) is True

    stats: JitterBufferStats = jb.stats()
    assert stats.lost_packets == 50
    assert stats.late_or_duplicate_packets == 2
    # 1 initial frame + 4 bounded silence frames + 1 new frame = 6 frames total
    assert jb.buffered_frames == 6

    assert jb.pop_frame() == f0
    for _ in range(4):
        assert jb.pop_frame() == b"\x00" * PAYLOAD_BYTES
    assert jb.pop_frame() == f1


def test_overflow_drops_oldest_frames_when_exceeding_max_frames() -> None:
    jb = JitterBuffer(target_frames=2, max_frames=4)
    frames = [_make_sine_frame(i * 10) for i in range(6)]

    for seq, frame in enumerate(frames):
        jb.push_packet(seq, frame)

    assert jb.buffered_frames == 4
    assert jb.stats().overflow_drops == 2
    assert jb.pop_frame() == frames[2]


def test_jitter_buffer_validates_inputs_and_reset() -> None:
    jb = JitterBuffer(target_frames=2, max_frames=5)
    frame = _make_sine_frame()

    with pytest.raises(ValueError):
        jb.push_packet(-1, frame)
    with pytest.raises(ValueError):
        jb.push_packet(MAX_UINT32 + 1, frame)
    with pytest.raises(ValueError):
        jb.push_packet(True, frame)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        jb.push_packet(0, b"")
    with pytest.raises(ValueError):
        jb.push_packet(0, b"\x00" * (BYTES_PER_SAMPLE - 1))
    with pytest.raises(ValueError):
        jb.push_packet(0, b"\x00" * (PAYLOAD_BYTES + BYTES_PER_SAMPLE))

    jb.push_packet(0, frame)
    jb.push_packet(1, frame)
    assert jb.ready is True

    jb.reset()
    assert jb.ready is False
    assert jb.buffered_frames == 0
    assert jb.pop_frame() is None


def test_zero_crossing_sample_drop_and_insert_preserve_continuity() -> None:
    frame = _make_sine_frame()
    assert len(frame) == PAYLOAD_BYTES

    shortened = drop_one_stereo_sample_zero_crossing(frame)
    assert len(shortened) == PAYLOAD_BYTES - BYTES_PER_SAMPLE

    lengthened = insert_one_stereo_sample_zero_crossing(frame)
    assert len(lengthened) == PAYLOAD_BYTES + BYTES_PER_SAMPLE

    # Adjacent per-channel sample step around the splice remains smooth:
    # for a 1 kHz sine (amp 12000 @ 48 kHz), neighbor step at zero-crossing is ~1566,
    # so skipping the zero sample yields a 2x step (~3132), far below a full-scale click.
    short_samples = array("h")
    short_samples.frombytes(shortened)
    max_short_step = max(
        abs(short_samples[i + 2] - short_samples[i]) for i in range(len(short_samples) - 2)
    )
    assert max_short_step < 3500

    long_samples = array("h")
    long_samples.frombytes(lengthened)
    max_long_step = max(
        abs(long_samples[i + 2] - long_samples[i]) for i in range(len(long_samples) - 2)
    )
    assert max_long_step < 2000


def test_clock_drift_compensation_adjusts_samples_under_sustained_offset() -> None:
    frame = _make_sine_frame()

    # Fast sender: queue depth stays consistently above target_frames -> drops 1 stereo sample
    jb_fast = JitterBuffer(
        target_frames=4,
        max_frames=20,
        drift_threshold_frames=1.5,
        drift_cooldown_frames=10,
    )
    for seq in range(8):
        jb_fast.push_packet(seq, frame)

    fast_lengths: list[int] = []
    for next_seq in range(8, 30):
        out = jb_fast.pop_frame()
        assert out is not None
        fast_lengths.append(len(out))
        jb_fast.push_packet(next_seq, frame)

    assert (PAYLOAD_BYTES - BYTES_PER_SAMPLE) in fast_lengths
    assert jb_fast.stats().drift_samples_dropped >= 1

    # Slow sender: queue depth stays consistently below target_frames -> inserts 1 stereo sample
    jb_slow = JitterBuffer(
        target_frames=6,
        max_frames=20,
        drift_threshold_frames=1.5,
        drift_cooldown_frames=10,
    )
    for seq in range(6):
        jb_slow.push_packet(seq, frame)

    # Drain down to 2 frames without re-pushing so EMA falls below target - threshold
    for _ in range(4):
        assert jb_slow.pop_frame() is not None

    slow_lengths: list[int] = []
    for next_seq in range(6, 25):
        out = jb_slow.pop_frame()
        assert out is not None
        slow_lengths.append(len(out))
        jb_slow.push_packet(next_seq, frame)

    assert (PAYLOAD_BYTES + BYTES_PER_SAMPLE) in slow_lengths
    assert jb_slow.stats().drift_samples_inserted >= 1


def test_apply_volume_pcm16_scales_and_clamps() -> None:
    raw = struct.pack("<4h", 1000, -1000, 25000, -25000)

    assert apply_volume_pcm16(raw, 0.0) == b"\x00" * 8
    assert apply_volume_pcm16(raw, 1.0) == raw
    assert struct.unpack("<4h", apply_volume_pcm16(raw, 0.5)) == (500, -500, 12500, -12500)
    assert struct.unpack("<4h", apply_volume_pcm16(raw, 2.0)) == (2000, -2000, 32767, -32768)

    with pytest.raises(ValueError):
        apply_volume_pcm16(b"\x00\x01\x02", 1.0)
    with pytest.raises(ValueError):
        apply_volume_pcm16(raw, -0.1)
    with pytest.raises(ValueError):
        apply_volume_pcm16(raw, float("nan"))
    with pytest.raises(ValueError):
        apply_volume_pcm16(raw, True)  # type: ignore[arg-type]

def test_jitter_buffer_set_profile_switches_thresholds_on_the_fly() -> None:
    jb = JitterBuffer(profile=BufferProfile.STABLE_WIFI)
    frames = [_make_sine_frame(i * 10) for i in range(35)]
    for seq, frame in enumerate(frames):
        jb.push_packet(seq, frame)

    assert jb.profile is BufferProfile.STABLE_WIFI
    assert jb.target_frames == 20
    assert jb.max_frames == 60
    assert jb.buffered_frames == 35
    assert jb.ready is True

    # Switching to LOW_LATENCY trims oldest frames down to target_frames (9) without resetting
    jb.set_profile(BufferProfile.LOW_LATENCY)
    assert jb.profile is BufferProfile.LOW_LATENCY
    assert jb.target_frames == 9
    assert jb.max_frames == 27
    assert jb.buffered_frames == 9
    assert jb.ready is True
    assert jb.stats().overflow_drops == 26
    assert jb.pop_frame() == frames[26]

    # Switching back to STABLE_WIFI updates targets cleanly and preserves remaining frames
    jb.set_profile(BufferProfile.STABLE_WIFI)
    assert jb.profile is BufferProfile.STABLE_WIFI
    assert jb.target_frames == 20
    assert jb.max_frames == 60
    assert jb.buffered_frames == 8
    assert jb.ready is True
    assert jb.stats().overflow_drops == 26


def test_jitter_buffer_lowering_profile_trims_queued_frames_to_target_frames() -> None:
    jb = JitterBuffer(profile=BufferProfile.STABLE_WIFI)
    frames = [
        _make_sine_frame(i * 10)
        for i in range(BufferProfile.STABLE_WIFI.target_frames)
    ]
    for seq, frame in enumerate(frames):
        jb.push_packet(seq, frame)

    assert jb.buffered_frames == 20
    assert jb.ready is True

    # Stable -> Low Latency must drain oldest frames down to the new target so latency drops now
    jb.set_profile(BufferProfile.LOW_LATENCY)
    assert jb.buffered_frames == BufferProfile.LOW_LATENCY.target_frames == 9
    assert jb.ready is True
    assert jb.stats().overflow_drops == 11
    assert jb.pop_frame() == frames[11]

    # Low Latency -> Stable Wi-Fi must keep buffered frames and let the queue grow naturally
    jb_raise = JitterBuffer(profile=BufferProfile.LOW_LATENCY)
    low_frames = [
        _make_sine_frame(i * 10)
        for i in range(BufferProfile.LOW_LATENCY.target_frames)
    ]
    for seq, frame in enumerate(low_frames):
        jb_raise.push_packet(seq, frame)
    jb_raise.set_profile(BufferProfile.STABLE_WIFI)
    assert jb_raise.buffered_frames == 9
    assert jb_raise.ready is True
    assert jb_raise.stats().overflow_drops == 0


def test_jitter_buffer_lowering_profile_promotes_ready_when_trimmed_queue_meets_target() -> None:
    jb = JitterBuffer(profile=BufferProfile.STABLE_WIFI)
    for seq in range(10):
        jb.push_packet(seq, _make_sine_frame(seq * 10))
    assert jb.ready is False
    assert jb.buffered_frames == 10

    jb.set_profile(BufferProfile.LOW_LATENCY)
    assert jb.buffered_frames == 9
    assert jb.ready is True
    assert jb.stats().overflow_drops == 1