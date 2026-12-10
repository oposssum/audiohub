"""Persistent JSON user settings for AudioHub on Windows."""

from __future__ import annotations

import json
import math
import os
import socket
import tempfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from audio_hub.audio import BufferProfile
from audio_hub.config import MAX_VOLUME, MIN_VOLUME, get_default_config_path
from audio_hub.protocol import DEFAULT_CONTROL_PORT


class AppMode(str, Enum):
    """Mutually exclusive operating modes of an AudioHub window."""

    LISTEN = "listen"
    BROADCAST = "broadcast"


def _is_valid_port(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535


def _is_valid_volume(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and MIN_VOLUME <= value <= MAX_VOLUME
    )


def _is_valid_device_spec(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, str):
        return len(value.strip()) > 0
    return False


@dataclass(frozen=True, slots=True)
class AppSettings:
    """Validated user preferences persisted between AudioHub launches."""

    mode: AppMode = AppMode.LISTEN
    last_host: str = ""
    last_port: int = DEFAULT_CONTROL_PORT
    auto_reconnect: bool = True
    volume: float = 1.0
    buffer_profile: BufferProfile = BufferProfile.STABLE_WIFI
    output_device: int | str | None = None
    capture_device: int | str | None = None
    publisher_name: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.mode, AppMode):
            raise ValueError("mode must be an AppMode instance")
        if not isinstance(self.last_host, str):
            raise ValueError("last_host must be a string")
        object.__setattr__(self, "last_host", self.last_host.strip())

        if not _is_valid_port(self.last_port):
            raise ValueError("last_port must be an integer between 1 and 65535")
        if not isinstance(self.auto_reconnect, bool):
            raise ValueError("auto_reconnect must be a boolean")
        if not _is_valid_volume(self.volume):
            raise ValueError(f"volume must be between {MIN_VOLUME} and {MAX_VOLUME}")
        object.__setattr__(self, "volume", float(self.volume))

        if not isinstance(self.buffer_profile, BufferProfile):
            raise ValueError("buffer_profile must be a BufferProfile instance")
        if not _is_valid_device_spec(self.output_device):
            raise ValueError("output_device must be None, a non-negative int, or a non-empty str")
        if not _is_valid_device_spec(self.capture_device):
            raise ValueError("capture_device must be None, a non-negative int, or a non-empty str")
        if not isinstance(self.publisher_name, str):
            raise ValueError("publisher_name must be a string")
        object.__setattr__(self, "publisher_name", self.publisher_name.strip())

    def resolved_publisher_name(self) -> str:
        """Return configured broadcast name or fall back to the local machine hostname."""
        return self.publisher_name or socket.gethostname()

    def to_dict(self) -> dict[str, Any]:
        """Serialize settings into a JSON-compatible dictionary."""
        return {
            "mode": self.mode.value,
            "last_host": self.last_host,
            "last_port": self.last_port,
            "auto_reconnect": self.auto_reconnect,
            "volume": self.volume,
            "buffer_profile": self.buffer_profile.value,
            "output_device": self.output_device,
            "capture_device": self.capture_device,
            "publisher_name": self.publisher_name,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AppSettings:
        """Parse and sanitize a raw JSON dictionary, falling back per field on invalid values."""
        defaults = cls()

        mode = defaults.mode
        raw_mode = raw.get("mode")
        if isinstance(raw_mode, str):
            try:
                mode = AppMode(raw_mode.strip().lower())
            except ValueError:
                mode = defaults.mode

        last_host = raw.get("last_host") if isinstance(raw.get("last_host"), str) else defaults.last_host
        last_port = raw.get("last_port") if _is_valid_port(raw.get("last_port")) else defaults.last_port
        auto_reconnect = (
            raw.get("auto_reconnect")
            if isinstance(raw.get("auto_reconnect"), bool)
            else defaults.auto_reconnect
        )
        volume = float(raw["volume"]) if _is_valid_volume(raw.get("volume")) else defaults.volume

        buffer_profile = defaults.buffer_profile
        raw_profile = raw.get("buffer_profile")
        if isinstance(raw_profile, str):
            try:
                buffer_profile = BufferProfile(raw_profile.strip().lower())
            except ValueError:
                buffer_profile = defaults.buffer_profile

        raw_out = raw.get("output_device")
        output_device = raw_out if _is_valid_device_spec(raw_out) else defaults.output_device

        raw_cap = raw.get("capture_device")
        capture_device = raw_cap if _is_valid_device_spec(raw_cap) else defaults.capture_device

        publisher_name = (
            raw.get("publisher_name")
            if isinstance(raw.get("publisher_name"), str)
            else defaults.publisher_name
        )

        return cls(
            mode=mode,
            last_host=last_host,
            last_port=last_port,
            auto_reconnect=auto_reconnect,
            volume=volume,
            buffer_profile=buffer_profile,
            output_device=output_device,
            capture_device=capture_device,
            publisher_name=publisher_name,
        )


def load_settings(path: Path | None = None) -> AppSettings:
    """Load persisted settings from disk, returning defaults if missing or unreadable."""
    target = get_default_config_path() if path is None else path
    try:
        text = target.read_text(encoding="utf-8")
        parsed = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return AppSettings()

    if not isinstance(parsed, dict):
        return AppSettings()

    return AppSettings.from_dict(parsed)


def save_settings(settings: AppSettings, path: Path | None = None) -> Path:
    """Atomically persist user settings to disk as formatted UTF-8 JSON."""
    target = get_default_config_path() if path is None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(settings.to_dict(), indent=2, ensure_ascii=False) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".config_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return target