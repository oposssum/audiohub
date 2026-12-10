"""Runtime audio configuration and default paths for AudioHub on Windows."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

from audio_hub.audio import BufferProfile
from audio_hub.protocol import CHANNELS, SAMPLES_PER_FRAME, SAMPLE_RATE

MIN_VOLUME = 0.0
MAX_VOLUME = 2.0


def get_default_config_path() -> Path:
    """Return the per-user JSON configuration file path for AudioHub."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "AudioHub" / "config.json"
    return Path.home() / ".config" / "audio-hub" / "config.json"


@dataclass(frozen=True, slots=True)
class ListenerAudioConfig:
    """Validated PortAudio playback settings for the Windows Listener."""

    sample_rate: int = SAMPLE_RATE
    channels: int = CHANNELS
    blocksize: int = SAMPLES_PER_FRAME
    latency: str | float = "low"
    output_device: int | str | None = None
    buffer_profile: BufferProfile = BufferProfile.STABLE_WIFI
    volume: float = 1.0

    def __post_init__(self) -> None:
        if isinstance(self.sample_rate, bool) or self.sample_rate != SAMPLE_RATE:
            raise ValueError(f"Wire protocol requires sample_rate={SAMPLE_RATE}")
        if isinstance(self.channels, bool) or self.channels != CHANNELS:
            raise ValueError(f"Wire protocol requires channels={CHANNELS}")
        if (
            isinstance(self.blocksize, bool)
            or not isinstance(self.blocksize, int)
            or self.blocksize < 0
        ):
            raise ValueError("blocksize must be a non-negative integer (0 for host default)")
        if (
            isinstance(self.volume, bool)
            or not isinstance(self.volume, (int, float))
            or not math.isfinite(self.volume)
            or self.volume < MIN_VOLUME
            or self.volume > MAX_VOLUME
        ):
            raise ValueError(f"volume must be between {MIN_VOLUME} and {MAX_VOLUME}")
        if not isinstance(self.buffer_profile, BufferProfile):
            raise ValueError("buffer_profile must be a BufferProfile instance")