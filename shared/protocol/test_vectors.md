# AudioHub Protocol v1.0 — Test Vectors

Cross-platform reference vectors for `windows/` (`pytest`) and `android/` (`JUnit`).

---

## 1. TCP Control Channel Vectors (UTF-8 JSON Lines)

All lines terminate with `\n` (`0x0A`) and MUST be `<= 4096` bytes.

    {"type":"HELLO","protocol_version":1,"client":"windows-listener","device_name":"DESKTOP-TEST"}
    {"type":"JOIN","client_id":"550e8400-e29b-41d4-a716-446655440000","udp_port":51234}
    {"type":"JOIN_ACCEPT","protocol_version":1,"stream_id":"00112233-4455-6677-8899-aabbccddeeff","publisher_name":"Pixel 7","udp_port":51234,"audio":{"sample_rate":48000,"channels":2,"sample_width":2,"frame_ms":5,"payload_bytes":960}}
    {"type":"JOIN_REJECT","protocol_version":1,"code":"listener_limit","message":"Maximum 5 listeners reached"}
    {"type":"HEARTBEAT","counter":1}
    {"type":"LEAVE"}
    {"type":"STREAM_STOP","reason":"publisher_stopped"}
    {"type":"STREAM_STOP","reason":"publisher_kicked"}
    {"type":"ERROR","code":"unsupported_version","message":"Expected protocol_version 1"}

### Invalid TCP Control Inputs (Must Raise Protocol Error)

- Line length `4097` bytes (exceeds `MAX_CONTROL_LINE = 4096`).
- Invalid UTF-8 bytes: `0xff 0xfe 0x0a`.
- Non-JSON text: `not-json\n`.
- Valid JSON without string `"type"`: `{"protocol_version":1}\n` or `[1,2,3]\n`.
- Unsupported `protocol_version` (e.g., `2` or `true`) in `HELLO`, `JOIN_ACCEPT`, or `JOIN_REJECT`.

---

## 2. UDP Ping-Pong Discovery Vectors (Port `45801`)

    {"type":"DISCOVER","protocol_version":1,"nonce":"a1b2c3d4"}
    {"type":"ANNOUNCE","protocol_version":1,"nonce":"a1b2c3d4","stream_id":"00112233-4455-6677-8899-aabbccddeeff","publisher_name":"DESKTOP-TEST","platform":"windows","tcp_port":45800,"listeners":1,"max_listeners":5}
    {"type":"BYE","protocol_version":1,"stream_id":"00112233-4455-6677-8899-aabbccddeeff"}

### Invalid Discovery Inputs (Must Be Ignored / Rejected)

- Datagram larger than `1024` bytes.
- Missing or empty `nonce` in `DISCOVER` or `ANNOUNCE`.
- `protocol_version != 1`.
- `tcp_port` outside `1..65535` in `ANNOUNCE`.

---

## 3. Binary UDP Media Header Vector (`34` Bytes)

### Input Parameters

- `magic`: `AH` (`0x41, 0x48`)
- `protocol_version`: `1` (`0x01`)
- `flags`: `0` (`0x00`)
- `stream_id`: `00112233-4455-6677-8899-aabbccddeeff`
- `sequence`: `7` (`0x00000007`)
- `timestamp_samples`: `1680` (`7 * 240 = 0x0000000000000690`)
- `payload_length`: `960` (`0x03C0`)

### Exact `34`-Byte Header Hex

    4148010000112233445566778899aabbccddeeff00000007000000000000069003c0

### Invalid UDP Media Datagrams (Must Be Rejected)

- Datagram shorter than `34` bytes.
- Byte `0..1 != 0x4148` (bad magic).
- Byte `2 != 0x01` (unsupported version).
- Byte `3 != 0x00` (non-zero reserved flags).
- `payload_length == 0`, `payload_length > 960`, or `payload_length % 4 != 0` (unaligned stereo sample).
- Total datagram length `!= 34 + payload_length` (truncated or trailing bytes).