"""Asyncio TCP control, UDP media receiver, and Ping-Pong LAN discovery for Windows Listener."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ipaddress
import socket
import struct
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from audio_hub.audio import BufferProfile, JitterBuffer
from audio_hub.protocol import (
    CONNECTION_TIMEOUT_SEC,
    DEFAULT_CONTROL_PORT,
    DISCOVERY_PORT,
    HEARTBEAT_INTERVAL_SEC,
    MAX_CONTROL_LINE,
    ControlProtocolError,
    DiscoveryProtocolError,
    ProtocolError,
    decode_control,
    decode_discovery,
    encode_control,
    encode_discovery,
    generate_nonce,
    make_discover,
    make_error,
    make_heartbeat,
    make_hello,
    make_join,
    make_leave,
    unpack_media_header,
)

DEFAULT_DISCOVERY_TIMEOUT_SEC = 1.5
DEFAULT_DISCOVERY_RETRIES = 3


class ListenerError(RuntimeError):
    """Raised when a Listener control handshake or connection fails."""

    def __init__(self, message: str, *, code: str = "connection_failed") -> None:
        super().__init__(message)
        self.code = code


class ListenerState(str, Enum):
    """Connection lifecycle states defined by AudioHub Protocol v1.0."""

    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    PLAYING = "PLAYING"
    ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class DiscoveredPublisher:
    """Active AudioHub Publisher discovered on the local network."""

    stream_id: str
    publisher_name: str
    platform: str
    host: str
    tcp_port: int
    listeners: int
    max_listeners: int


@dataclass(frozen=True, slots=True)
class LanBroadcastTarget:
    """Active local IPv4 interface address paired with its directed subnet broadcast address."""

    local_ip: str
    broadcast_ip: str


@dataclass(frozen=True, slots=True)
class ListenerStatus:
    """Thread-safe status snapshot for UI polling and diagnostics."""

    state: ListenerState
    host: str
    port: int
    stream_id: str | None
    publisher_name: str | None
    local_udp_port: int
    packets_received: int
    bytes_received: int
    invalid_packets: int
    reconnect_attempts: int
    last_error: str


def get_lan_broadcast_targets() -> list[LanBroadcastTarget]:
    """Enumerate active non-loopback IPv4 interfaces and their directed broadcast addresses."""
    targets: list[LanBroadcastTarget] = []
    seen: set[tuple[str, str]] = set()

    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            iphlpapi = ctypes.WinDLL("iphlpapi")

            class _MibIpAddrRow(ctypes.Structure):
                _fields_ = [
                    ("dwAddr", ctypes.c_uint32),
                    ("dwIndex", ctypes.c_uint32),
                    ("dwMask", ctypes.c_uint32),
                    ("dwBCastAddr", ctypes.c_uint32),
                    ("dwReasmSize", ctypes.c_uint32),
                    ("unused1", ctypes.c_uint16),
                    ("wType", ctypes.c_uint16),
                ]

            size = ctypes.c_ulong(0)
            # ERROR_INSUFFICIENT_BUFFER = 122
            if iphlpapi.GetIpAddrTable(None, ctypes.byref(size), False) == 122 and size.value > 0:
                buf = ctypes.create_string_buffer(size.value)
                if iphlpapi.GetIpAddrTable(buf, ctypes.byref(size), False) == 0:
                    num_entries = struct.unpack_from("<I", buf.raw, 0)[0]
                    row_size = ctypes.sizeof(_MibIpAddrRow)
                    for idx in range(num_entries):
                        offset = 4 + idx * row_size
                        if offset + row_size > len(buf.raw):
                            break
                        row = _MibIpAddrRow.from_buffer_copy(buf.raw, offset)
                        # Skip disconnected (0x0008) or deleted (0x0080) addresses
                        if row.wType & 0x0088:
                            continue
                        ip_str = socket.inet_ntoa(struct.pack("<I", row.dwAddr))
                        mask_str = socket.inet_ntoa(struct.pack("<I", row.dwMask))
                        try:
                            iface = ipaddress.IPv4Interface(f"{ip_str}/{mask_str}")
                        except ValueError:
                            continue
                        if (
                            iface.ip.is_loopback
                            or iface.ip.is_link_local
                            or iface.ip.is_multicast
                            or iface.ip.is_unspecified
                            or iface.network.prefixlen >= 31
                        ):
                            continue
                        bcast_str = str(iface.network.broadcast_address)
                        pair = (ip_str, bcast_str)
                        if pair not in seen:
                            seen.add(pair)
                            targets.append(LanBroadcastTarget(local_ip=ip_str, broadcast_ip=bcast_str))

    if not targets:
        with contextlib.suppress(OSError):
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip_str = str(info[4][0])
                addr = ipaddress.IPv4Address(ip_str)
                if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
                    continue
                pair = (ip_str, "255.255.255.255")
                if pair not in seen:
                    seen.add(pair)
                    targets.append(LanBroadcastTarget(local_ip=ip_str, broadcast_ip="255.255.255.255"))

    return targets


class _DiscoveryDatagramProtocol(asyncio.DatagramProtocol):
    """Collects unicast ANNOUNCE replies matching a single DISCOVER nonce."""

    def __init__(self, nonce: str) -> None:
        self._nonce = nonce
        self.publishers: dict[str, DiscoveredPublisher] = {}

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            msg = decode_discovery(data)
        except DiscoveryProtocolError:
            return

        if msg["type"] != "ANNOUNCE":
            return
        if msg["nonce"] != self._nonce:
            return

        stream_id = str(msg["stream_id"])
        self.publishers[stream_id] = DiscoveredPublisher(
            stream_id=stream_id,
            publisher_name=str(msg["publisher_name"]),
            platform=str(msg["platform"]),
            host=addr[0],
            tcp_port=int(msg["tcp_port"]),
            listeners=int(msg["listeners"]),
            max_listeners=int(msg["max_listeners"]),
        )


async def discover_publishers(
    *,
    broadcast_address: str = "255.255.255.255",
    discovery_port: int = DISCOVERY_PORT,
    timeout_sec: float = DEFAULT_DISCOVERY_TIMEOUT_SEC,
    retries: int = DEFAULT_DISCOVERY_RETRIES,
) -> list[DiscoveredPublisher]:
    """Broadcast Ping-Pong DISCOVER probes across active LAN interfaces and collect ANNOUNCEs."""
    if timeout_sec <= 0.0:
        raise ValueError("timeout_sec must be positive")
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 1:
        raise ValueError("retries must be a positive integer")

    nonce = generate_nonce()
    probe = encode_discovery(make_discover(nonce=nonce))
    loop = asyncio.get_running_loop()

    protocol = _DiscoveryDatagramProtocol(nonce)
    endpoints: list[tuple[asyncio.DatagramTransport, tuple[str, ...]]] = []
    try:
        # Always open a default wildcard endpoint so explicit/loopback targets and OS routing work
        default_transport, _ = await loop.create_datagram_endpoint(
            lambda: protocol,
            local_addr=("0.0.0.0", 0),
            allow_broadcast=True,
        )
        endpoints.append((default_transport, (broadcast_address,)))

        # On Windows with virtual adapters (WSL2/Hyper-V/VPN), bind per-NIC sockets for directed broadcasts
        if broadcast_address == "255.255.255.255":
            for target in get_lan_broadcast_targets():
                with contextlib.suppress(OSError):
                    nic_transport, _ = await loop.create_datagram_endpoint(
                        lambda: protocol,
                        local_addr=(target.local_ip, 0),
                        allow_broadcast=True,
                    )
                    destinations = (
                        (target.broadcast_ip, "255.255.255.255")
                        if target.broadcast_ip != "255.255.255.255"
                        else ("255.255.255.255",)
                    )
                    endpoints.append((nic_transport, destinations))

        def _send_all_probes() -> None:
            for transport, destinations in endpoints:
                for dst_ip in destinations:
                    with contextlib.suppress(OSError):
                        transport.sendto(probe, (dst_ip, discovery_port))

        send_attempts = retries if timeout_sec >= 0.2 else 1
        slice_sec = timeout_sec / send_attempts
        for attempt in range(send_attempts):
            _send_all_probes()
            if attempt + 1 < send_attempts:
                await asyncio.sleep(slice_sec)
            else:
                remaining = timeout_sec - slice_sec * (send_attempts - 1)
                await asyncio.sleep(max(0.0, remaining))
    finally:
        for transport, _ in endpoints:
            transport.close()

    return list(protocol.publishers.values())


class _ListenerMediaProtocol(asyncio.DatagramProtocol):
    """Validates incoming UDP media datagrams and pushes frames into JitterBuffer."""

    def __init__(self, owner: ListenerClient) -> None:
        self._owner = owner

    def datagram_received(self, data: bytes, _addr: tuple[str, int]) -> None:
        self._owner._on_media_datagram(data)


async def _read_bounded_control_line(
    reader: asyncio.StreamReader,
    *,
    timeout_sec: float,
) -> bytes:
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=timeout_sec)
    except asyncio.LimitOverrunError as exc:
        raise ControlProtocolError(
            f"Control line exceeds maximum length of {MAX_CONTROL_LINE} bytes",
            code="line_too_long",
        ) from exc
    if len(line) > MAX_CONTROL_LINE:
        raise ControlProtocolError(
            f"Control line exceeds maximum length of {MAX_CONTROL_LINE} bytes",
            code="line_too_long",
        )
    return line


class ListenerClient:
    """Asyncio Listener client managing TCP control, UDP media, and auto-reconnect."""

    def __init__(
        self,
        jitter_buffer: JitterBuffer,
        *,
        client_id: uuid.UUID | None = None,
        device_name: str | None = None,
        auto_reconnect: bool = False,
        heartbeat_interval_sec: float = HEARTBEAT_INTERVAL_SEC,
        connection_timeout_sec: float = CONNECTION_TIMEOUT_SEC,
        reconnect_initial_delay_sec: float = 0.5,
        reconnect_max_delay_sec: float = 8.0,
        on_state_change: Callable[[ListenerState, str], None] | None = None,
    ) -> None:
        if heartbeat_interval_sec <= 0.0 or connection_timeout_sec <= 0.0:
            raise ValueError("Keep-alive intervals must be positive")
        if reconnect_initial_delay_sec <= 0.0 or reconnect_max_delay_sec < reconnect_initial_delay_sec:
            raise ValueError("Invalid reconnect backoff bounds")

        self._jitter_buffer = jitter_buffer
        self._client_id = uuid.uuid4() if client_id is None else client_id
        self._device_name = socket.gethostname() if device_name is None else device_name
        self._auto_reconnect = auto_reconnect
        self._heartbeat_interval_sec = heartbeat_interval_sec
        self._connection_timeout_sec = connection_timeout_sec
        self._reconnect_initial_delay_sec = reconnect_initial_delay_sec
        self._reconnect_max_delay_sec = reconnect_max_delay_sec
        self._on_state_change = on_state_change

        self._lock = threading.Lock()
        self._state = ListenerState.DISCONNECTED
        self._host = ""
        self._port = DEFAULT_CONTROL_PORT
        self._stream_id_bytes: bytes | None = None
        self._stream_id_str: str | None = None
        self._publisher_name: str | None = None
        self._local_udp_port = 0

        self._packets_received = 0
        self._bytes_received = 0
        self._invalid_packets = 0
        self._reconnect_attempts = 0
        self._last_error = ""

        self._session_task: asyncio.Task[None] | None = None
        self._active_writer: asyncio.StreamWriter | None = None
        self._stop_event: asyncio.Event | None = None
        self._lifecycle_lock = asyncio.Lock()

    @property
    def state(self) -> ListenerState:
        with self._lock:
            return self._state

    @property
    def auto_reconnect(self) -> bool:
        with self._lock:
            return self._auto_reconnect

    def set_auto_reconnect(self, enabled: bool) -> None:
        with self._lock:
            self._auto_reconnect = bool(enabled)

    def set_buffer_profile(self, profile: BufferProfile) -> None:
        self._jitter_buffer.set_profile(profile)

    def status(self) -> ListenerStatus:
        """Return a thread-safe status snapshot."""
        with self._lock:
            return ListenerStatus(
                state=self._state,
                host=self._host,
                port=self._port,
                stream_id=self._stream_id_str,
                publisher_name=self._publisher_name,
                local_udp_port=self._local_udp_port,
                packets_received=self._packets_received,
                bytes_received=self._bytes_received,
                invalid_packets=self._invalid_packets,
                reconnect_attempts=self._reconnect_attempts,
                last_error=self._last_error,
            )

    async def connect(self, host: str, port: int = DEFAULT_CONTROL_PORT) -> None:
        """Start connecting to a Publisher in the background (with optional auto-reconnect)."""
        clean_host = host.strip()
        if not clean_host:
            raise ValueError("Publisher host must not be empty")
        if isinstance(port, bool) or not isinstance(port, int) or port < 1 or port > 65535:
            raise ValueError("Publisher port must be between 1 and 65535")

        async with self._lifecycle_lock:
            await self._disconnect_locked()

            self._stop_event = asyncio.Event()
            with self._lock:
                self._host = clean_host
                self._port = port
                self._reconnect_attempts = 0
                self._last_error = ""

            self._set_state(ListenerState.CONNECTING, f"Connecting to {clean_host}:{port}")
            self._session_task = asyncio.create_task(
                self._session_supervisor(clean_host, port)
            )

    async def disconnect(self) -> None:
        """Gracefully send LEAVE, close sockets, and stop any reconnect loop."""
        async with self._lifecycle_lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        stop_event = self._stop_event
        if stop_event is not None:
            stop_event.set()

        writer = self._active_writer
        if writer is not None and not writer.is_closing():
            with contextlib.suppress(Exception):
                writer.write(encode_control(make_leave()))
                await asyncio.wait_for(writer.drain(), timeout=0.2)

        task = self._session_task
        self._session_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        self._active_writer = None
        self._jitter_buffer.reset()
        with self._lock:
            self._stream_id_bytes = None
            self._stream_id_str = None
            self._publisher_name = None
            self._local_udp_port = 0
        self._set_state(ListenerState.DISCONNECTED, "Disconnected")

    def _set_state(self, new_state: ListenerState, detail: str = "") -> None:
        callback: Callable[[ListenerState, str], None] | None = None
        with self._lock:
            changed = self._state != new_state
            self._state = new_state
            if new_state is ListenerState.ERROR and detail:
                self._last_error = detail
            callback = self._on_state_change if changed else None

        if callback is not None:
            callback(new_state, detail)

    async def _session_supervisor(self, host: str, port: int) -> None:
        backoff = self._reconnect_initial_delay_sec
        stop_event = self._stop_event
        assert stop_event is not None

        while not stop_event.is_set():
            self._set_state(ListenerState.CONNECTING, f"Connecting to {host}:{port}")
            try:
                graceful_stop = await self._run_single_session(host, port, stop_event)
                if graceful_stop or stop_event.is_set():
                    self._jitter_buffer.reset()
                    self._set_state(ListenerState.DISCONNECTED, "Stream stopped by publisher")
                    return
                raise ListenerError("Control connection closed unexpectedly")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._jitter_buffer.reset()
                with self._lock:
                    self._stream_id_bytes = None
                    self._stream_id_str = None
                    self._publisher_name = None
                    self._local_udp_port = 0
                self._set_state(ListenerState.ERROR, str(exc))

                if stop_event.is_set() or not self.auto_reconnect:
                    return

                with self._lock:
                    self._reconnect_attempts += 1

                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                    return
                except TimeoutError:
                    backoff = min(backoff * 2.0, self._reconnect_max_delay_sec)

    async def _run_single_session(
        self,
        host: str,
        port: int,
        stop_event: asyncio.Event,
    ) -> bool:
        loop = asyncio.get_running_loop()
        udp_transport: asyncio.DatagramTransport | None = None
        writer: asyncio.StreamWriter | None = None
        hb_task: asyncio.Task[None] | None = None

        try:
            udp_transport, _ = await loop.create_datagram_endpoint(
                lambda: _ListenerMediaProtocol(self),
                local_addr=("0.0.0.0", 0),
            )
            sockname = udp_transport.get_extra_info("sockname")
            local_udp_port = int(sockname[1])

            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, limit=MAX_CONTROL_LINE),
                timeout=self._connection_timeout_sec,
            )
            self._active_writer = writer

            writer.write(
                encode_control(
                    make_hello(client="windows-listener", device_name=self._device_name)
                )
            )
            writer.write(encode_control(make_join(self._client_id, local_udp_port)))
            await asyncio.wait_for(writer.drain(), timeout=self._connection_timeout_sec)

            reply_line = await _read_bounded_control_line(
                reader,
                timeout_sec=self._connection_timeout_sec,
            )
            if not reply_line:
                raise ListenerError("Publisher closed connection during handshake")

            reply = decode_control(reply_line)
            reply_type = reply["type"]
            if reply_type == "JOIN_REJECT":
                raise ListenerError(
                    str(reply["message"]),
                    code=str(reply["code"]),
                )
            if reply_type != "JOIN_ACCEPT":
                raise ListenerError(f"Unexpected handshake reply: {reply_type}")

            stream_uuid = uuid.UUID(str(reply["stream_id"]))
            publisher_name = reply.get("publisher_name")

            self._jitter_buffer.reset()
            with self._lock:
                self._stream_id_bytes = stream_uuid.bytes
                self._stream_id_str = str(stream_uuid)
                self._publisher_name = (
                    str(publisher_name) if publisher_name is not None else None
                )
                self._local_udp_port = local_udp_port
                self._packets_received = 0
                self._bytes_received = 0
                self._invalid_packets = 0
                self._last_error = ""

            self._set_state(ListenerState.CONNECTED, f"Connected to {host}:{port}")
            hb_task = asyncio.create_task(self._heartbeat_loop(writer, stop_event))

            while not stop_event.is_set():
                try:
                    raw_line = await _read_bounded_control_line(
                        reader,
                        timeout_sec=self._connection_timeout_sec,
                    )
                except TimeoutError as exc:
                    raise ListenerError(
                        "Control connection timeout (no heartbeat received)",
                        code="timeout",
                    ) from exc

                if not raw_line:
                    return False

                try:
                    msg = decode_control(raw_line)
                except ControlProtocolError as exc:
                    with contextlib.suppress(Exception):
                        writer.write(encode_control(make_error(exc.code, str(exc))))
                        await asyncio.wait_for(writer.drain(), timeout=0.2)
                    raise ListenerError(str(exc), code=exc.code) from exc

                msg_type = msg["type"]
                if msg_type == "HEARTBEAT":
                    continue
                if msg_type == "STREAM_STOP":
                    reason = msg.get("reason")
                    if reason == "publisher_kicked":
                        with self._lock:
                            self._auto_reconnect = False
                    return True
                if msg_type == "ERROR":
                    raise ListenerError(str(msg["message"]), code=str(msg["code"]))

            return True
        finally:
            if hb_task is not None:
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task

            self._active_writer = None
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.25)

            if udp_transport is not None:
                udp_transport.close()

    async def _heartbeat_loop(
        self,
        writer: asyncio.StreamWriter,
        stop_event: asyncio.Event,
    ) -> None:
        counter = 1
        while not stop_event.is_set():
            await asyncio.sleep(self._heartbeat_interval_sec)
            if stop_event.is_set() or writer.is_closing():
                return
            writer.write(encode_control(make_heartbeat(counter)))
            await asyncio.wait_for(writer.drain(), timeout=self._connection_timeout_sec)
            counter += 1

    def _on_media_datagram(self, data: bytes) -> None:
        with self._lock:
            expected_stream_id = self._stream_id_bytes
        if expected_stream_id is None:
            return

        try:
            stream_id, sequence, _timestamp_samples, payload_view = unpack_media_header(data)
        except ProtocolError:
            with self._lock:
                self._invalid_packets += 1
            return

        if stream_id != expected_stream_id:
            with self._lock:
                self._invalid_packets += 1
            return

        payload = bytes(payload_view)
        self._jitter_buffer.push_packet(sequence, payload)

        transition_to_playing = False
        with self._lock:
            self._packets_received += 1
            self._bytes_received += len(payload)
            if self._state is ListenerState.CONNECTED:
                transition_to_playing = True

        if transition_to_playing:
            self._set_state(ListenerState.PLAYING, "Receiving audio stream")