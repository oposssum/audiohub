# AGENTS.md

## Project Overview
AudioHub consists of independent Android (`android/`) and Windows (`windows/`) applications for real-time audio streaming over a trusted local area network (LAN). Each application operates in one of two mutually exclusive modes — **Publisher (Broadcast)** or **Listener (Listen)** — and communicates with other devices strictly through the shared wire protocol without platform coupling.

## Source of Truth
- Wire protocol specification: `shared/protocol/protocol_spec.md`
- Protocol test vectors: `shared/protocol/test_vectors.md`
- System architecture: `docs/architecture.md`
- Development roadmap to v1.0: `BACKLOG.md`

## Tech Stack & Verification Commands
- **Shared Protocol (`shared/protocol/`):** Language-independent specification (JSON Lines over TCP + Binary UDP).
- **Windows App (`windows/`):** Python 3.12+, `asyncio`, `sounddevice` (PortAudio + WASAPI Loopback), `Tkinter`, `pytest`, `PyInstaller`.
  - Syntax check and unit tests:
    ```bash
    cd windows && python -m compileall src tests && python -m pytest
    ```
- **Android App (`android/`):** Kotlin, Gradle (Kotlin DSL), Android SDK 35 (`minSdk = 29`, `targetSdk = 35`), JDK 17, `MediaProjection` + `AudioPlaybackCapture`, `AudioTrack`.
  - Unit tests and debug build:
    ```bash
    cd android && ./gradlew testDebugUnitTest assembleDebug
    ```
    *(On Windows, use `gradlew.bat` instead of `./gradlew`.)*

## Versioning

The Android and Windows applications are versioned and released **independently** (both currently `1.0.0`); their version numbers MUST NOT be tied to each other.

After merging significant changes into `master`, update the affected application version using the `xx.yy.zz` scheme:
- `xx` — big release that makes the previous `xx` version obsolete (new major features/reworks, new user workflow, or a different approach to the whole app).
- `yy` — new features or UI fixes/improvements that users will notice, but not major enough to be a big release.
- `zz` — patches, bug fixes, and improvements not really visible to users.

Version source locations (update every listed location for the affected app):
- **Android:** `android/app/build.gradle.kts` → `android.defaultConfig.versionName` (display/package version shown next to the app title) and `versionCode` (monotonic integer; increment on every version change).
- **Windows:** `windows/pyproject.toml` → `[project].version` and `windows/src/audio_hub/__init__.py` → `__version__` (shown in the window title). Keep both values identical.

### Release Tagging & Artifact Naming
Because the Android and Windows applications are versioned and released independently, release tags MUST be platform-prefixed:
- Android tags: `android-vX.Y.Z` (e.g., `android-v1.0.0`)
- Windows tags: `windows-vX.Y.Z` (e.g., `windows-v1.0.0`)

Generated release assets MUST follow explicit platform-prefixed naming conventions:
- Windows artifact: `AudioHub-Windows-v1.0.0.exe` (or zipped bundle/installer if applicable)
- Android artifact: `AudioHub-Android-v1.0.0-debug.apk` / `AudioHub-Android-v1.0.0-release.apk`

## Brainstorm Gate Triggers
Before writing implementation code, always align on contracts, message schemas, state transitions, and edge cases when modifying:
- `shared/protocol/*`
- `android/app/src/main/java/com/audiohub/protocol/*`
- `windows/src/audio_hub/protocol.py` (or any packet serialization/validation/discovery module)
- Any task in `BACKLOG.md` tagged `[BRAINSTORM REQUIRED]`

## Architectural Invariants
1. **Protocol-Only Coupling:** `android/` and `windows/` share no runtime dependencies and interoperate strictly by complying with `shared/protocol/protocol_spec.md`.
2. **Fixed Wire Audio Format:** PCM signed 16-bit little-endian (`s16le`), `48,000 Hz`, `2 channels (stereo)`, `5 ms` frame (`240` samples/channel = `960` payload bytes), `34-byte` big-endian header with magic `AH` (`0x4148`) and `protocol_version = 1`.
3. **Non-Destructive Local Playback:** An active Publisher **never** mutes, attenuates, or alters local audio output on the source device (using `AudioPlaybackCapture` on Android and `WASAPI Loopback` on Windows).
4. **Mutually Exclusive Modes per Instance:** A single running app instance operates either as a Publisher or as a Listener (simultaneous broadcasting and listening in one instance is forbidden to prevent acoustic feedback loops).
5. **Multi-Instance Safe Listener:** Running multiple Listener instances concurrently on the same host to receive streams from multiple Publishers is supported; single-instance locks and fixed client UDP ports are forbidden (always bind ephemeral `0.0.0.0:0`).
6. **Audio & UI Thread Isolation:**
   - On Windows, the PortAudio callback performs no network I/O, buffer allocations, or blocking calls; Tkinter UI updates run strictly on the main thread via `root.after`.
   - On Android, audio capture and the network server run exclusively inside a Foreground Service (`mediaProjection`), and a slow client must never block the `AudioRecord` capture loop.
7. **Network Scope (v1.0):** Trusted LAN only, with no cloud services, user accounts, or disk audio recording; maximum concurrent listeners per Publisher is `5`.
8. **English-Only Repository Artifacts:** All committed documentation (`AGENTS.md`, `README.md`, `docs/*.md`, `shared/protocol/*.md`), code comments, identifiers, and Git commit messages MUST be written strictly in English.