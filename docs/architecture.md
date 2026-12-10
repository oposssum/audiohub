# System Architecture

AudioHub follows a **protocol-only coupling** architecture. The Android (`android/`) and Windows (`windows/`) applications share no runtime code or dependencies; any client implementing `shared/protocol/protocol_spec.md` can interoperate seamlessly.

## 1. Operating Modes & Invariants

- **Mutually Exclusive Modes per Instance:** A running application instance acts either as a **Publisher** or as a **Listener** (never both simultaneously) to prevent acoustic feedback loops.
- **Non-Destructive Capture:** Active Publishers capture a digital tap of system playback without muting, attenuating, or altering local audio volume on the source device.
- **Multi-Instance Safe Listeners:** Listeners bind ephemeral local UDP ports (`0.0.0.0:0`) for both media reception and LAN discovery. Multiple Listener instances may run concurrently on the same host to receive and mix streams from multiple Publishers.

## 2. Wire Protocol Layers

1. **Discovery Plane (UDP `45801`):**
   - A Listener sends a JSON `DISCOVER` datagram containing a random `nonce` from an ephemeral UDP socket to `255.255.255.255:45801`.
   - Active Publishers listening on `0.0.0.0:45801` reply via **UDP unicast** directly to the sender's `(ip, port)` with an `ANNOUNCE` payload containing `stream_id`, `publisher_name`, `platform`, `tcp_port`, and listener count.
   - Upon stopping a broadcast, a Publisher emits a one-shot `BYE` broadcast so open Listeners remove the entry immediately.
2. **Control Plane (TCP `45800`):**
   - UTF-8 JSON Lines (`\n`-delimited, max `4096` bytes per line).
   - Handshake: `HELLO` → `JOIN` (with client's ephemeral `udp_port`) → `JOIN_ACCEPT` (or `JOIN_REJECT` if capacity `5/5` is reached).
   - Bidirectional `HEARTBEAT` every `2.0 s`; connections silent for `6.0 s` are closed and freed. Graceful termination uses `LEAVE` (Listener) and `STREAM_STOP` (Publisher).
3. **Media Plane (UDP Unicast):**
   - Publisher transmits immutable `994`-byte UDP datagrams (`34`-byte big-endian header + `960` bytes of `48 kHz, stereo, s16le` PCM representing `5 ms` of audio) to each registered Listener's `(tcp_peer_ip, udp_port)`.

## 3. Windows Application (`windows/`)

- **UI Thread (`Tkinter`):** Runs strictly on the main thread. Background workers push state and statistics updates via `root.after`.
- **Network Worker (`asyncio` in background thread):** Manages TCP control connections, UDP media sockets, and on-demand Ping-Pong discovery.
- **Listener Audio Path (`JitterBuffer` + `PortAudio`):**
  - Incoming UDP packets are validated, deduplicated, and placed into a bounded `JitterBuffer`.
  - Playback starts only once `target_frames` pre-buffer depth is accumulated.
  - Packet gaps insert bounded silence frames (`0x00`); late/duplicate packets are discarded.
  - Persistent clock drift between source and sink clocks is compensated by inserting or dropping a single stereo sample at zero-crossings without pitch distortion.
  - The `sounddevice` (`PortAudio`) callback only reads from a lock-protected PCM ring and never performs network I/O or blocking operations.
- **Publisher Audio Path (`WASAPI Loopback`):**
  - Captures system output from the selected Windows playback device via WASAPI Loopback without interrupting local output.
  - Resamples/normalizes device sample rates (e.g., `44.1 kHz`) to `48 kHz, stereo, s16le` (`240` samples per `5 ms` frame) and sends silence/keep-alive frames during system idle periods.

## 4. Android Application (`android/`)

- **Foreground Service (`AudioCaptureService`):**
  - Owns `MediaProjection`, `AudioPlaybackCaptureConfiguration` (`USAGE_MEDIA`), `AudioRecord` (`48 kHz, stereo, ENCODING_PCM_16BIT`), TCP control server (`45800`), UDP discovery responder (`45801`), and UDP media sender.
  - Network transmission is decoupled from the `AudioRecord` read loop so a slow or disconnected Listener never stalls audio capture.
  - Per-client control threads read incoming `LEAVE` and `HEARTBEAT` messages with a `6.0 s` socket read timeout so stale listener slots are reclaimed promptly.
- **Listener Mode (`AudioTrack`):**
  - Connects to a discovered or manually entered Publisher, buffers incoming `5 ms` PCM frames in a bounded Kotlin `JitterBuffer` with drift compensation, and writes to a low-latency `AudioTrack` (`USAGE_MEDIA`).