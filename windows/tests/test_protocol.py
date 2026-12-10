"""Unit tests for the AudioHub v1.0 wire protocol and LAN discovery codec."""

from __future__ import annotations

import json
import uuid

import pytest

from audio_hub.protocol import (
    AUDIO_FORMAT,
    CHANNELS,
    DEFAULT_CONTROL_PORT,
    DISCOVERY_PORT,
    FRAME_MS,
    HEADER_SIZE,
    MAGIC,
    MAX_CONTROL_LINE,
    MAX_DISCOVERY_DATAGRAM,
    MAX_LISTENERS,
    MAX_UINT32,
    MAX_UINT64,
    PAYLOAD_BYTES,
    PROTOCOL_VERSION,
    SAMPLES_PER_FRAME,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    ControlProtocolError,
    DiscoveryProtocolError,
    MediaPacket,
    ProtocolError,
    decode_control,
    decode_discovery,
    encode_control,
    encode_discovery,
    generate_nonce,
    make_announce,
    make_bye,
    make_discover,
    make_error,
    make_heartbeat,
    make_hello,
    make_join,
    make_join_accept,
    make_join_reject,
    make_leave,
    make_stream_stop,
    unpack_media_header,
)

TEST_STREAM_UUID = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff")
TEST_CLIENT_UUID = uuid.UUID("550e8400-e29b-41d4-a716-446655440000")

# Exact 34-byte header vector from shared/protocol/test_vectors.md
REFERENCE_HEADER_HEX = (
    "4148010000112233445566778899aabbccddeeff00000007000000000000069003c0"
)


def test_protocol_constants_match_spec() -> None:
    assert MAGIC == b"AH"
    assert PROTOCOL_VERSION == 1
    assert HEADER_SIZE == 34
    assert SAMPLE_RATE == 48_000
    assert CHANNELS == 2
    assert SAMPLE_WIDTH == 2
    assert FRAME_MS == 5
    assert SAMPLES_PER_FRAME == 240
    assert PAYLOAD_BYTES == 960
    assert DEFAULT_CONTROL_PORT == 45800
    assert DISCOVERY_PORT == 45801
    assert MAX_CONTROL_LINE == 4096
    assert MAX_DISCOVERY_DATAGRAM == 1024
    assert MAX_LISTENERS == 5
    assert AUDIO_FORMAT == {
        "sample_rate": 48_000,
        "channels": 2,
        "sample_width": 2,
        "frame_ms": 5,
        "payload_bytes": 960,
    }


def test_media_packet_matches_reference_test_vector() -> None:
    payload = bytes(range(256)) * 3 + bytes(range(192))
    assert len(payload) == PAYLOAD_BYTES

    packet = MediaPacket(
        stream_id=TEST_STREAM_UUID,
        sequence=7,
        timestamp_samples=1680,
        payload=payload,
    )
    encoded = packet.encode()

    assert len(encoded) == HEADER_SIZE + PAYLOAD_BYTES
    assert encoded[:HEADER_SIZE].hex() == REFERENCE_HEADER_HEX
    assert encoded[HEADER_SIZE:] == payload

    decoded = MediaPacket.decode(encoded)
    assert decoded == packet
    assert decoded.stream_id == TEST_STREAM_UUID.bytes
    assert decoded.stream_uuid == TEST_STREAM_UUID
    assert decoded.sequence == 7
    assert decoded.timestamp_samples == 1680
    assert decoded.payload == payload


def test_media_packet_boundary_values_and_fast_unpack() -> None:
    payload = b"\x01\x02\x03\x04"  # Single stereo s16le sample (4 bytes)
    packet = MediaPacket(
        stream_id=TEST_STREAM_UUID.bytes,
        sequence=MAX_UINT32,
        timestamp_samples=MAX_UINT64,
        payload=payload,
    )
    datagram = packet.encode()

    stream_id, sequence, timestamp_samples, payload_view = unpack_media_header(datagram)
    assert stream_id == TEST_STREAM_UUID.bytes
    assert sequence == MAX_UINT32
    assert timestamp_samples == MAX_UINT64
    assert isinstance(payload_view, memoryview)
    assert bytes(payload_view) == payload


@pytest.mark.parametrize(
    "kwargs",
    [
        {"stream_id": b"short", "sequence": 0, "timestamp_samples": 0, "payload": b"\x00" * 4},
        {"stream_id": TEST_STREAM_UUID, "sequence": -1, "timestamp_samples": 0, "payload": b"\x00" * 4},
        {"stream_id": TEST_STREAM_UUID, "sequence": MAX_UINT32 + 1, "timestamp_samples": 0, "payload": b"\x00" * 4},
        {"stream_id": TEST_STREAM_UUID, "sequence": True, "timestamp_samples": 0, "payload": b"\x00" * 4},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": -1, "payload": b"\x00" * 4},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": MAX_UINT64 + 1, "payload": b"\x00" * 4},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": False, "payload": b"\x00" * 4},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": 0, "payload": b""},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": 0, "payload": b"\x00" * 3},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": 0, "payload": b"\x00" * (PAYLOAD_BYTES + 4)},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": 0, "payload": b"\x00" * 4, "protocol_version": 2},
        {"stream_id": TEST_STREAM_UUID, "sequence": 0, "timestamp_samples": 0, "payload": b"\x00" * 4, "flags": 1},
    ],
)
def test_media_packet_construction_rejects_invalid_fields(kwargs: dict) -> None:
    with pytest.raises(ProtocolError):
        MediaPacket(**kwargs)


def test_media_packet_decode_rejects_malformed_datagrams() -> None:
    valid = MediaPacket(
        stream_id=TEST_STREAM_UUID,
        sequence=1,
        timestamp_samples=240,
        payload=b"\x00" * 8,
    ).encode()

    # Shorter than 34 bytes
    with pytest.raises(ProtocolError):
        MediaPacket.decode(valid[:33])

    # Bad magic
    with pytest.raises(ProtocolError):
        MediaPacket.decode(b"XX" + valid[2:])

    # Unsupported version
    with pytest.raises(ProtocolError):
        MediaPacket.decode(valid[:2] + b"\x02" + valid[3:])

    # Non-zero reserved flags
    with pytest.raises(ProtocolError):
        MediaPacket.decode(valid[:3] + b"\x01" + valid[4:])

    # Truncated payload
    with pytest.raises(ProtocolError):
        MediaPacket.decode(valid[:-4])

    # Trailing extra bytes
    with pytest.raises(ProtocolError):
        MediaPacket.decode(valid + b"\x00\x00\x00\x00")

    # Payload length not divisible by 4 (unaligned stereo sample)
    unaligned_header = bytes.fromhex(REFERENCE_HEADER_HEX[:-4] + "0005")
    with pytest.raises(ProtocolError):
        MediaPacket.decode(unaligned_header + b"\x00" * 5)


def test_control_messages_round_trip_and_normalization() -> None:
    messages = [
        make_hello(client="windows-listener", device_name="DESKTOP-TEST"),
        make_join(client_id=TEST_CLIENT_UUID, udp_port=51234),
        make_join_accept(
            stream_id=TEST_STREAM_UUID,
            udp_port=51234,
            publisher_name="Pixel 7",
        ),
        make_join_reject(code="listener_limit", message="Maximum 5 listeners reached"),
        make_heartbeat(counter=0),
        make_heartbeat(counter=42),
        make_leave(),
        make_stream_stop(reason="publisher_stopped"),
        make_error(code="unsupported_version", message="Expected protocol_version 1"),
    ]

    for msg in messages:
        wire = encode_control(msg)
        assert wire.endswith(b"\n")
        assert len(wire) <= MAX_CONTROL_LINE
        decoded = decode_control(wire)
        for key, value in msg.items():
            assert decoded[key] == value

    # Optional fields normalize to None when omitted on the wire
    hello_min = decode_control(b'{"type":"HELLO","protocol_version":1}\n')
    assert hello_min["client"] is None
    assert hello_min["device_name"] is None

    accept_min = decode_control(
        encode_control(make_join_accept(stream_id=TEST_STREAM_UUID, udp_port=51234))
    )
    assert accept_min["publisher_name"] is None

    stop_min = decode_control(b'{"type":"STREAM_STOP"}\n')
    assert stop_min["reason"] is None


def test_control_decode_preserves_unknown_fields_for_forward_compatibility() -> None:
    raw = (
        b'{"type":"JOIN","client_id":"550e8400-e29b-41d4-a716-446655440000",'
        b'"udp_port":51234,"pin":"1234"}\n'
    )
    decoded = decode_control(raw)
    assert decoded["udp_port"] == 51234
    assert decoded["pin"] == "1234"


def test_control_decode_rejects_invalid_inputs() -> None:
    # Exceeds MAX_CONTROL_LINE (4096 bytes)
    oversized = b'{"type":"ERROR","code":"x","message":"' + (b"a" * 4060) + b'"}\n'
    assert len(oversized) > MAX_CONTROL_LINE
    with pytest.raises(ControlProtocolError) as exc_info:
        decode_control(oversized)
    assert exc_info.value.code == "line_too_long"

    # Invalid UTF-8
    with pytest.raises(ControlProtocolError) as exc_info:
        decode_control(b"\xff\xfe\n")
    assert exc_info.value.code == "invalid_utf8"

    # Non-JSON
    with pytest.raises(ControlProtocolError) as exc_info:
        decode_control(b"not-json\n")
    assert exc_info.value.code == "invalid_json"

    # Non-standard JSON NaN constant
    with pytest.raises(ControlProtocolError):
        decode_control(b'{"type":"HEARTBEAT","counter":NaN}\n')

    # Concatenated lines with embedded newline
    with pytest.raises(ControlProtocolError):
        decode_control(b'{"type":"LEAVE"}\n{"type":"LEAVE"}\n')

    # Missing or non-string type
    with pytest.raises(ControlProtocolError):
        decode_control(b'{"protocol_version":1}\n')
    with pytest.raises(ControlProtocolError):
        decode_control(b"[1,2,3]\n")

    # Unsupported protocol_version in HELLO / JOIN_ACCEPT / JOIN_REJECT
    with pytest.raises(ControlProtocolError) as exc_info:
        decode_control(b'{"type":"HELLO","protocol_version":2}\n')
    assert exc_info.value.code == "unsupported_version"

    with pytest.raises(ControlProtocolError) as exc_info:
        decode_control(b'{"type":"HELLO","protocol_version":true}\n')
    assert exc_info.value.code == "unsupported_version"

    # Boolean passed for integer udp_port
    with pytest.raises(ControlProtocolError):
        decode_control(
            b'{"type":"JOIN","client_id":"550e8400-e29b-41d4-a716-446655440000","udp_port":true}\n'
        )

    # Incompatible audio format in JOIN_ACCEPT
    bad_accept = make_join_accept(stream_id=TEST_STREAM_UUID, udp_port=51234)
    bad_accept["audio"] = dict(AUDIO_FORMAT, sample_rate=44_100)
    raw_bad_accept = (json.dumps(bad_accept) + "\n").encode("utf-8")
    with pytest.raises(ControlProtocolError):
        decode_control(raw_bad_accept)


def test_discovery_messages_round_trip() -> None:
    nonce = generate_nonce()
    assert len(nonce) == 16

    discover = make_discover(nonce=nonce)
    announce = make_announce(
        nonce=nonce,
        stream_id=TEST_STREAM_UUID,
        publisher_name="DESKTOP-TEST",
        platform="windows",
        tcp_port=45800,
        listeners=1,
        max_listeners=5,
    )
    bye = make_bye(stream_id=TEST_STREAM_UUID)

    for msg in (discover, announce, bye):
        datagram = encode_discovery(msg)
        assert not datagram.endswith(b"\n")
        assert len(datagram) <= MAX_DISCOVERY_DATAGRAM
        assert decode_discovery(datagram) == msg


def test_discovery_rejects_invalid_datagrams() -> None:
    # Oversized datagram (> 1024 bytes)
    oversized = b'{"type":"DISCOVER","protocol_version":1,"nonce":"' + (b"a" * 1000) + b'"}'
    assert len(oversized) > MAX_DISCOVERY_DATAGRAM
    with pytest.raises(DiscoveryProtocolError):
        decode_discovery(oversized)

    # Trailing newline is forbidden on UDP discovery datagrams
    with pytest.raises(DiscoveryProtocolError):
        decode_discovery(b'{"type":"DISCOVER","protocol_version":1,"nonce":"abc"}\n')

    # Empty or whitespace nonce
    with pytest.raises(DiscoveryProtocolError):
        decode_discovery(b'{"type":"DISCOVER","protocol_version":1,"nonce":""}')
    with pytest.raises(DiscoveryProtocolError):
        decode_discovery(b'{"type":"DISCOVER","protocol_version":1,"nonce":"ab cd"}')

    # Wrong protocol_version
    with pytest.raises(DiscoveryProtocolError):
        decode_discovery(b'{"type":"DISCOVER","protocol_version":2,"nonce":"abc"}')

    # Invalid tcp_port or listeners > max_listeners
    with pytest.raises(DiscoveryProtocolError):
        make_announce(
            nonce="abc",
            stream_id=TEST_STREAM_UUID,
            publisher_name="PC",
            platform="windows",
            tcp_port=0,
        )
    with pytest.raises(DiscoveryProtocolError):
        make_announce(
            nonce="abc",
            stream_id=TEST_STREAM_UUID,
            publisher_name="PC",
            platform="windows",
            listeners=6,
            max_listeners=5,
        )