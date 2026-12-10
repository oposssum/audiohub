"""CLI / GUI entry point for `python -m audio_hub` and the `audio-hub` script."""

from __future__ import annotations

import sys

from audio_hub.ui import run_gui


def main() -> int:
    """Launch the AudioHub Windows desktop application."""
    return run_gui()


if __name__ == "__main__":
    sys.exit(main())