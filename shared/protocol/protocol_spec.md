# AudioHub Wire Protocol — Specification v1.0

AudioHub is a platform-independent local network (LAN) audio streaming protocol. Any compliant application (`android`, `windows`, or future clients) may operate as either a **Publisher** or a **Listener** by implementing this specification.

Security scope for v1.0: **trusted LAN only** (no internet relay, accounts, encryption, or disk recording).

---

## 1. Fixed Media Format & Ports

- **Encoding:** PCM signed 16-bit little-endian (`s16le`)
- **Sample rate:** `48,000 Hz`
- **Channels:** `2` (stereo, interleaved L/R)
- **Sample width:** `2` bytes per channel (`4` bytes per stereo sample)
- **Frame duration:** `5 ms` (`240` stereo samples = `960` PCM payload bytes)
- **TCP control port:** `45800` (default)
- **UDP media port:** dynamically bound per Listener (`0.0.0.0:0`) and advertised in `JOIN`
- **UDP discovery port:** `45801` (Publisher listens on `0.0.0.0:45801`; Listener sends from ephemeral `0.0.0.0:0`)
- **Maximum concurrent listeners per Publisher:** `5`

A standard 5 ms payload (`960` bytes) plus the `34`-byte header produces a `994`-byte UDP datagram, staying safely below standard IPv4 MTU (`1500` bytes) without IP fragmentation.

### Platform Invariants

1. **Non-destructive capture:** An active Publisher MUST NOT mute, attenuate, or alter local audio playback on the source device.
2. **Mutually exclusive mode per instance:** A single running app instance acts as either Publisher or Listener (never both simultaneously) to prevent acoustic feedback loops.
3. **Multi-instance Listener safety:** Listeners MUST bind ephemeral UDP ports (`0.0.0.0:0`) for both media and discovery so multiple Listener instances can run concurrently on the same host.

---

## 2. TCP Control Channel (Port `45800`)

- **Transport:** TCP stream, UTF-8 encoded **JSON Lines** (`\n`-delimited).
- **Framing & bounds:** Each message is one compact JSON object terminated by `\n`. Maximum encoded line length is **`4096` bytes** (including `\n`). Lines exceeding `4096` bytes, invalid UTF-8, invalid JSON, or JSON without a string `"type"` field MUST be rejected with `ERROR` and socket closure.
- **Forward compatibility:** Receivers MUST reject unknown `"type"` values, but MUST ignore unrecognized additional fields inside known message objects.
- **Heartbeat & timeout:** Both peers send `HEARTBEAT` every `2.0 s`; any connection silent for `6.0 s` MUST be closed and its listener slot reclaimed.
- **Handshake sequence:**
  1. Listener connects to Publisher TCP port (`45800`).
  2. Listener sends `HELLO`, immediately followed by `JOIN`.
  3. Publisher validates protocol version, listener capacity (`< 5`), and `udp_port` (`1..65535`), then replies with `JOIN_ACCEPT` or `JOIN_REJECT` (closing the socket on reject).

### Control Message Schemas

#### `HELLO` (Listener → Publisher)

    {"type":"HELLO","protocol_version":1,"client":"windows-listener","device_name":"DESKTOP-123"}

- `protocol_version` (int, required): must be `1`.
- `client` (string, optional): implementation identifier.
- `device_name` (string, optional): human-readable device name.

#### `JOIN` (Listener → Publisher)

    {"type":"JOIN","client_id":"550e8400-e29b-41d4-a716-446655440000","udp_port":51234}

- `client_id` (string, required): non-empty unique session/client UUID.
- `udp_port` (int, required): locally bound UDP port (`1..65535`) on which the Listener receives media datagrams.

#### `JOIN_ACCEPT` (Publisher → Listener)

    {"type":"JOIN_ACCEPT","protocol_version":1,"stream_id":"00112233-4455-6677-8899-aabbccddeeff","publisher_name":"Pixel 7","udp_port":51234,"audio":{"sample_rate":48000,"channels":2,"sample_width":2,"frame_ms":5,"payload_bytes":960}}

- `protocol_version` (int, required): must be `1`.
- `stream_id` (string, required): UUID identifying the active broadcast session.
- `publisher_name` (string, optional): human-readable source device name.
- `udp_port` (int, required): echoed Listener UDP port.
- `audio` (object, required): fixed stream parameters (`sample_rate=48000`, `channels=2`, `sample_width=2`, `frame_ms=5`, `payload_bytes=960`).

#### `JOIN_REJECT` (Publisher → Listener)

    {"type":"JOIN_REJECT","protocol_version":1,"code":"listener_limit","message":"Maximum 5 listeners reached"}

- `protocol_version` (int, required): must be `1`.
- `code` (string, required): machine-readable rejection reason (e.g., `listener_limit`, `unsupported_version`).
- `message` (string, required): human-readable explanation.

#### `HEARTBEAT` (Bidirectional, every `2.0 s`)

    {"type":"HEARTBEAT","counter":1}

- `counter` (int, required): monotonically increasing non-negative integer (`>= 0`).

#### `LEAVE` (Listener → Publisher)

    {"type":"LEAVE"}

Sent on graceful Listener disconnect so the Publisher immediately frees the listener slot.

#### `STREAM_STOP` (Publisher → Listener)

    {"type":"STREAM_STOP","reason":"publisher_stopped"}
    {"type":"STREAM_STOP","reason":"publisher_kicked"}

- `reason` (string, optional): human- or machine-readable stop reason. Standard values: `"publisher_stopped"` (publisher is shutting down normally; listener may auto-reconnect if enabled) or `"publisher_kicked"` (publisher explicitly disconnected/kicked the listener; listener MUST NOT auto-reconnect).

#### `ERROR` (Bidirectional)

    {"type":"ERROR","code":"unsupported_version","message":"Expected protocol_version 1"}

- `code` (string, required): machine-readable protocol error code.
- `message` (string, required): human-readable description.

---

## 3. Binary UDP Media Plane

Publishers transmit UDP datagrams to `(tcp_peer_ip, udp_port)` for each registered Listener.

### Packet Layout (`34`-Byte Big-Endian Header + PCM Payload)

| Offset | Size | Type | Field | Description |
|---:|---:|---|---|---|
| `0` | `2` | `bytes` | `magic` | ASCII `"AH"` (`0x41, 0x48`) |
| `2` | `1` | `uint8` | `protocol_version` | Must be `1` (`0x01`) |
| `3` | `1` | `uint8` | `flags` | Reserved bitfield; must be `0` (`0x00`) |
| `4` | `16` | `uuid128` | `stream_id` | 128-bit UUID matching `JOIN_ACCEPT.stream_id` |
| `20` | `4` | `uint32` | `sequence` | Packet counter (`0 .. 2^32 - 1`), wraps modulo `2^32` |
| `24` | `8` | `uint64` | `timestamp_samples` | Cumulative per-channel sample offset (`0 .. 2^64 - 1`) |
| `32` | `2` | `uint16` | `payload_length` | PCM payload byte count (`1 .. 960`, divisible by `4`; `960` for `5 ms`) |
| `34` | `N` | `bytes` | `payload` | Interleaved stereo `s16le` PCM (`N == payload_length`) |

Datagrams failing magic, version, flags, payload length (`1..960`, multiple of `4`), or exact total byte length (`34 + payload_length`) MUST be discarded silently.

---

## 4. Ping-Pong LAN Discovery (UDP Port `45801`)

- **Transport:** Single UTF-8 JSON object per UDP datagram (no trailing `\n`), maximum **`1024` bytes**.
- **Publisher socket:** Binds `0.0.0.0:45801` while broadcasting.
- **Listener socket:** Binds ephemeral `0.0.0.0:0` per discovery scan.

#### `DISCOVER` (Listener → Broadcast `255.255.255.255:45801`)

    {"type":"DISCOVER","protocol_version":1,"nonce":"a1b2c3d4"}

- `protocol_version` (int, required): must be `1`.
- `nonce` (string, required): random ASCII token (`1..64` printable non-whitespace characters).

#### `ANNOUNCE` (Publisher → Unicast `(sender_ip, sender_port)`)

    {"type":"ANNOUNCE","protocol_version":1,"nonce":"a1b2c3d4","stream_id":"00112233-4455-6677-8899-aabbccddeeff","publisher_name":"DESKTOP-123","platform":"windows","tcp_port":45800,"listeners":1,"max_listeners":5}

- The Listener derives the Publisher's IP address from the UDP packet source address (`sender_ip`) and connects to `(sender_ip, tcp_port)`.
- Listeners MUST ignore `ANNOUNCE` messages whose `nonce` does not match the active discovery request or whose `protocol_version != 1`.

#### `BYE` (Publisher → Broadcast `255.255.255.255:45801`)

Optional one-shot broadcast sent when a Publisher stops broadcasting so open Listener screens remove the entry immediately:

    {"type":"BYE","protocol_version":1,"stream_id":"00112233-4455-6677-8899-aabbccddeeff"}

---

## 5. State Machines

- **Publisher states:** `IDLE` → `STARTING` → `PUBLISHING` → `STOPPING` → `IDLE` (or `ERROR`).
- **Listener states:** `DISCONNECTED` → `CONNECTING` → `CONNECTED` → `PLAYING` → `DISCONNECTED` (or `ERROR`; when auto-reconnect is enabled, `ERROR` / unexpected `DISCONNECTED` transitions back to `CONNECTING` with backoff).