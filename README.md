# AudioHub

AudioHub is a cross-platform local network (LAN) audio streaming system for **Android** and **Windows**. Each application operates in one of two mutually exclusive modes — **Broadcast (Publisher)** or **Listen (Listener)** — enabling real-time PCM audio streaming across all device combinations (`Android ↔ Windows`, `Android ↔ Android`, `Windows ↔ Windows`).

## Key Features (v1.0)

- **Bidirectional Cross-Platform Support:** Independent native Kotlin app for Android (`API 29+`) and Python app for Windows (`Python 3.12+`) communicating strictly via a documented wire protocol.
- **Non-Destructive Local Capture:** Uses `AudioPlaybackCapture` on Android and `WASAPI Loopback` on Windows so local audio continues playing normally on the source device.
- **Low-Latency Uncompressed Audio:** Streams `48 kHz, stereo, 16-bit s16le` PCM in `5 ms` frames (`960` payload bytes + `34`-byte header) over UDP unicast.
- **Ping-Pong LAN Discovery:** Listeners discover active Publishers on demand via UDP port `45801` (`DISCOVER` → unicast `ANNOUNCE`), with manual IPv4 entry as a fallback.
- **Adaptive Jitter Buffer:** Configurable latency profiles (`Low Latency ~45 ms` / `Stable Wi-Fi ~100 ms`) with sample-level zero-crossing clock drift compensation.
- **Multi-Listener & Multi-Instance:** A single Publisher supports up to `5` concurrent Listeners; multiple Listener windows can run simultaneously on one PC to mix streams from different Publishers.

## Repository Layout

```text
audiohub/
├── AGENTS.md                  # Repository contract, verification commands, and architectural invariants
├── README.md                  # Project overview, build commands, and usage guide
├── shared/
│   └── protocol/
│       ├── protocol_spec.md   # Wire protocol specification (TCP 45800, UDP media, UDP 45801 discovery)
│       └── test_vectors.md    # Cross-platform protocol test vectors
├── docs/
│   ├── architecture.md        # System architecture, modules, and threading model
│   ├── network-firewall.md    # LAN requirements and Windows Defender Firewall configuration
│   └── testing.md             # Automated test commands and hardware acceptance checklist
├── android/                   # Android application (Kotlin, API 29+): Broadcast + Listen
│   └── scripts/build_apk.ps1  # PowerShell APK packaging script
└── windows/                   # Windows application (Python 3.12+): Broadcast + Listen
    └── scripts/build_exe.ps1  # PowerShell PyInstaller single-file EXE packaging script
```

## Security Scope

AudioHub v1.0 is designed strictly for **trusted local area networks (LAN)**. It has no cloud services, user accounts, encryption, authentication, or disk audio recording. Do not expose its ports (`TCP 45800`, `UDP 45801`) to the public internet.

---

## Development & Automated Verification

### Windows (`windows/`)

```powershell
cd windows
python -m venv .venv
.venv\Scripts\activate
python -m pip install -e ".[dev]"
python -m compileall src tests
python -m pytest
python -m audio_hub
```

### Android (`android/`)

Open `android/` in Android Studio (Android SDK 35, JDK 17) or run via Gradle wrapper:

```powershell
cd android
.\gradlew.bat testDebugUnitTest assembleDebug
```

---

## Release Packaging

### Build Windows Standalone Executable (`AudioHub.exe`)

From the repository root:

```powershell
powershell -ExecutionPolicy Bypass -File .\windows\scripts\build_exe.ps1
```

- Runs `compileall` and `pytest`, installs `PyInstaller` if missing, and outputs a windowed single-file executable at `windows/dist/AudioHub.exe`.
- Optional flags: `-SkipTests`, `-Clean`.

### Build Android APK

From the repository root:

```powershell
# Debug APK (output: android/dist/AudioHub-v<version>-debug.apk)
powershell -ExecutionPolicy Bypass -File .\android\scripts\build_apk.ps1

# Signed Release APK (output: android/dist/AudioHub-v<version>-release.apk)
powershell -ExecutionPolicy Bypass -File .\android\scripts\build_apk.ps1 -Release -KeystorePath C:\path\to\release.jks -KeyAlias audiohub
```

- Optional flags: `-SkipTests`, `-KeystorePassword`, `-KeyPassword` (or set `AUDIOHUB_KEYSTORE_PASSWORD` / `AUDIOHUB_KEY_PASSWORD`).

---

## Quick Usage Guide (Broadcast & Listen)

Ensure both devices are connected to the same local network (Wi-Fi / Ethernet) and Windows Defender Firewall allows AudioHub on **Private** networks (see `docs/network-firewall.md`).

### 1. Broadcasting System Audio (`Broadcast` Mode)

- **On Windows (`AudioHub.exe` or `python -m audio_hub`):**
  1. Select **Broadcast** mode at the top of the window.
  2. Choose the Windows playback device to capture via WASAPI Loopback and optionally customize the **Publisher Name**.
  3. Click **Start Broadcast**. The app displays your local LAN endpoint (`<IP>:45800`) and live connected listener count (`0/5` .. `5/5`).
- **On Android (`AudioHub` app):**
  1. Select **Broadcast** mode.
  2. Optionally edit the **Publisher Name** (defaults to device model) and tap **Start Broadcast**.
  3. Grant **Microphone / Audio Record** (`RECORD_AUDIO`) and **Notifications** permissions if prompted, then accept the Android **Screen / System Audio Capture** (`MediaProjection`) dialog.
  4. The foreground service starts broadcasting internal `USAGE_MEDIA` playback audio while keeping local device sound active.

### 2. Receiving Audio (`Listen` Mode)

- **On Windows or Android:**
  1. Select **Listen** mode.
  2. Click **Refresh** to scan the LAN via UDP `45801` and tap/select a discovered Publisher, or enter the Publisher's LAN IPv4 address and TCP port (`45800`) manually.
  3. Choose a jitter buffer profile:
     - **Low Latency (~45 ms):** Best for stable wired/5 GHz links, video, and interactive audio.
     - **Stable Wi-Fi (~100 ms):** Recommended for congested wireless networks.
  4. Adjust output **Volume (`0% – 200%`)**, toggle **Auto-reconnect** if desired, and click **Connect**.