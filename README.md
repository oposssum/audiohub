# AudioHub

AudioHub is a cross-platform local network (LAN) audio streaming system for **Android** and **Windows**. Each application operates in one of two mutually exclusive modes — **Publisher (Broadcast)** or **Listener (Listen)** — enabling real-time PCM audio streaming across all device combinations (`Android ↔ Windows`, `Android ↔ Android`, `Windows ↔ Windows`).

## Key Features (v1.0)

- **Bidirectional Cross-Platform Support:** Independent native Kotlin app for Android (`API 29+`) and Python app for Windows (`Python 3.12+`) communicating strictly via a documented wire protocol.
- **Non-Destructive Capture:** Uses `AudioPlaybackCapture` on Android and `WASAPI Loopback` on Windows so local audio continues playing normally on the source device.
- **Low-Latency Uncompressed Audio:** Streams `48 kHz, stereo, 16-bit s16le` PCM in `5 ms` frames (`960` payload bytes + `34`-byte header) over UDP unicast.
- **Ping-Pong LAN Discovery:** Listeners discover active Publishers on demand via UDP port `45801` (`DISCOVER` → unicast `ANNOUNCE`), with manual IP entry as a fallback.
- **Adaptive Jitter Buffer:** Configurable latency profiles (`Low Latency ~45 ms` / `Stable Wi-Fi ~100 ms`) with sample-level zero-crossing clock drift compensation.
- **Multi-Listener & Multi-Instance:** A single Publisher supports up to `5` concurrent Listeners; multiple Listener windows can run simultaneously on one PC to mix streams from different Publishers.

## Repository Layout

```text
audiohub/
├── AGENTS.md                  # Repository contract, verification commands, and architectural invariants
├── README.md                  # Project overview and quick start
├── shared/
│   └── protocol/
│       ├── protocol_spec.md   # Wire protocol specification (TCP 45800, UDP media, UDP 45801 discovery)
│       └── test_vectors.md    # Cross-platform protocol test vectors
├── docs/
│   ├── architecture.md        # System architecture and threading model
│   ├── network-firewall.md    # LAN requirements and Windows Defender Firewall configuration
│   └── testing.md             # Automated test commands and hardware acceptance checklist
├── android/                   # Android application (Kotlin, API 29+): Publisher + Listener
└── windows/                   # Windows application (Python 3.12+): Publisher + Listener
```

## Security Scope

AudioHub v1.0 is designed strictly for **trusted local area networks (LAN)**. It has no cloud services, user accounts, encryption, authentication, or disk audio recording. Do not expose its ports to the public internet.

## Quick Start & Verification

### Windows (`windows/`)

```bash
cd windows
python -m venv .venv
.venv\Scripts\activate
python -m pip install -e . pytest
python -m compileall src tests
python -m pytest
python -m audio_hub
```

### Android (`android/`)

Open `android/` in Android Studio (Android SDK 35, JDK 17) or run via Gradle wrapper:

```bash
cd android
./gradlew testDebugUnitTest assembleDebug
```

*(On Windows, use `gradlew.bat` instead of `./gradlew`.)*