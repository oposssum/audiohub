"""Unit tests for persistent user settings serialization and recovery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from audio_hub.audio import BufferProfile
from audio_hub.protocol import DEFAULT_CONTROL_PORT
from audio_hub.settings import AppMode, AppSettings, load_settings, save_settings


def test_app_settings_defaults_and_validation() -> None:
    defaults = AppSettings()
    assert defaults.mode is AppMode.LISTEN
    assert defaults.last_host == ""
    assert defaults.last_port == DEFAULT_CONTROL_PORT
    assert defaults.auto_reconnect is True
    assert defaults.volume == 1.0
    assert defaults.buffer_profile is BufferProfile.STABLE_WIFI
    assert defaults.output_device is None
    assert defaults.capture_device is None
    assert defaults.publisher_name == ""
    assert len(defaults.resolved_publisher_name()) > 0

    with pytest.raises(ValueError):
        AppSettings(last_port=0)
    with pytest.raises(ValueError):
        AppSettings(last_port=70000)
    with pytest.raises(ValueError):
        AppSettings(last_port=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AppSettings(volume=-0.1)
    with pytest.raises(ValueError):
        AppSettings(volume=2.5)
    with pytest.raises(ValueError):
        AppSettings(volume=float("nan"))
    with pytest.raises(ValueError):
        AppSettings(auto_reconnect="yes")  # type: ignore[arg-type]


def test_save_and_load_settings_round_trip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "nested" / "config.json"
    original = AppSettings(
        mode=AppMode.BROADCAST,
        last_host="192.168.1.42",
        last_port=45810,
        auto_reconnect=False,
        volume=1.35,
        buffer_profile=BufferProfile.LOW_LATENCY,
        output_device="Headphones (USB DAC)",
        capture_device=3,
        publisher_name="StudioWorkstation",
    )

    saved_path = save_settings(original, cfg_path)
    assert saved_path == cfg_path
    assert cfg_path.is_file()

    loaded = load_settings(cfg_path)
    assert loaded == original


def test_load_settings_recovers_from_missing_or_corrupt_files(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist.json"
    assert load_settings(missing_path) == AppSettings()

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{not-valid-json", encoding="utf-8")
    assert load_settings(corrupt_path) == AppSettings()

    non_dict_path = tmp_path / "list.json"
    non_dict_path.write_text("[1, 2, 3]", encoding="utf-8")
    assert load_settings(non_dict_path) == AppSettings()

    # Partial corruption sanitizes bad fields while preserving valid ones
    partial_path = tmp_path / "partial.json"
    partial_path.write_text(
        json.dumps(
            {
                "mode": "unknown_mode",
                "last_host": "  10.0.0.5  ",
                "last_port": -99,
                "auto_reconnect": False,
                "volume": 99.0,
                "buffer_profile": "low_latency",
                "output_device": "Speakers (Realtek)",
                "capture_device": True,
                "publisher_name": "  LivingRoomPC  ",
            }
        ),
        encoding="utf-8",
    )
    sanitized = load_settings(partial_path)
    assert sanitized.mode is AppMode.LISTEN
    assert sanitized.last_host == "10.0.0.5"
    assert sanitized.last_port == DEFAULT_CONTROL_PORT
    assert sanitized.auto_reconnect is False
    assert sanitized.volume == 1.0
    assert sanitized.buffer_profile is BufferProfile.LOW_LATENCY
    assert sanitized.output_device == "Speakers (Realtek)"
    assert sanitized.capture_device is None
    assert sanitized.publisher_name == "LivingRoomPC"