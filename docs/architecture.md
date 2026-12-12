# System Architecture

AudioHub follows a **protocol-only coupling** architecture. The Android (`android/`) and Windows (`windows/`) applications share no runtime code or dependencies; any client implementing `shared/protocol/protocol_spec.md` can interoperate seamlessly.

## 1. Operating Modes & Invariants

- **Mutually Exclusive Modes per Instance:** A running application instance acts either as a **Broadcast (Publisher)** or as a **Listen (Listener)** client (never both simultaneously) to prevent acoustic feedback loops.
- **Non-Destructive Capture:** Active Publishers capture a digital tap of system playback without muting, attenuating, or altering local audio volume on the source device.
- **Multi-Instance Safe Listeners:** Listeners bind ephemeral local UDP ports (`0.0.0.0:0`) for both media reception and LAN discovery. Multiple Listener instances may run concurrently on the same host to receive and mix streams from multiple Publishers.

## 2. Wire Protocol Layers

1. **Discovery Plane (UDP `45801`):**
   - A Listener sends a JSON `DISCOVER` datagram containing a random `nonce` from an ephemeral UDP socket (`0.0.0.0:0`) to `255.255.255.255:45801`.
   - Active Publishers listening on `0.0.0.0:45801` reply via **UDP unicast** directly to the sender's `(ip, port)` with an `ANNOUNCE` payload containing `stream_id`, `publisher_name`, `platform`, `tcp_port`, `listeners`, and `max_listeners` (`5`).
   - Upon stopping a broadcast, a Publisher emits a one-shot `BYE` broadcast (`255.255.255.255:45801`) so open Listener screens remove the entry immediately.
2. **Control Plane (TCP `45800`):**
   - UTF-8 JSON Lines (`\n`-delimited, max `4096` bytes per line).
   - Handshake: `HELLO` → `JOIN` (with client's ephemeral `udp_port`) → `JOIN_ACCEPT` (with `audio` format descriptors including `sample_width: 2`, `stream_id`, `publisher_name`) or `JOIN_REJECT` (`listener_limit` when `5/5` slots are occupied).
   - Bidirectional `HEARTBEAT` every `2.0 s`; connections silent for `6.0 s` are closed and freed. Graceful termination uses `LEAVE` (Listener) and `STREAM_STOP` (Publisher).
3. **Media Plane (UDP Unicast):**
   - Publisher transmits `994`-byte UDP datagrams (`34`-byte big-endian header with magic `AH` + `960` bytes of `48 kHz, stereo, s16le` PCM representing `240` stereo samples / `5 ms` of audio) to each registered Listener's `(tcp_peer_ip, udp_port)`.

## 3. Windows Application (`windows/src/audio_hub/`)

- **`protocol.py`:** Strict encoder/decoder and validator for `MediaPacket`, TCP JSON Lines control messages, and UDP Ping-Pong discovery datagrams.
- **`audio.py` & `output.py`:**
  - `JitterBuffer` gates playback startup until `target_frames` pre-buffer depth is reached (`9` frames / `45 ms` for Low Latency; `20` frames / `100 ms` for Stable Wi-Fi).
  - Packet gaps insert bounded silence (`0x00`) to prevent unbounded buffer growth; late/duplicate packets are dropped.
  - Persistent source/sink clock drift is compensated by inserting or dropping a single stereo sample at zero-crossings without pitch distortion.
  - `AudioOutput` wraps `sounddevice` (`PortAudio`) with device enumeration and a lock-protected callback that performs zero network I/O or blocking operations.
- **`capture.py`:** Captures system output via Windows `WASAPI Loopback`, resamples/normalizes device sample rates and channel counts to `48 kHz, stereo, s16le` (`960` bytes / `5 ms`), and emits silence keep-alive frames during system idle periods.
- **`publisher_server.py` & `network.py`:** Asyncio TCP/UDP server (`PublisherServer`, max `5` listeners, `6.0 s` heartbeat watchdog, UDP `45801` responder) and async Listener network client (`ListenerClient` with ephemeral UDP discovery and exponential-backoff auto-reconnect).
- **`ui.py` & `settings.py`:** Unified `Tkinter` GUI running strictly on the main thread (`root.after` polling + thread-safe UI queue) with automatic cleanup on mode switches and JSON persistence in `%APPDATA%\AudioHub\config.json`[cite: 5, 6].

## 4. Android Application (`android/app/src/main/java/com/audiohub/`)

- **`protocol/`:** Kotlin codec (`MediaPacket`, `ControlMessage`, `DiscoveryMessage`, `ProtocolConstants`) matching the wire specification.
- **`service/AudioCaptureService.kt` & `service/PublisherEngine.kt`:**
  - Foreground Service (`foregroundServiceType="mediaProjection"`) owning `MediaProjection`, `AudioPlaybackCaptureConfiguration` (`USAGE_MEDIA`), and `AudioRecord` (`48 kHz, stereo, ENCODING_PCM_16BIT`)[cite: 4].
  - `PublisherEngine` decouples UDP transmission from the `AudioRecord` read loop via a bounded frame queue (`ArrayBlockingQueue`), runs per-client TCP reader threads with a `6.0 s` socket read timeout (`soTimeout = 6000`), broadcasts `STREAM_STOP` and `BYE` on stop, and answers `DISCOVER` queries on UDP `45801`.
  - `NetworkUtils` prioritizes active LAN/Wi-Fi IPv4 interfaces (`wlan*`, `ap*`, `eth*`) over cellular or VPN tunnels[cite: 4].
- **`listener/`:**
  - `JitterBuffer`: Thread-safe Kotlin jitter buffer with pre-buffer gating, `uint32` sequence wraparound handling, bounded concealment, zero-crossing clock-drift sample adjustment, and PCM16 volume gain (`0% – 200%`)[cite: 4].
  - `LanDiscoveryClient` & `ListenerClient`: Ephemeral UDP Ping-Pong discovery and TCP/UDP Listener state machine with auto-reconnect[cite: 4].
  - `AudioTrackPlayer`: Low-latency `AudioTrack` (`USAGE_MEDIA`, `CONTENT_TYPE_MUSIC`, `MODE_STREAM`, `PERFORMANCE_MODE_LOW_LATENCY`).
- **`ui/`:** `MainActivity`, `AudioHubViewModel`, and `SharedPreferencesSettingsStore` enforcing mutually exclusive Broadcast/Listen modes, runtime permission checks (`RECORD_AUDIO`, `POST_NOTIFICATIONS` on Android 13+), and settings persistence[cite: 4].