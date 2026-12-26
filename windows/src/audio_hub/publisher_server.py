"""Asyncio TCP control server, non-blocking UDP media fan-out, and LAN discovery responder."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ipaddress
import math
import socket
import struct
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from audio_hub.protocol import (
    BYTES_PER_SAMPLE,
    CONNECTION_TIMEOUT_SEC,
    DEFAULT_CONTROL_PORT,
    DISCOVERY_PORT,
    HEARTBEAT_INTERVAL_SEC,
    MAX_CONTROL_LINE,
    MAX_LISTENERS,
    MAX_UINT32,
    MAX_UINT64,
    PAYLOAD_BYTES,
    ControlProtocolError,
    DiscoveryProtocolError,
    MediaPacket,
    decode_control,
    decode_discovery,
    encode_control,
    encode_discovery,
    make_announce,
    make_bye,
    make_error,
    make_heartbeat,
    make_join_accept,
    make_join_reject,
    make_stream_stop,
)


class PublisherServerError(RuntimeError):
    """Raised when the Windows Publisher TCP/UDP server fails to start or bind ports."""


class PublisherState(str, Enum):
    """Broadcast lifecycle states defined by AudioHub Protocol v1.0."""

    IDLE = "IDLE"
    STARTING = "STARTING"
    PUBLISHING = "PUBLISHING"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class ConnectedListenerInfo:
    """Snapshot describing a currently connected Listener session."""

    client_id: str
    peer_ip: str
    udp_port: int
    client: str | None
    device_name: str | None
    connected_at_monotonic: float
    last_seen_monotonic: float


@dataclass(frozen=True, slots=True)
class PublisherStatus:
    """Thread-safe status snapshot for UI polling and diagnostics."""

    state: PublisherState
    stream_id: str | None
    publisher_name: str
    tcp_port: int
    discovery_port: int
    listeners_count: int
    max_listeners: int
    listeners: tuple[ConnectedListenerInfo, ...]
    packets_sent: int
    bytes_sent: int
    sequence: int
    timestamp_samples: int
    discovery_requests: int
    last_error: str


@dataclass(slots=True)
class _ClientSession:
    """Mutable internal state for a single connected TCP/UDP listener."""

    client_id: str
    peer_ip: str
    udp_port: int
    client: str | None
    device_name: str | None
    writer: asyncio.StreamWriter
    connected_at_monotonic: float
    last_seen_monotonic: float
    write_lock: asyncio.Lock


def _enumerate_lan_ipv4_targets() -> list[tuple[str, str]]:
    """Return active non-loopback (local_ip, directed_broadcast_ip) pairs ordered by LAN priority."""
    candidates: list[tuple[int, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _priority(addr: ipaddress.IPv4Address) -> int:
        # Prefer standard 192.168.0.0/16 and 10.0.0.0/8 physical LANs over 172.16.0.0/12 WSL2/Hyper-V switches
        if addr in ipaddress.IPv4Network("192.168.0.0/16"):
            return 0
        if addr in ipaddress.IPv4Network("10.0.0.0/8"):
            return 1
        if addr in ipaddress.IPv4Network("172.16.0.0/12"):
            return 2
        return 3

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
                            candidates.append((_priority(iface.ip), ip_str, bcast_str))

    if not candidates:
        with contextlib.suppress(OSError):
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip_str = str(info[4][0])
                addr = ipaddress.IPv4Address(ip_str)
                if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
                    continue
                pair = (ip_str, "255.255.255.255")
                if pair not in seen:
                    seen.add(pair)
                    candidates.append((_priority(addr), ip_str, "255.255.255.255"))

    candidates.sort(key=lambda item: item[0])
    return [(ip_str, bcast_str) for _, ip_str, bcast_str in candidates]


def get_local_lan_ip() -> str:
    """Best-effort detection of the primary local IPv4 address for UI display."""
    lan_targets = _enumerate_lan_ipv4_targets()
    if lan_targets:
        return lan_targets[0][0]

    for probe_target in ("192.168.255.255", "10.255.255.255"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((probe_target, 1))
            ip = sock.getsockname()[0]
            if (
                isinstance(ip, str)
                and ip
                and not ip.startswith("127.")
                and not ip.startswith("169.254.")
            ):
                return ip
        except OSError:
            pass
        finally:
            sock.close()

    try:
        hostname_ips = socket.gethostbyname_ex(socket.gethostname())[2]
        for ip in hostname_ips:
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except OSError:
        pass

    return "127.0.0.1"


class _PublisherDiscoveryProtocol(asyncio.DatagramProtocol):
    """Responds to UDP DISCOVER probes with unicast ANNOUNCE packets while publishing."""

    def __init__(self, owner: PublisherServer) -> None:
        self._owner = owner
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if isinstance(transport, asyncio.DatagramTransport):
            self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._transport is None:
            return
        reply = self._owner._handle_discovery_datagram(data)
        if reply is not None:
            with contextlib.suppress(OSError):
                self._transport.sendto(reply, addr)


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


class PublisherServer:
    """Asyncio Publisher server managing TCP control, UDP discovery, and media fan-out."""

    def __init__(
        self,
        *,
        publisher_name: str | None = None,
        bind_host: str = "0.0.0.0",
        tcp_port: int = DEFAULT_CONTROL_PORT,
        discovery_port: int = DISCOVERY_PORT,
        broadcast_address: str = "255.255.255.255",
        bye_broadcast_port: int | None = None,
        max_listeners: int = MAX_LISTENERS,
        heartbeat_interval_sec: float = HEARTBEAT_INTERVAL_SEC,
        connection_timeout_sec: float = CONNECTION_TIMEOUT_SEC,
        on_state_change: Callable[[PublisherState, str], None] | None = None,
        on_listeners_change: Callable[[tuple[ConnectedListenerInfo, ...]], None] | None = None,
    ) -> None:
        resolved_name = socket.gethostname() if publisher_name is None else publisher_name.strip()
        if not resolved_name:
            raise ValueError("publisher_name must not be empty")
        if isinstance(tcp_port, bool) or not isinstance(tcp_port, int) or tcp_port < 0 or tcp_port > 65535:
            raise ValueError("tcp_port must be between 0 and 65535")
        if (
            isinstance(discovery_port, bool)
            or not isinstance(discovery_port, int)
            or discovery_port < 0
            or discovery_port > 65535
        ):
            raise ValueError("discovery_port must be between 0 and 65535")
        if isinstance(max_listeners, bool) or not isinstance(max_listeners, int) or max_listeners < 1:
            raise ValueError("max_listeners must be a positive integer")
        if (
            isinstance(heartbeat_interval_sec, bool)
            or not isinstance(heartbeat_interval_sec, (int, float))
            or not math.isfinite(heartbeat_interval_sec)
            or heartbeat_interval_sec <= 0.0
        ):
            raise ValueError("heartbeat_interval_sec must be positive")
        if (
            isinstance(connection_timeout_sec, bool)
            or not isinstance(connection_timeout_sec, (int, float))
            or not math.isfinite(connection_timeout_sec)
            or connection_timeout_sec <= 0.0
        ):
            raise ValueError("connection_timeout_sec must be positive")

        self._publisher_name = resolved_name
        self._bind_host = bind_host
        self._configured_tcp_port = tcp_port
        self._configured_discovery_port = discovery_port
        self._broadcast_address = broadcast_address
        self._bye_broadcast_port = bye_broadcast_port
        self._max_listeners = max_listeners
        self._heartbeat_interval_sec = float(heartbeat_interval_sec)
        self._connection_timeout_sec = float(connection_timeout_sec)
        self._on_state_change = on_state_change
        self._on_listeners_change = on_listeners_change

        self._lock = threading.Lock()
        self._state = PublisherState.IDLE
        self._stream_id: uuid.UUID | None = None
        self._bound_tcp_port = tcp_port
        self._bound_discovery_port = discovery_port
        self._listeners: dict[str, _ClientSession] = {}

        self._sequence = 0
        self._timestamp_samples = 0
        self._packets_sent = 0
        self._bytes_sent = 0
        self._discovery_requests = 0
        self._last_error = ""

        self._tcp_server: asyncio.AbstractServer | None = None
        self._discovery_transport: asyncio.DatagramTransport | None = None
        self._media_sock: socket.socket | None = None
        self._client_tasks: set[asyncio.Task[None]] = set()

    @property
    def state(self) -> PublisherState:
        with self._lock:
            return self._state

    @property
    def stream_id(self) -> uuid.UUID | None:
        with self._lock:
            return self._stream_id

    @property
    def publisher_name(self) -> str:
        with self._lock:
            return self._publisher_name

    @property
    def tcp_port(self) -> int:
        with self._lock:
            return self._bound_tcp_port

    @property
    def discovery_port(self) -> int:
        with self._lock:
            return self._bound_discovery_port

    @property
    def listeners_count(self) -> int:
        with self._lock:
            return len(self._listeners)

    def set_publisher_name(self, name: str) -> None:
        clean = name.strip()
        if not clean:
            raise ValueError("publisher_name must not be empty")
        with self._lock:
            self._publisher_name = clean

    def status(self) -> PublisherStatus:
        """Return a thread-safe snapshot of Publisher server state and metrics."""
        with self._lock:
            snapshots = self._snapshot_listeners_locked()
            return PublisherStatus(
                state=self._state,
                stream_id=str(self._stream_id) if self._stream_id is not None else None,
                publisher_name=self._publisher_name,
                tcp_port=self._bound_tcp_port,
                discovery_port=self._bound_discovery_port,
                listeners_count=len(snapshots),
                max_listeners=self._max_listeners,
                listeners=snapshots,
                packets_sent=self._packets_sent,
                bytes_sent=self._bytes_sent,
                sequence=self._sequence,
                timestamp_samples=self._timestamp_samples,
                discovery_requests=self._discovery_requests,
                last_error=self._last_error,
            )

    async def start(self) -> None:
        """Bind TCP control, UDP discovery, and non-blocking UDP media sockets."""
        with self._lock:
            if self._state in (PublisherState.STARTING, PublisherState.PUBLISHING):
                return
            self._state = PublisherState.STARTING
            self._last_error = ""

        self._notify_state(PublisherState.STARTING, "Starting publisher server")
        loop = asyncio.get_running_loop()

        media_sock: socket.socket | None = None
        discovery_transport: asyncio.DatagramTransport | None = None
        tcp_server: asyncio.AbstractServer | None = None

        try:
            media_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            media_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            media_sock.bind((self._bind_host, 0))
            media_sock.setblocking(False)

            discovery_transport, _ = await loop.create_datagram_endpoint(
                lambda: _PublisherDiscoveryProtocol(self),
                local_addr=(self._bind_host, self._configured_discovery_port),
                allow_broadcast=True,
            )
            disc_sockname = discovery_transport.get_extra_info("sockname")
            actual_disc_port = int(disc_sockname[1])

            tcp_server = await asyncio.start_server(
                self._spawn_client_handler,
                host=self._bind_host,
                port=self._configured_tcp_port,
                limit=MAX_CONTROL_LINE,
            )
            sockets = tcp_server.sockets
            if not sockets:
                raise PublisherServerError("Failed to bind TCP control socket")
            actual_tcp_port = int(sockets[0].getsockname()[1])

            stream_uuid = uuid.uuid4()
            with self._lock:
                self._stream_id = stream_uuid
                self._bound_tcp_port = actual_tcp_port
                self._bound_discovery_port = actual_disc_port
                self._listeners.clear()
                self._sequence = 0
                self._timestamp_samples = 0
                self._packets_sent = 0
                self._bytes_sent = 0
                self._discovery_requests = 0
                self._media_sock = media_sock
                self._discovery_transport = discovery_transport
                self._tcp_server = tcp_server
                self._state = PublisherState.PUBLISHING

            self._notify_state(
                PublisherState.PUBLISHING,
                f"Publishing on TCP {actual_tcp_port} / UDP discovery {actual_disc_port}",
            )
        except Exception as exc:
            if tcp_server is not None:
                tcp_server.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(tcp_server.wait_closed(), timeout=0.25)
            if discovery_transport is not None:
                discovery_transport.close()
            if media_sock is not None:
                media_sock.close()

            with self._lock:
                self._stream_id = None
                self._media_sock = None
                self._discovery_transport = None
                self._tcp_server = None
                self._state = PublisherState.ERROR
                self._last_error = str(exc)

            self._notify_state(PublisherState.ERROR, str(exc))
            raise PublisherServerError(f"Unable to start publisher server: {exc}") from exc

    async def stop(self) -> None:
        """Broadcast STREAM_STOP and BYE, disconnect all listeners, and close sockets."""
        with self._lock:
            if self._state is PublisherState.IDLE and self._tcp_server is None:
                return
            self._state = PublisherState.STOPPING
            active_stream_id = self._stream_id
            tcp_server = self._tcp_server
            discovery_transport = self._discovery_transport
            media_sock = self._media_sock
            sessions = list(self._listeners.values())
            self._listeners.clear()

        self._notify_state(PublisherState.STOPPING, "Stopping publisher server")
        if sessions:
            self._notify_listeners(())

        if tcp_server is not None:
            tcp_server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(tcp_server.wait_closed(), timeout=0.25)

        if sessions:
            stop_wire = encode_control(make_stream_stop(reason="publisher_stopped"))
            await asyncio.gather(
                *(self._send_and_close_session(session, stop_wire) for session in sessions),
                return_exceptions=True,
            )

        tasks = list(self._client_tasks)
        self._client_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*tasks, return_exceptions=True)

        if active_stream_id is not None and media_sock is not None:
            bye_port = (
                self._configured_discovery_port
                if self._bye_broadcast_port is None
                else self._bye_broadcast_port
            )
            if bye_port > 0:
                bye_wire = encode_discovery(make_bye(active_stream_id))
                with contextlib.suppress(OSError):
                    media_sock.sendto(bye_wire, (self._broadcast_address, bye_port))

                if self._broadcast_address == "255.255.255.255":
                    for local_ip, bcast_ip in _enumerate_lan_ipv4_targets():
                        nic_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        try:
                            nic_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                            nic_sock.bind((local_ip, 0))
                            if bcast_ip != "255.255.255.255":
                                nic_sock.sendto(bye_wire, (bcast_ip, bye_port))
                            nic_sock.sendto(bye_wire, ("255.255.255.255", bye_port))
                        except OSError:
                            pass
                        finally:
                            nic_sock.close()

        if discovery_transport is not None:
            discovery_transport.close()
        if media_sock is not None:
            media_sock.close()

        with self._lock:
            self._stream_id = None
            self._tcp_server = None
            self._discovery_transport = None
            self._media_sock = None
            self._bound_tcp_port = self._configured_tcp_port
            self._bound_discovery_port = self._configured_discovery_port
            self._state = PublisherState.IDLE

        self._notify_state(PublisherState.IDLE, "Publisher stopped")

    def disconnect_listener(self, client_id: str) -> bool:
        """Explicitly disconnect/kick a connected listener by its client ID.

        Sends STREAM_STOP over TCP and closes the client socket to free the listener slot.
        """
        clean_id = client_id.strip()
        if not clean_id:
            return False

        with self._lock:
            session = self._listeners.pop(clean_id, None)
            if session is None:
                return False
            updated_snapshots = self._snapshot_listeners_locked()

        self._notify_listeners(updated_snapshots)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._send_and_close_session(session, encode_control(make_stream_stop(reason="publisher_stopped"))),
                loop,
            )
        else:
            bridge = getattr(self, "_bridge", None)
            if bridge is not None:
                bridge.submit(self._send_and_close_session(session, encode_control(make_stream_stop(reason="publisher_stopped"))))
            else:
                with contextlib.suppress(Exception):
                    asyncio.run(self._send_and_close_session(session, encode_control(make_stream_stop(reason="publisher_stopped"))))
        return True

    def publish_frame(self, pcm_payload: bytes) -> int:
        """Encode and transmit one PCM frame via non-blocking UDP unicast to all listeners."""
        payload_len = len(pcm_payload)
        if payload_len < 1 or payload_len > PAYLOAD_BYTES or payload_len % BYTES_PER_SAMPLE != 0:
            raise ValueError(
                f"pcm_payload length must be 1..{PAYLOAD_BYTES} bytes aligned to {BYTES_PER_SAMPLE} bytes"
            )

        with self._lock:
            if (
                self._state is not PublisherState.PUBLISHING
                or self._stream_id is None
                or self._media_sock is None
            ):
                return 0

            stream_id = self._stream_id
            media_sock = self._media_sock
            seq = self._sequence
            ts = self._timestamp_samples

            self._sequence = (seq + 1) & MAX_UINT32
            self._timestamp_samples = (ts + (payload_len // BYTES_PER_SAMPLE)) & MAX_UINT64
            targets = [(session.peer_ip, session.udp_port) for session in self._listeners.values()]

        if not targets:
            return 0

        datagram = MediaPacket(
            stream_id=stream_id,
            sequence=seq,
            timestamp_samples=ts,
            payload=pcm_payload,
        ).encode()

        sent_count = 0
        for addr in targets:
            try:
                media_sock.sendto(datagram, addr)
                sent_count += 1
            except (OSError, BlockingIOError):
                continue

        if sent_count > 0:
            with self._lock:
                self._packets_sent += sent_count
                self._bytes_sent += sent_count * payload_len

        return sent_count

    def _snapshot_listeners_locked(self) -> tuple[ConnectedListenerInfo, ...]:
        return tuple(
            ConnectedListenerInfo(
                client_id=s.client_id,
                peer_ip=s.peer_ip,
                udp_port=s.udp_port,
                client=s.client,
                device_name=s.device_name,
                connected_at_monotonic=s.connected_at_monotonic,
                last_seen_monotonic=s.last_seen_monotonic,
            )
            for s in self._listeners.values()
        )

    def _notify_state(self, new_state: PublisherState, detail: str) -> None:
        if self._on_state_change is not None:
            self._on_state_change(new_state, detail)

    def _notify_listeners(self, listeners: tuple[ConnectedListenerInfo, ...]) -> None:
        if self._on_listeners_change is not None:
            self._on_listeners_change(listeners)

    def _handle_discovery_datagram(self, data: bytes) -> bytes | None:
        try:
            msg = decode_discovery(data)
        except DiscoveryProtocolError:
            return None

        if msg["type"] != "DISCOVER":
            return None

        with self._lock:
            if self._state is not PublisherState.PUBLISHING or self._stream_id is None:
                return None
            self._discovery_requests += 1
            announce = make_announce(
                nonce=str(msg["nonce"]),
                stream_id=self._stream_id,
                publisher_name=self._publisher_name,
                platform="windows",
                tcp_port=self._bound_tcp_port,
                listeners=len(self._listeners),
                max_listeners=self._max_listeners,
            )

        return encode_discovery(announce)

    def _spawn_client_handler(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    async def _send_and_close_session(self, session: _ClientSession, wire: bytes) -> None:
        with contextlib.suppress(Exception):
            async with session.write_lock:
                if not session.writer.is_closing():
                    session.writer.write(wire)
                    await asyncio.wait_for(session.writer.drain(), timeout=0.25)
        session.writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(session.writer.wait_closed(), timeout=0.25)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer_info = writer.get_extra_info("peername")
        peer_ip = peer_info[0] if isinstance(peer_info, tuple) and peer_info else "127.0.0.1"
        session: _ClientSession | None = None
        evicted_session: _ClientSession | None = None
        hb_task: asyncio.Task[None] | None = None

        try:
            # 1. Expect HELLO
            hello_line = await _read_bounded_control_line(
                reader,
                timeout_sec=self._connection_timeout_sec,
            )
            if not hello_line:
                return
            hello_msg = decode_control(hello_line)
            if hello_msg["type"] != "HELLO":
                await self._write_control_line(
                    writer,
                    asyncio.Lock(),
                    make_error("unexpected_message", "Expected HELLO as first control message"),
                )
                return

            client_impl = hello_msg.get("client")
            device_name = hello_msg.get("device_name")

            # 2. Expect JOIN
            join_line = await _read_bounded_control_line(
                reader,
                timeout_sec=self._connection_timeout_sec,
            )
            if not join_line:
                return
            join_msg = decode_control(join_line)
            if join_msg["type"] != "JOIN":
                await self._write_control_line(
                    writer,
                    asyncio.Lock(),
                    make_error("unexpected_message", "Expected JOIN after HELLO"),
                )
                return

            client_id = str(join_msg["client_id"])
            udp_port = int(join_msg["udp_port"])
            now = time.monotonic()

            with self._lock:
                if self._state is not PublisherState.PUBLISHING or self._stream_id is None:
                    reject_msg = make_join_reject("not_publishing", "Publisher is not active")
                else:
                    evicted_session = self._listeners.pop(client_id, None)
                    if len(self._listeners) >= self._max_listeners:
                        reject_msg = make_join_reject(
                            "listener_limit",
                            f"Maximum {self._max_listeners} listeners reached",
                        )
                    else:
                        reject_msg = None
                        session = _ClientSession(
                            client_id=client_id,
                            peer_ip=peer_ip,
                            udp_port=udp_port,
                            client=str(client_impl) if client_impl is not None else None,
                            device_name=str(device_name) if device_name is not None else None,
                            writer=writer,
                            connected_at_monotonic=now,
                            last_seen_monotonic=now,
                            write_lock=asyncio.Lock(),
                        )
                        self._listeners[client_id] = session
                        accept_msg = make_join_accept(
                            stream_id=self._stream_id,
                            udp_port=udp_port,
                            publisher_name=self._publisher_name,
                        )
                        updated_snapshots = self._snapshot_listeners_locked()

            if evicted_session is not None:
                evicted_session.writer.close()
                with contextlib.suppress(Exception):
                    await evicted_session.writer.wait_closed()

            if reject_msg is not None or session is None:
                assert reject_msg is not None
                await self._write_control_line(writer, asyncio.Lock(), reject_msg)
                return

            await self._write_control_line(writer, session.write_lock, accept_msg)
            self._notify_listeners(updated_snapshots)

            # 3. Keep-alive loop
            hb_task = asyncio.create_task(self._client_heartbeat_loop(session))
            while True:
                line = await _read_bounded_control_line(
                    reader,
                    timeout_sec=self._connection_timeout_sec,
                )
                if not line:
                    break

                msg = decode_control(line)
                msg_type = msg["type"]
                if msg_type == "HEARTBEAT":
                    with self._lock:
                        session.last_seen_monotonic = time.monotonic()
                    continue
                if msg_type == "LEAVE":
                    break
                if msg_type == "ERROR":
                    break

                await self._write_control_line(
                    writer,
                    session.write_lock,
                    make_error("unexpected_message", f"Unsupported mid-stream control message: {msg_type}"),
                )
                break

        except ControlProtocolError as exc:
            lock = session.write_lock if session is not None else asyncio.Lock()
            await self._write_control_line(writer, lock, make_error(exc.code, str(exc)))
        except (TimeoutError, ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            if hb_task is not None:
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task

            removed = False
            snapshots: tuple[ConnectedListenerInfo, ...] = ()
            if session is not None:
                with self._lock:
                    current = self._listeners.get(session.client_id)
                    if current is session:
                        del self._listeners[session.client_id]
                        removed = True
                        snapshots = self._snapshot_listeners_locked()

            if removed:
                self._notify_listeners(snapshots)

            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.25)

    async def _write_control_line(
        self,
        writer: asyncio.StreamWriter,
        write_lock: asyncio.Lock,
        message: dict[str, object],
    ) -> None:
        if writer.is_closing():
            return
        wire = encode_control(message)
        with contextlib.suppress(Exception):
            async with write_lock:
                if not writer.is_closing():
                    writer.write(wire)
                    await asyncio.wait_for(writer.drain(), timeout=0.5)

    async def _client_heartbeat_loop(self, session: _ClientSession) -> None:
        counter = 1
        while True:
            await asyncio.sleep(self._heartbeat_interval_sec)
            if session.writer.is_closing():
                return
            await self._write_control_line(
                session.writer,
                session.write_lock,
                make_heartbeat(counter),
            )
            counter += 1