# Testing & v1.0 Acceptance Checklist

## 1. Automated Verification

### Windows (`windows/`)

```powershell
cd windows
python -m compileall src tests
python -m pytest
```

Automated tests cover:
- Binary `MediaPacket` encoding/decoding, `uint32`/`uint64` bounds, and rejection of bad magic, version, flags, truncated, or trailing bytes (`test_protocol.py`).
- TCP JSON Lines framing, `4096`-byte line bound, invalid UTF-8/JSON rejection, and `DISCOVER` / `ANNOUNCE` / `BYE` validation (`test_protocol.py`).
- `JitterBuffer` pre-buffer gating, bounded overflow drops, bounded packet-loss silence insertion, and zero-crossing clock-drift sample adjustment (`test_audio.py`).
- PCM volume scaling, PortAudio output device switching, and WASAPI Loopback resampling/normalization to `48 kHz` stereo `s16le` (`test_audio.py`, `test_capture.py`).
- `PublisherServer` and `ListenerClient` TCP/UDP handshakes, `5/5` listener capacity enforcement, heartbeat timeouts, Ping-Pong discovery, and auto-reconnect (`test_network.py`).
- Tkinter UI mode exclusivity, discovery list selection, and `%APPDATA%\AudioHub\config.json` persistence (`test_ui.py`)[cite: 5, 6].

### Android (`android/`)

```powershell
cd android
.\gradlew.bat testDebugUnitTest assembleDebug
```

Automated JVM unit tests cover:
- Binary `MediaPacket` header layout (`34` bytes), round-trip serialization, and malformed datagram rejection (`ProtocolCodecTest.kt`).
- Control and discovery JSON message parsing/validation (`ProtocolCodecTest.kt`).
- `PublisherEngine` TCP control server, `6.0 s` client timeout reclamation, `5/5` listener cap, `STREAM_STOP`, UDP media fan-out, and `DISCOVER` → `ANNOUNCE` responder (`PublisherEngineTest.kt`).
- Wi-Fi/LAN IPv4 interface selection (`NetworkUtilsTest.kt`).
- Kotlin `JitterBuffer` pre-buffer gating, `uint32` sequence wraparound, loss accounting, drift compensation, and `ListenerClient` state transitions (`JitterBufferTest.kt`, `ListenerClientTest.kt`).
- `AudioHubViewModel` mode exclusivity, validation, and `UserSettings` persistence (`AudioHubViewModelTest.kt`, `AppPreferencesTest.kt`).
- Listener foreground-service lifetime policy for active, reconnecting, disconnected, and terminal-error states (`ListenerPlaybackPolicyTest.kt`).

---

## 2. Hardware & Cross-Platform Acceptance Checklist (v1.0)

Use the packaged release artifacts (`windows/dist/AudioHub.exe` and `android/dist/AudioHub-v<version>-debug.apk`) on real devices connected to the same Wi-Fi/LAN router:

- [ ] **1. All Four Streaming Directions:**
  - Verify clear, uninterrupted audio playback across:
    - `Android Broadcast → Windows Listen`
    - `Windows Broadcast → Android Listen`
    - `Android Broadcast → Android Listen`
    - `Windows Broadcast → Windows Listen`
- [ ] **2. Non-Destructive Local Playback:**
  - Confirm audio continues playing normally through speakers/headphones on both Android and Windows while broadcasting.
- [ ] **3. Ping-Pong LAN Discovery (`UDP 45801`):**
  - Open **Listen** mode on both platforms and tap **Refresh**; verify active Publishers appear automatically with accurate device name, platform, and listener count (`X/5`).
  - Stop a Publisher and confirm `BYE` removes the entry immediately; also verify manual IPv4 connection works when discovery is bypassed.
- [ ] **4. Multi-Listener Capacity & Lifecycle:**
  - Connect `5` concurrent Listeners to one Publisher; verify a `6th` Listener receives `JOIN_REJECT` (`listener_limit`) without disrupting active streams.
  - Disconnect and reconnect a single Listener cleanly (`LEAVE` frees the slot immediately); stop the Publisher and confirm all Listeners receive `STREAM_STOP` and exit `PLAYING`.
- [ ] **5. Multi-Instance Windows Listeners:**
  - Launch two `AudioHub.exe` windows on the same Windows PC in **Listen** mode and connect them to two different Publishers simultaneously; confirm both streams mix cleanly without port conflicts.
- [ ] **6. 30-Minute Stability & Clock-Drift Soak:**
  - Run a continuous 30-minute stream over Wi-Fi; confirm bounded memory usage, stable jitter buffer depth (no periodic audio clicks or progressive lag buildup), and brief silence substitution under packet loss.
- [ ] **7. End-to-End Latency Target:**
  - Verify subjective/measured capture-to-output latency across both buffer profiles (`Low Latency ~45 ms` and `Stable Wi-Fi ~100 ms`), confirming total end-to-end latency stays well under `300 ms`.
- [ ] **8. Android Screen-Off Streaming:**
  - Start an Android Listener session and turn the screen off for 10+ minutes; confirm playback continues without reconnecting and toggling the screen does not interrupt audio.
  - Start an Android Publisher broadcast and turn the screen off; confirm it keeps serving connected Listeners. Disconnect the Listener and verify locks/notification are released promptly.