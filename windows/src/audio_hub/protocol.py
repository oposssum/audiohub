"""Binary media packet, TCP JSON Lines control, and UDP discovery codecs for AudioHub v1.0."""

from __future__ import annotations

import json
import secrets
import struct
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# Fixed wire audio format (shared/protocol/protocol_spec.md)
SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2
BYTES_PER_SAMPLE = CHANNELS * SAMPLE_WIDTH
FRAME_MS = 5
SAMPLES_PER_FRAME = 240
PAYLOAD_BYTES = 960

AUDIO_FORMAT: dict[str, int] = {
    "sample_rate": SAMPLE_RATE,
    "channels": CHANNELS,
    "sample_width": SAMPLE_WIDTH,
    "frame_ms": FRAME_MS,
    "payload_bytes": PAYLOAD_BYTES,
}

# Binary UDP media packet framing
MAGIC = b"AH"
PROTOCOL_VERSION = 1
DEFAULT_FLAGS = 0
HEADER_SIZE = 34
HEADER_STRUCT = struct.Struct(">2sBB16sIQH")
MAX_UINT32 = 0xFFFFFFFF
MAX_UINT64 = 0xFFFFFFFFFFFFFFFF

# Network ports, limits, and timing
DEFAULT_CONTROL_PORT = 45800
DISCOVERY_PORT = 45801
MAX_CONTROL_LINE = 4096
MAX_DISCOVERY_DATAGRAM = 1024
MAX_LISTENERS = 5
HEARTBEAT_INTERVAL_SEC = 2.0
CONNECTION_TIMEOUT_SEC = 6.0

# String validation bounds
MAX_SHORT_TEXT_LEN = 128
MAX_MESSAGE_TEXT_LEN = 512
MAX_NONCE_LEN = 64


class ProtocolError(ValueError):
    """Base exception raised when wire data violates the AudioHub protocol."""


class ControlProtocolError(ProtocolError):
    """Exception raised for malformed or unsupported TCP control messages."""

    def __init__(self, message: str, *, code: str = "invalid_message") -> None:
        super().__init__(message)
        self.code = code


class DiscoveryProtocolError(ProtocolError):
    """Exception raised for malformed or unsupported UDP discovery datagrams."""


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _reject_json_constant(constant: str) -> None:
    raise ProtocolError(f"Unsupported non-standard JSON constant: {constant}")


def _loads_strict_json_object(
    text: str,
    *,
    error_cls: type[ProtocolError],
    json_code: str = "invalid_json",
) -> dict[str, Any]:
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except ProtocolError as exc:
        if error_cls is ControlProtocolError:
            raise ControlProtocolError(str(exc), code=json_code) from exc
        raise error_cls(str(exc)) from exc
    except json.JSONDecodeError as exc:
        if error_cls is ControlProtocolError:
            raise ControlProtocolError(f"Invalid JSON payload: {exc.msg}", code=json_code) from exc
        raise error_cls(f"Invalid JSON payload: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        if error_cls is ControlProtocolError:
            raise ControlProtocolError("JSON message must be an object", code="invalid_message")
        raise error_cls("JSON message must be an object")

    return parsed


def _validate_clean_string(
    value: Any,
    field_name: str,
    *,
    max_len: int,
    allow_empty: bool = False,
    disallow_whitespace: bool = False,
    ascii_only: bool = False,
    error_cls: type[ProtocolError],
) -> str:
    if not isinstance(value, str):
        raise error_cls(f"Field '{field_name}' must be a string")
    if not allow_empty and len(value) == 0:
        raise error_cls(f"Field '{field_name}' must not be empty")
    if len(value) > max_len:
        raise error_cls(f"Field '{field_name}' exceeds maximum length of {max_len}")
    if ascii_only and not value.isascii():
        raise error_cls(f"Field '{field_name}' must contain only ASCII characters")
    for ch in value:
        codepoint = ord(ch)
        if codepoint < 0x20 or codepoint == 0x7F:
            raise error_cls(f"Field '{field_name}' must not contain control characters")
        if disallow_whitespace and ch.isspace():
            raise error_cls(f"Field '{field_name}' must not contain whitespace")
    return value


def _validate_int_range(
    value: Any,
    field_name: str,
    *,
    min_value: int,
    max_value: int,
    error_cls: type[ProtocolError],
    code: str = "invalid_message",
) -> int:
    if not _is_strict_int(value):
        msg = f"Field '{field_name}' must be an integer"
        if error_cls is ControlProtocolError:
            raise ControlProtocolError(msg, code=code)
        raise error_cls(msg)
    if value < min_value or value > max_value:
        msg = f"Field '{field_name}' must be between {min_value} and {max_value}"
        if error_cls is ControlProtocolError:
            raise ControlProtocolError(msg, code=code)
        raise error_cls(msg)
    return value


def _validate_uuid_string(
    value: Any,
    field_name: str,
    *,
    error_cls: type[ProtocolError],
) -> str:
    text = _validate_clean_string(
        value,
        field_name,
        max_len=64,
        allow_empty=False,
        disallow_whitespace=True,
        ascii_only=True,
        error_cls=error_cls,
    )
    try:
        uuid.UUID(text)
    except ValueError as exc:
        raise error_cls(f"Field '{field_name}' must be a valid UUID string") from exc
    return text


def _normalize_uuid_string(value: str | uuid.UUID, field_name: str) -> str:
    if isinstance(value, uuid.UUID):
        return str(value)
    return _validate_uuid_string(value, field_name, error_cls=ProtocolError)


def _normalize_stream_id_bytes(value: bytes | bytearray | memoryview | uuid.UUID) -> bytes:
    if isinstance(value, uuid.UUID):
        return value.bytes
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) != 16:
            raise ProtocolError("stream_id must be exactly 16 bytes")
        return raw
    raise ProtocolError("stream_id must be a 16-byte bytes object or UUID")


@dataclass(frozen=True, slots=True)
class MediaPacket:
    """Binary UDP media frame carrying 48 kHz stereo s16le PCM data."""

    stream_id: bytes
    sequence: int
    timestamp_samples: int
    payload: bytes
    protocol_version: int = field(default=PROTOCOL_VERSION, kw_only=True)
    flags: int = field(default=DEFAULT_FLAGS, kw_only=True)

    def __post_init__(self) -> None:
        normalized_stream_id = _normalize_stream_id_bytes(self.stream_id)
        object.__setattr__(self, "stream_id", normalized_stream_id)

        if not _is_strict_int(self.protocol_version) or self.protocol_version != PROTOCOL_VERSION:
            raise ProtocolError(f"Unsupported media protocol version: {self.protocol_version}")

        if not _is_strict_int(self.flags) or self.flags != DEFAULT_FLAGS:
            raise ProtocolError(f"Unsupported non-zero media flags: {self.flags}")

        _validate_int_range(
            self.sequence,
            "sequence",
            min_value=0,
            max_value=MAX_UINT32,
            error_cls=ProtocolError,
        )
        _validate_int_range(
            self.timestamp_samples,
            "timestamp_samples",
            min_value=0,
            max_value=MAX_UINT64,
            error_cls=ProtocolError,
        )

        if not isinstance(self.payload, (bytes, bytearray, memoryview)):
            raise ProtocolError("payload must be bytes-like")
        raw_payload = bytes(self.payload)
        if len(raw_payload) < 1 or len(raw_payload) > PAYLOAD_BYTES:
            raise ProtocolError(
                f"payload length must be between 1 and {PAYLOAD_BYTES} bytes, got {len(raw_payload)}"
            )
        if len(raw_payload) % BYTES_PER_SAMPLE != 0:
            raise ProtocolError(
                f"payload length must be divisible by {BYTES_PER_SAMPLE} bytes, got {len(raw_payload)}"
            )
        object.__setattr__(self, "payload", raw_payload)

    @property
    def stream_uuid(self) -> uuid.UUID:
        """Return stream_id as a standard uuid.UUID instance."""
        return uuid.UUID(bytes=self.stream_id)

    def encode_header(self) -> bytes:
        """Serialize the 34-byte big-endian media header."""
        return HEADER_STRUCT.pack(
            MAGIC,
            self.protocol_version,
            self.flags,
            self.stream_id,
            self.sequence,
            self.timestamp_samples,
            len(self.payload),
        )

    def encode(self) -> bytes:
        """Serialize the complete UDP media datagram (header + PCM payload)."""
        return self.encode_header() + self.payload

    @classmethod
    def decode(cls, datagram: bytes | bytearray | memoryview) -> MediaPacket:
        """Parse and validate a binary UDP media datagram into a MediaPacket."""
        stream_id, sequence, timestamp_samples, payload_view = unpack_media_header(datagram)
        return cls(
            stream_id=stream_id,
            sequence=sequence,
            timestamp_samples=timestamp_samples,
            payload=bytes(payload_view),
        )


def unpack_media_header(
    datagram: bytes | bytearray | memoryview,
) -> tuple[bytes, int, int, memoryview]:
    """Validate and unpack a UDP media datagram without copying its PCM payload."""
    view = memoryview(datagram)
    if len(view) < HEADER_SIZE:
        raise ProtocolError(f"Media datagram shorter than {HEADER_SIZE}-byte header")

    magic, version, flags, stream_id, sequence, timestamp_samples, payload_length = (
        HEADER_STRUCT.unpack_from(view, 0)
    )

    if magic != MAGIC:
        raise ProtocolError(f"Invalid media packet magic: {magic!r}")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"Unsupported media protocol version: {version}")
    if flags != DEFAULT_FLAGS:
        raise ProtocolError(f"Unsupported non-zero media flags: {flags}")
    if payload_length < 1 or payload_length > PAYLOAD_BYTES:
        raise ProtocolError(f"Invalid media payload length: {payload_length}")
    if payload_length % BYTES_PER_SAMPLE != 0:
        raise ProtocolError(f"Unaligned media payload length: {payload_length}")

    expected_total = HEADER_SIZE + payload_length
    if len(view) != expected_total:
        raise ProtocolError(
            f"Media datagram length mismatch: expected {expected_total} bytes, got {len(view)}"
        )

    return stream_id, sequence, timestamp_samples, view[HEADER_SIZE:]


def _validate_control_version(obj: Mapping[str, Any]) -> None:
    if "protocol_version" not in obj:
        raise ControlProtocolError(
            "Missing required 'protocol_version' field",
            code="unsupported_version",
        )
    _validate_int_range(
        obj["protocol_version"],
        "protocol_version",
        min_value=PROTOCOL_VERSION,
        max_value=PROTOCOL_VERSION,
        error_cls=ControlProtocolError,
        code="unsupported_version",
    )


def _validate_audio_descriptor(audio: Any) -> dict[str, int]:
    if not isinstance(audio, Mapping):
        raise ControlProtocolError("Field 'audio' must be a JSON object")
    validated: dict[str, int] = {}
    for key, expected in AUDIO_FORMAT.items():
        if key not in audio:
            raise ControlProtocolError(f"Missing required 'audio.{key}' field")
        actual = _validate_int_range(
            audio[key],
            f"audio.{key}",
            min_value=1,
            max_value=1_000_000,
            error_cls=ControlProtocolError,
        )
        if actual != expected:
            raise ControlProtocolError(
                f"Unsupported 'audio.{key}' value: expected {expected}, got {actual}"
            )
        validated[key] = actual
    return validated


def _validate_control_message(obj: Mapping[str, Any]) -> dict[str, Any]:
    msg_type = obj.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        raise ControlProtocolError("Control message must contain a non-empty string 'type'")

    normalized = dict(obj)

    if msg_type == "HELLO":
        _validate_control_version(obj)
        client = obj.get("client")
        if client is not None:
            _validate_clean_string(
                client,
                "client",
                max_len=MAX_SHORT_TEXT_LEN,
                allow_empty=False,
                error_cls=ControlProtocolError,
            )
        normalized.setdefault("client", None)

        device_name = obj.get("device_name")
        if device_name is not None:
            _validate_clean_string(
                device_name,
                "device_name",
                max_len=MAX_SHORT_TEXT_LEN,
                allow_empty=False,
                error_cls=ControlProtocolError,
            )
        normalized.setdefault("device_name", None)
        return normalized

    if msg_type == "JOIN":
        if "client_id" not in obj:
            raise ControlProtocolError("Missing required 'client_id' field")
        _validate_uuid_string(obj["client_id"], "client_id", error_cls=ControlProtocolError)
        if "udp_port" not in obj:
            raise ControlProtocolError("Missing required 'udp_port' field")
        _validate_int_range(
            obj["udp_port"],
            "udp_port",
            min_value=1,
            max_value=65535,
            error_cls=ControlProtocolError,
        )
        return normalized

    if msg_type == "JOIN_ACCEPT":
        _validate_control_version(obj)
        if "stream_id" not in obj:
            raise ControlProtocolError("Missing required 'stream_id' field")
        _validate_uuid_string(obj["stream_id"], "stream_id", error_cls=ControlProtocolError)
        if "udp_port" not in obj:
            raise ControlProtocolError("Missing required 'udp_port' field")
        _validate_int_range(
            obj["udp_port"],
            "udp_port",
            min_value=1,
            max_value=65535,
            error_cls=ControlProtocolError,
        )
        if "audio" not in obj:
            raise ControlProtocolError("Missing required 'audio' field")
        normalized["audio"] = _validate_audio_descriptor(obj["audio"])

        publisher_name = obj.get("publisher_name")
        if publisher_name is not None:
            _validate_clean_string(
                publisher_name,
                "publisher_name",
                max_len=MAX_SHORT_TEXT_LEN,
                allow_empty=False,
                error_cls=ControlProtocolError,
            )
        normalized.setdefault("publisher_name", None)
        return normalized

    if msg_type == "JOIN_REJECT":
        _validate_control_version(obj)
        _validate_clean_string(
            obj.get("code"),
            "code",
            max_len=MAX_SHORT_TEXT_LEN,
            allow_empty=False,
            error_cls=ControlProtocolError,
        )
        _validate_clean_string(
            obj.get("message"),
            "message",
            max_len=MAX_MESSAGE_TEXT_LEN,
            allow_empty=False,
            error_cls=ControlProtocolError,
        )
        return normalized

    if msg_type == "HEARTBEAT":
        if "counter" not in obj:
            raise ControlProtocolError("Missing required 'counter' field")
        _validate_int_range(
            obj["counter"],
            "counter",
            min_value=0,
            max_value=MAX_UINT64,
            error_cls=ControlProtocolError,
        )
        return normalized

    if msg_type == "LEAVE":
        return normalized

    if msg_type == "STREAM_STOP":
        reason = obj.get("reason")
        if reason is not None:
            _validate_clean_string(
                reason,
                "reason",
                max_len=MAX_SHORT_TEXT_LEN,
                allow_empty=False,
                error_cls=ControlProtocolError,
            )
        normalized.setdefault("reason", None)
        return normalized

    if msg_type == "ERROR":
        _validate_clean_string(
            obj.get("code"),
            "code",
            max_len=MAX_SHORT_TEXT_LEN,
            allow_empty=False,
            error_cls=ControlProtocolError,
        )
        _validate_clean_string(
            obj.get("message"),
            "message",
            max_len=MAX_MESSAGE_TEXT_LEN,
            allow_empty=False,
            error_cls=ControlProtocolError,
        )
        return normalized

    raise ControlProtocolError(f"Unsupported control message type: {msg_type}")


def encode_control(message: Mapping[str, Any]) -> bytes:
    """Validate and serialize a TCP control message as a UTF-8 JSON Line."""
    if not isinstance(message, Mapping):
        raise ControlProtocolError("Control message must be a mapping")
    _validate_control_message(message)
    line = json.dumps(
        dict(message),
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    encoded = (line + "\n").encode("utf-8")
    if len(encoded) > MAX_CONTROL_LINE:
        raise ControlProtocolError(
            f"Encoded control line exceeds {MAX_CONTROL_LINE} bytes",
            code="line_too_long",
        )
    return encoded


def decode_control(raw_line: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Decode and validate a single UTF-8 JSON Line from the TCP control channel."""
    raw = bytes(raw_line)
    if len(raw) == 0:
        raise ControlProtocolError("Empty control line", code="invalid_message")
    if len(raw) > MAX_CONTROL_LINE:
        raise ControlProtocolError(
            f"Control line exceeds maximum length of {MAX_CONTROL_LINE} bytes",
            code="line_too_long",
        )

    if raw.endswith(b"\r\n"):
        body = raw[:-2]
    elif raw.endswith(b"\n"):
        body = raw[:-1]
    else:
        body = raw

    if b"\n" in body or b"\r" in body:
        raise ControlProtocolError(
            "Control message must not contain embedded newlines",
            code="invalid_message",
        )

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ControlProtocolError("Invalid UTF-8 in control message", code="invalid_utf8") from exc

    obj = _loads_strict_json_object(text, error_cls=ControlProtocolError)
    return _validate_control_message(obj)


def make_hello(client: str | None = None, device_name: str | None = None) -> dict[str, Any]:
    """Construct a validated HELLO control message."""
    msg: dict[str, Any] = {
        "type": "HELLO",
        "protocol_version": PROTOCOL_VERSION,
    }
    if client is not None:
        msg["client"] = client
    if device_name is not None:
        msg["device_name"] = device_name
    _validate_control_message(msg)
    return msg


def make_join(client_id: str | uuid.UUID, udp_port: int) -> dict[str, Any]:
    """Construct a validated JOIN control message."""
    msg: dict[str, Any] = {
        "type": "JOIN",
        "client_id": _normalize_uuid_string(client_id, "client_id"),
        "udp_port": udp_port,
    }
    _validate_control_message(msg)
    return msg


def make_join_accept(
    stream_id: str | uuid.UUID,
    udp_port: int,
    publisher_name: str | None = None,
) -> dict[str, Any]:
    """Construct a validated JOIN_ACCEPT control message."""
    msg: dict[str, Any] = {
        "type": "JOIN_ACCEPT",
        "protocol_version": PROTOCOL_VERSION,
        "stream_id": _normalize_uuid_string(stream_id, "stream_id"),
    }
    if publisher_name is not None:
        msg["publisher_name"] = publisher_name
    msg["udp_port"] = udp_port
    msg["audio"] = dict(AUDIO_FORMAT)
    _validate_control_message(msg)
    return msg


def make_join_reject(code: str, message: str) -> dict[str, Any]:
    """Construct a validated JOIN_REJECT control message."""
    msg: dict[str, Any] = {
        "type": "JOIN_REJECT",
        "protocol_version": PROTOCOL_VERSION,
        "code": code,
        "message": message,
    }
    _validate_control_message(msg)
    return msg


def make_heartbeat(counter: int) -> dict[str, Any]:
    """Construct a validated HEARTBEAT control message."""
    msg: dict[str, Any] = {
        "type": "HEARTBEAT",
        "counter": counter,
    }
    _validate_control_message(msg)
    return msg


def make_leave() -> dict[str, Any]:
    """Construct a validated LEAVE control message."""
    return {"type": "LEAVE"}


def make_stream_stop(reason: str | None = None) -> dict[str, Any]:
    """Construct a validated STREAM_STOP control message."""
    msg: dict[str, Any] = {"type": "STREAM_STOP"}
    if reason is not None:
        msg["reason"] = reason
    _validate_control_message(msg)
    return msg


def make_error(code: str, message: str) -> dict[str, Any]:
    """Construct a validated ERROR control message."""
    msg: dict[str, Any] = {
        "type": "ERROR",
        "code": code,
        "message": message,
    }
    _validate_control_message(msg)
    return msg


def generate_nonce(num_bytes: int = 8) -> str:
    """Generate a cryptographically random hexadecimal discovery nonce."""
    if not _is_strict_int(num_bytes) or num_bytes < 1 or num_bytes > 32:
        raise DiscoveryProtocolError("num_bytes must be between 1 and 32")
    return secrets.token_hex(num_bytes)


def _validate_discovery_version(obj: Mapping[str, Any]) -> None:
    if "protocol_version" not in obj:
        raise DiscoveryProtocolError("Missing required 'protocol_version' field")
    _validate_int_range(
        obj["protocol_version"],
        "protocol_version",
        min_value=PROTOCOL_VERSION,
        max_value=PROTOCOL_VERSION,
        error_cls=DiscoveryProtocolError,
    )


def _validate_discovery_message(obj: Mapping[str, Any]) -> dict[str, Any]:
    msg_type = obj.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        raise DiscoveryProtocolError("Discovery message must contain a non-empty string 'type'")

    _validate_discovery_version(obj)
    normalized = dict(obj)

    if msg_type == "DISCOVER":
        _validate_clean_string(
            obj.get("nonce"),
            "nonce",
            max_len=MAX_NONCE_LEN,
            allow_empty=False,
            disallow_whitespace=True,
            ascii_only=True,
            error_cls=DiscoveryProtocolError,
        )
        return normalized

    if msg_type == "ANNOUNCE":
        _validate_clean_string(
            obj.get("nonce"),
            "nonce",
            max_len=MAX_NONCE_LEN,
            allow_empty=False,
            disallow_whitespace=True,
            ascii_only=True,
            error_cls=DiscoveryProtocolError,
        )
        _validate_uuid_string(obj.get("stream_id"), "stream_id", error_cls=DiscoveryProtocolError)
        _validate_clean_string(
            obj.get("publisher_name"),
            "publisher_name",
            max_len=MAX_SHORT_TEXT_LEN,
            allow_empty=False,
            error_cls=DiscoveryProtocolError,
        )
        _validate_clean_string(
            obj.get("platform"),
            "platform",
            max_len=MAX_SHORT_TEXT_LEN,
            allow_empty=False,
            error_cls=DiscoveryProtocolError,
        )
        _validate_int_range(
            obj.get("tcp_port"),
            "tcp_port",
            min_value=1,
            max_value=65535,
            error_cls=DiscoveryProtocolError,
        )
        listeners = _validate_int_range(
            obj.get("listeners"),
            "listeners",
            min_value=0,
            max_value=MAX_LISTENERS,
            error_cls=DiscoveryProtocolError,
        )
        max_listeners = _validate_int_range(
            obj.get("max_listeners"),
            "max_listeners",
            min_value=1,
            max_value=MAX_LISTENERS,
            error_cls=DiscoveryProtocolError,
        )
        if listeners > max_listeners:
            raise DiscoveryProtocolError("Field 'listeners' must not exceed 'max_listeners'")
        return normalized

    if msg_type == "BYE":
        _validate_uuid_string(obj.get("stream_id"), "stream_id", error_cls=DiscoveryProtocolError)
        return normalized

    raise DiscoveryProtocolError(f"Unsupported discovery message type: {msg_type}")


def encode_discovery(message: Mapping[str, Any]) -> bytes:
    """Validate and serialize a UDP discovery message as compact UTF-8 JSON without newline."""
    if not isinstance(message, Mapping):
        raise DiscoveryProtocolError("Discovery message must be a mapping")
    _validate_discovery_message(message)
    encoded = json.dumps(
        dict(message),
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > MAX_DISCOVERY_DATAGRAM:
        raise DiscoveryProtocolError(
            f"Encoded discovery datagram exceeds {MAX_DISCOVERY_DATAGRAM} bytes"
        )
    return encoded


def decode_discovery(datagram: bytes | bytearray | memoryview) -> dict[str, Any]:
    """Decode and validate a UDP discovery datagram."""
    raw = bytes(datagram)
    if len(raw) == 0:
        raise DiscoveryProtocolError("Empty discovery datagram")
    if len(raw) > MAX_DISCOVERY_DATAGRAM:
        raise DiscoveryProtocolError(
            f"Discovery datagram exceeds maximum length of {MAX_DISCOVERY_DATAGRAM} bytes"
        )
    if raw.endswith((b"\n", b"\r")):
        raise DiscoveryProtocolError("Discovery datagram must not end with a newline")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DiscoveryProtocolError("Invalid UTF-8 in discovery datagram") from exc

    obj = _loads_strict_json_object(text, error_cls=DiscoveryProtocolError)
    return _validate_discovery_message(obj)


def make_discover(nonce: str | None = None) -> dict[str, Any]:
    """Construct a validated DISCOVER UDP discovery payload."""
    resolved_nonce = generate_nonce() if nonce is None else nonce
    msg: dict[str, Any] = {
        "type": "DISCOVER",
        "protocol_version": PROTOCOL_VERSION,
        "nonce": resolved_nonce,
    }
    _validate_discovery_message(msg)
    return msg


def make_announce(
    nonce: str,
    stream_id: str | uuid.UUID,
    publisher_name: str,
    platform: str,
    tcp_port: int = DEFAULT_CONTROL_PORT,
    listeners: int = 0,
    max_listeners: int = MAX_LISTENERS,
) -> dict[str, Any]:
    """Construct a validated ANNOUNCE UDP discovery payload."""
    msg: dict[str, Any] = {
        "type": "ANNOUNCE",
        "protocol_version": PROTOCOL_VERSION,
        "nonce": nonce,
        "stream_id": _normalize_uuid_string(stream_id, "stream_id"),
        "publisher_name": publisher_name,
        "platform": platform,
        "tcp_port": tcp_port,
        "listeners": listeners,
        "max_listeners": max_listeners,
    }
    _validate_discovery_message(msg)
    return msg


def make_bye(stream_id: str | uuid.UUID) -> dict[str, Any]:
    """Construct a validated BYE UDP discovery payload."""
    msg: dict[str, Any] = {
        "type": "BYE",
        "protocol_version": PROTOCOL_VERSION,
        "stream_id": _normalize_uuid_string(stream_id, "stream_id"),
    }
    _validate_discovery_message(msg)
    return msg