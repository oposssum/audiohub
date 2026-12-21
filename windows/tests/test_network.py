"""Unit tests for Windows Listener TCP/UDP networking, LAN discovery, and auto-reconnect."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import uuid
from typing import Any

from audio_hub.audio import JitterBuffer
from audio_hub.network import (
    DiscoveredPublisher,
    ListenerClient,
    ListenerState,
    discover_publishers,
)
from audio_hub.protocol import (
    DISCOVERY_PORT,
    MAX_CONTROL_LINE,
    PAYLOAD_BYTES,
    MediaPacket,
    decode_control,
    decode_discovery,
    encode_control,
    encode_discovery,
    make_announce,
    make_bye,
    make_heartbeat,
    make_join_accept,
    make_join_reject,
    make_stream_stop,
)


class MockPublisherServer:
    """In-process TCP control + UDP media/discovery test server."""

    def __init__(
        self,
        *,
        stream_id: uuid.UUID | None = None,
        publisher_name: str = "MockPublisher",
        platform: str = "android",
        reject_code: str | None = None,
        reject_message: str = "Maximum 5 listeners reached",
        send_heartbeats: bool = True,
    ) -> None:
        self.stream_id = uuid.uuid4() if stream_id is None else stream_id
        self.publisher_name = publisher_name
        self.platform = platform
        self.reject_code = reject_code
        self.reject_message = reject_message
        self.send_heartbeats = send_heartbeats

        self._tcp_server: asyncio.AbstractServer | None = None
        self._media_sock: socket.socket | None = None
        self._client_writers: list[asyncio.StreamWriter] = []
        self._client_tasks: list[asyncio.Task[None]] = []

        self.tcp_port: int = 0
        self.received_messages: list[dict[str, Any]] = []
        self.joined_clients: list[tuple[str, str, int]] = []
        self.handshake_event = asyncio.Event()
        self.leave_event = asyncio.Event()

    async def start(self) -> None:
        self._media_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._media_sock.bind(("127.0.0.1", 0))

        self._tcp_server = await asyncio.start_server(
            self._handle_client,
            host="127.0.0.1",
            port=0,
            limit=MAX_CONTROL_LINE,
        )
        sockets = self._tcp_server.sockets
        assert sockets
        self.tcp_port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._tcp_server is not None:
            self._tcp_server.close()
            await self._tcp_server.wait_closed()
            self._tcp_server = None

        for writer in list(self._client_writers):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        self._client_writers.clear()

        for task in list(self._client_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._client_tasks.clear()

        if self._media_sock is not None:
            self._media_sock.close()
            self._media_sock = None

    async def send_stream_stop(self, reason: str = "publisher_stopped") -> None:
        wire = encode_control(make_stream_stop(reason=reason))
        for writer in list(self._client_writers):
            writer.write(wire)
            await writer.drain()

    async def drop_all_clients(self) -> None:
        for writer in list(self._client_writers):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        self._client_writers.clear()

    def send_media_frame(
        self,
        sequence: int,
        payload: bytes | None = None,
        *,
        stream_id: uuid.UUID | None = None,
    ) -> None:
        assert self._media_sock is not None
        assert self.joined_clients
        peer_ip, _, udp_port = self.joined_clients[-1]
        data = (b"\x11\x22\x33\x44" * (PAYLOAD_BYTES // 4)) if payload is None else payload
        packet = MediaPacket(
            stream_id=self.stream_id if stream_id is None else stream_id,
            sequence=sequence,
            timestamp_samples=sequence * 240,
            payload=data,
        )
        self._media_sock.sendto(packet.encode(), (peer_ip, udp_port))

    def send_raw_udp(self, raw_bytes: bytes) -> None:
        assert self._media_sock is not None
        assert self.joined_clients
        peer_ip, _, udp_port = self.joined_clients[-1]
        self._media_sock.sendto(raw_bytes, (peer_ip, udp_port))

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._client_writers.append(writer)
        peer_info = writer.get_extra_info("peername")
        peer_ip = peer_info[0] if peer_info else "127.0.0.1"
        hb_task: asyncio.Task[None] | None = None

        try:
            hello_line = await reader.readline()
            if not hello_line:
                return
            hello = decode_control(hello_line)
            self.received_messages.append(hello)

            join_line = await reader.readline()
            if not join_line:
                return
            join = decode_control(join_line)
            self.received_messages.append(join)

            if self.reject_code is not None:
                writer.write(
                    encode_control(make_join_reject(self.reject_code, self.reject_message))
                )
                await writer.drain()
                self.handshake_event.set()
                return

            client_id = str(join["client_id"])
            udp_port = int(join["udp_port"])
            self.joined_clients.append((peer_ip, client_id, udp_port))

            writer.write(
                encode_control(
                    make_join_accept(
                        stream_id=self.stream_id,
                        udp_port=udp_port,
                        publisher_name=self.publisher_name,
                    )
                )
            )
            await writer.drain()
            self.handshake_event.set()

            if self.send_heartbeats:
                hb_task = asyncio.create_task(self._send_heartbeats(writer))

            while True:
                line = await reader.readline()
                if not line:
                    break
                msg = decode_control(line)
                self.received_messages.append(msg)
                if msg["type"] == "LEAVE":
                    self.leave_event.set()
                    break
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            if hb_task is not None:
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task
            if writer in self._client_writers:
                self._client_writers.remove(writer)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _send_heartbeats(self, writer: asyncio.StreamWriter) -> None:
        counter = 1
        while True:
            await asyncio.sleep(0.05)
            writer.write(encode_control(make_heartbeat(counter)))
            await writer.drain()
            counter += 1


class _MockDiscoveryResponder(asyncio.DatagramProtocol):
    """UDP test responder simulating LAN Publishers replying to DISCOVER."""

    def __init__(self, stream_a: uuid.UUID, stream_b: uuid.UUID) -> None:
        self._stream_a = stream_a
        self._stream_b = stream_b
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.DatagramTransport)
        self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        assert self._transport is not None
        discover = decode_discovery(data)
        assert discover["type"] == "DISCOVER"
        # Ensure listener uses an ephemeral port (multi-instance safe)
        assert addr[1] != DISCOVERY_PORT
        nonce = discover["nonce"]

        # 1. Stale/mismatched nonce must be ignored by listener
        wrong_nonce = encode_discovery(
            make_announce(
                nonce="wrongnonce000000",
                stream_id=self._stream_b,
                publisher_name="WrongNoncePhone",
                platform="android",
            )
        )
        self._transport.sendto(wrong_nonce, addr)

        # 2. Malformed datagram must be ignored silently
        self._transport.sendto(b"not-valid-json", addr)

        # 3. Valid ANNOUNCE sent twice must be deduplicated by stream_id
        valid_announce = encode_discovery(
            make_announce(
                nonce=nonce,
                stream_id=self._stream_a,
                publisher_name="LivingRoomPC",
                platform="windows",
                tcp_port=45800,
                listeners=2,
                max_listeners=5,
            )
        )
        self._transport.sendto(valid_announce, addr)
        self._transport.sendto(valid_announce, addr)

        # 4. BYE packet must not be treated as an active publisher
        bye_pkt = encode_discovery(make_bye(self._stream_a))
        self._transport.sendto(bye_pkt, addr)


class _DelayedDiscoveryResponder(asyncio.DatagramProtocol):
    """UDP test responder simulating an Android phone waking up from Wi-Fi DTIM sleep."""

    def __init__(self, stream_id: uuid.UUID, *, delay_sec: float = 0.95) -> None:
        self._stream_id = stream_id
        self._delay_sec = delay_sec
        self._transport: asyncio.DatagramTransport | None = None
        self._replied = False
        self._reply_task: asyncio.Task[None] | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.DatagramTransport)
        self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._replied:
            return
        discover = decode_discovery(data)
        if discover["type"] != "DISCOVER":
            return
        self._replied = True
        nonce = str(discover["nonce"])
        self._reply_task = asyncio.create_task(self._send_delayed_announce(nonce, addr))

    async def _send_delayed_announce(self, nonce: str, addr: tuple[str, int]) -> None:
        await asyncio.sleep(self._delay_sec)
        if self._transport is None or self._transport.is_closing():
            return
        announce = encode_discovery(
            make_announce(
                nonce=nonce,
                stream_id=self._stream_id,
                publisher_name="Pixel 8",
                platform="android",
                tcp_port=45800,
                listeners=0,
                max_listeners=5,
            )
        )
        self._transport.sendto(announce, addr)

    async def close(self) -> None:
        if self._reply_task is not None and not self._reply_task.done():
            self._reply_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reply_task
        if self._transport is not None:
            self._transport.close()


async def _wait_for_state(
    client: ListenerClient,
    expected: ListenerState,
    *,
    timeout: float = 1.0,
) -> None:
    """Poll client state briefly until `expected` is reached or `timeout` expires."""
    deadline = asyncio.get_running_loop().time() + timeout
    while client.state is not expected:
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(
                f"Timed out waiting for {expected}, current state={client.state}, "
                f"last_error={client.status().last_error!r}"
            )
        await asyncio.sleep(0.005)


def test_ping_pong_discovery_filters_nonce_and_deduplicates() -> None:
    async def _run() -> None:
        stream_a = uuid.uuid4()
        stream_b = uuid.uuid4()
        loop = asyncio.get_running_loop()

        transport, _ = await loop.create_datagram_endpoint(
            lambda: _MockDiscoveryResponder(stream_a, stream_b),
            local_addr=("127.0.0.1", 0),
        )
        try:
            discovery_port = int(transport.get_extra_info("sockname")[1])
            found = await discover_publishers(
                broadcast_address="127.0.0.1",
                discovery_port=discovery_port,
                timeout_sec=0.25,
            )
        finally:
            transport.close()

        assert len(found) == 1
        assert found[0] == DiscoveredPublisher(
            stream_id=str(stream_a),
            publisher_name="LivingRoomPC",
            platform="windows",
            host="127.0.0.1",
            tcp_port=45800,
            listeners=2,
            max_listeners=5,
        )

    asyncio.run(_run())


def test_ping_pong_discovery_default_window_finds_delayed_wifi_publisher() -> None:
    async def _run() -> None:
        expected_id = uuid.uuid4()
        loop = asyncio.get_running_loop()
        responder = _DelayedDiscoveryResponder(expected_id, delay_sec=0.95)

        transport, _ = await loop.create_datagram_endpoint(
            lambda: responder,
            local_addr=("127.0.0.1", 0),
        )
        try:
            discovery_port = int(transport.get_extra_info("sockname")[1])
            found = await discover_publishers(
                broadcast_address="127.0.0.1",
                discovery_port=discovery_port,
            )
        finally:
            await responder.close()

        assert len(found) == 1
        assert found[0].stream_id == str(expected_id)
        assert found[0].publisher_name == "Pixel 8"
        assert found[0].platform == "android"

    asyncio.run(_run())


def test_listener_handshake_media_reception_and_graceful_leave() -> None:
    async def _run() -> None:
        server = MockPublisherServer(publisher_name="Pixel 8", platform="android")
        await server.start()

        jb = JitterBuffer(target_frames=2, max_frames=10)
        states: list[ListenerState] = []
        client = ListenerClient(
            jb,
            device_name="TEST-PC",
            heartbeat_interval_sec=0.05,
            connection_timeout_sec=1.0,
            on_state_change=lambda st, _msg: states.append(st),
        )

        try:
            await client.connect("127.0.0.1", server.tcp_port)
            await asyncio.wait_for(server.handshake_event.wait(), timeout=1.0)
            await _wait_for_state(client, ListenerState.CONNECTED)

            status = client.status()
            assert status.publisher_name == "Pixel 8"
            assert status.stream_id == str(server.stream_id)
            assert status.local_udp_port > 0

            # Invalid/foreign UDP packets must be ignored silently
            server.send_raw_udp(b"invalid-packet")
            server.send_media_frame(0, stream_id=uuid.uuid4())
            await asyncio.sleep(0.03)
            assert client.state is ListenerState.CONNECTED
            assert jb.buffered_frames == 0

            # Valid packets transition CONNECTED -> PLAYING and populate JitterBuffer
            server.send_media_frame(0)
            server.send_media_frame(1)
            await _wait_for_state(client, ListenerState.PLAYING)

            assert jb.ready is True
            assert jb.buffered_frames == 2

            # Verify Listener transmits periodic HEARTBEAT messages
            await asyncio.sleep(0.08)
            heartbeats = [m for m in server.received_messages if m["type"] == "HEARTBEAT"]
            assert len(heartbeats) >= 1
            assert heartbeats[0]["counter"] == 1

            # Graceful disconnect sends LEAVE and resets JitterBuffer
            await client.disconnect()
            await asyncio.wait_for(server.leave_event.wait(), timeout=1.0)
            assert client.state is ListenerState.DISCONNECTED
            assert jb.buffered_frames == 0
            assert ListenerState.CONNECTING in states
            assert ListenerState.CONNECTED in states
            assert ListenerState.PLAYING in states
        finally:
            await client.disconnect()
            await server.stop()

    asyncio.run(_run())


def test_listener_exits_playing_on_stream_stop() -> None:
    async def _run() -> None:
        server = MockPublisherServer()
        await server.start()

        jb = JitterBuffer(target_frames=1, max_frames=8)
        client = ListenerClient(
            jb,
            auto_reconnect=True,
            heartbeat_interval_sec=0.2,
            connection_timeout_sec=1.0,
        )

        try:
            await client.connect("127.0.0.1", server.tcp_port)
            await asyncio.wait_for(server.handshake_event.wait(), timeout=1.0)
            await _wait_for_state(client, ListenerState.CONNECTED)

            server.send_media_frame(0)
            await _wait_for_state(client, ListenerState.PLAYING)

            await server.send_stream_stop("publisher_stopped")
            await _wait_for_state(client, ListenerState.DISCONNECTED)
            assert jb.buffered_frames == 0
        finally:
            await client.disconnect()
            await server.stop()

    asyncio.run(_run())


def test_listener_disconnects_on_control_timeout() -> None:
    async def _run() -> None:
        server = MockPublisherServer(send_heartbeats=False)
        await server.start()

        jb = JitterBuffer(target_frames=1, max_frames=8)
        client = ListenerClient(
            jb,
            auto_reconnect=False,
            heartbeat_interval_sec=0.05,
            connection_timeout_sec=0.15,
        )

        try:
            await client.connect("127.0.0.1", server.tcp_port)
            await asyncio.wait_for(server.handshake_event.wait(), timeout=1.0)
            await _wait_for_state(client, ListenerState.CONNECTED)

            await _wait_for_state(client, ListenerState.ERROR, timeout=1.0)
            assert "timeout" in client.status().last_error.lower()
        finally:
            await client.disconnect()
            await server.stop()

    asyncio.run(_run())


def test_listener_handles_join_reject_and_auto_reconnect() -> None:
    async def _run() -> None:
        server = MockPublisherServer(
            reject_code="listener_limit",
            reject_message="Maximum 5 listeners reached",
        )
        await server.start()

        jb = JitterBuffer(target_frames=1, max_frames=8)
        client = ListenerClient(
            jb,
            auto_reconnect=True,
            reconnect_initial_delay_sec=0.05,
            reconnect_max_delay_sec=0.15,
            heartbeat_interval_sec=0.1,
            connection_timeout_sec=1.0,
        )

        try:
            await client.connect("127.0.0.1", server.tcp_port)
            await asyncio.wait_for(server.handshake_event.wait(), timeout=1.0)
            await _wait_for_state(client, ListenerState.ERROR)
            assert "Maximum 5 listeners reached" in client.status().last_error

            # Free listener slot on server and verify automatic recovery
            server.reject_code = None
            server.handshake_event.clear()
            await _wait_for_state(client, ListenerState.CONNECTED)
            assert client.status().reconnect_attempts >= 1

            # Simulate mid-stream TCP drop and verify transparent reconnection
            server.handshake_event.clear()
            await server.drop_all_clients()
            await asyncio.wait_for(server.handshake_event.wait(), timeout=1.0)
            await _wait_for_state(client, ListenerState.CONNECTED)
        finally:
            await client.disconnect()
            await server.stop()

    asyncio.run(_run())


class _SlowFirstLeaveDrainWriter:
    """StreamWriter proxy that stalls the first drain() to emulate a slow LEAVE flush."""

    def __init__(self, inner: asyncio.StreamWriter, gate: asyncio.Event) -> None:
        self._inner = inner
        self._gate = gate
        self._first_drain = True

    def is_closing(self) -> bool:
        return self._inner.is_closing()

    def write(self, data: bytes) -> None:
        self._inner.write(data)

    async def drain(self) -> None:
        if self._first_drain:
            self._first_drain = False
            await self._gate.wait()
        await self._inner.drain()

    def close(self) -> None:
        self._inner.close()

    async def wait_closed(self) -> None:
        await self._inner.wait_closed()


def test_listener_connect_awaits_pending_disconnect_and_preserves_new_session() -> None:
    async def _run() -> None:
        server = MockPublisherServer(publisher_name="Pixel 8", platform="android")
        await server.start()

        jb = JitterBuffer(target_frames=2, max_frames=10)
        client = ListenerClient(
            jb,
            heartbeat_interval_sec=0.1,
            connection_timeout_sec=1.0,
        )
        gate = asyncio.Event()
        pending_disconnect: asyncio.Task[None] | None = None
        new_connect: asyncio.Task[None] | None = None
        try:
            await client.connect("127.0.0.1", server.tcp_port)
            await asyncio.wait_for(server.handshake_event.wait(), timeout=1.0)
            await _wait_for_state(client, ListenerState.CONNECTED)

            real_writer = client._active_writer
            assert real_writer is not None
            client._active_writer = _SlowFirstLeaveDrainWriter(real_writer, gate)  # type: ignore[assignment]
            server.handshake_event.clear()

            pending_disconnect = asyncio.create_task(client.disconnect())
            await asyncio.sleep(0)
            assert pending_disconnect.done() is False

            new_connect = asyncio.create_task(
                client.connect("127.0.0.1", server.tcp_port)
            )
            done, _ = await asyncio.wait({new_connect}, timeout=0.1)
            assert new_connect not in done, (
                "connect() must wait for the pending disconnect() teardown to finish"
            )

            gate.set()
            await asyncio.gather(pending_disconnect, new_connect)
            await asyncio.wait_for(server.handshake_event.wait(), timeout=1.0)
            await _wait_for_state(client, ListenerState.CONNECTED)

            # The stale disconnect must not tear down the newly established session
            await asyncio.sleep(0.05)
            assert client.state is ListenerState.CONNECTED

            server.leave_event.clear()
            await client.disconnect()
            await asyncio.wait_for(server.leave_event.wait(), timeout=1.0)
            assert client.state is ListenerState.DISCONNECTED
        finally:
            gate.set()
            tasks = [
                task
                for task in (pending_disconnect, new_connect)
                if task is not None
            ]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await client.disconnect()
            await server.stop()

    asyncio.run(_run())