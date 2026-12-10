# Testing & v1.0 Acceptance Checklist

## 1. Automated Verification

### Windows (`windows/`)

```bash
cd windows
python -m compileall src tests
python -m pytest
```

Automated tests cover:
- Binary `MediaPacket` encoding/decoding, `uint32`/`uint64` bounds, and rejection of bad magic, version, flags, truncated, or trailing bytes.
- TCP JSON Lines framing, `4096`-byte line bound, invalid UTF-8/JSON rejection, and `DISCOVER` / `ANNOUNCE` / `BYE` validation.
- `JitterBuffer` pre-buffer gating, bounded overflow drops, bounded packet-loss silence insertion, and zero-crossing clock-drift sample adjustment.
- PCM volume scaling and audio frame resampling/normalization to `48 kHz` stereo `s16le`.

### Android (`android/`)

```bash
cd android
./gradlew testDebugUnitTest assembleDebug
```

*(On Windows, run `gradlew.bat testDebugUnitTest assembleDebug`.)*

Automated JVM unit tests cover:
- Binary `MediaPacket` header layout (`34` bytes), round-trip serialization, and malformed datagram rejection.
- Control and discovery JSON message parsing/validation.
- Kotlin `JitterBuffer` pre-buffer gating, sequence wraparound, loss accounting, and drift compensation.

---

## 2. Hardware & Cross-Platform Acceptance Checklist (v1.0)

1. **All Four Streaming Directions:**
   - Verify audio playback end-to-end across:
     - `Android Publisher → Windows Listener`
     - `Windows Publisher → Android Listener`
     - `Android Publisher → Android Listener`
     - `Windows Publisher → Windows Listener`
2. **Non-Destructive Local Playback:**
   - Confirm audio continues playing normally through speakers/headphones on both Android and Windows while broadcasting.
3. **Ping-Pong LAN Discovery (`UDP 45801`):**
   - Open Listener mode on both platforms and verify active Publishers appear automatically with accurate device name, platform, and listener count (`X/5`); verify `BYE` removes stopped Publishers and manual IP fallback connects cleanly.
4. **Multi-Listener Capacity & Lifecycle:**
   - Connect `5` concurrent Listeners to one Publisher; verify a `6th` Listener receives `JOIN_REJECT` (`listener_limit`) without disrupting active streams.
   - Disconnect and reconnect a single Listener cleanly (`LEAVE` frees the slot immediately); stop the Publisher and confirm all Listeners receive `STREAM_STOP` and exit `PLAYING`.
5. **Multi-Instance Windows Listeners:**
   - Launch two AudioHub windows on the same Windows PC in Listener mode and connect them to two different Publishers simultaneously; confirm both streams mix cleanly without port conflicts.
6. **30-Minute Stability & Clock-Drift Soak:**
   - Run a continuous 30-minute stream over Wi-Fi; confirm bounded memory usage, stable jitter buffer depth (no periodic audio clicks or progressive lag buildup), and brief silence substitution under packet loss.
7. **End-to-End Latency Target:**
   - Measure capture-to-output latency using a synchronized impulse test across both buffer profiles (`Low Latency ~45 ms` and `Stable Wi-Fi ~100 ms`), confirming total end-to-end latency remains under `300 ms`.