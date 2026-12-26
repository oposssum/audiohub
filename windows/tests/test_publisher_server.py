"""Unit and integration tests for Windows Publisher TCP/UDP server and LAN discovery."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import uuid

import pytest

from audio_hub.audio import JitterBuffer
from audio_hub.network import ListenerClient, ListenerState, discover_publishers
from audio_hub.protocol import (
    MAX_CONTROL_LINE,
    PAYLOAD_BYTES,
    SAMPLES_PER_FRAME,
    decode_control,
    decode_discovery,
    encode_control,
    encode_discovery,
    make_bye,
    make_discover,
    make_heartbeat,
    make_hello,
    make_join,
    make_leave,
    unpack_media_header,
)
from audio_hub.publisher_server import PublisherServer, PublisherState


async def _wait_until(predicate, *, timeout: float = 1.5, interval: float = 0.01) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Condition was not met before timeout")


def test_publisher_server_configuration_validation() -> None:
    with pytest.raises(ValueError):
        PublisherServer(publisher_name="   ")
    with pytest.raises(ValueError):
        PublisherServer(tcp_port=-1)
    with pytest.raises(ValueError):
        PublisherServer(tcp_port=70000)
    with pytest.raises(ValueError):
        PublisherServer(discovery_port=-1)
    with pytest.raises(ValueError):
        PublisherServer(max_listeners=0)
    with pytest.raises(ValueError):
        PublisherServer(heartbeat_interval_sec=0.0)


def test_publisher_discovery_ping_pong_and_bye() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # Bind a non-blocking receiver socket to observe the one-shot BYE broadcast on stop()
        bye_observer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        bye_observer.bind(("127.0.0.1", 0))
        bye_observer.setblocking(False)
        observer_port = bye_observer.getsockname()[1]

        server = PublisherServer(
            publisher_name="WORKSTATION-01",
            bind_host="127.0.0.1",
            tcp_port=0,
            discovery_port=0,
            broadcast_address="127.0.0.1",
            bye_broadcast_port=observer_port,
        )
        assert server.state is PublisherState.IDLE

        await server.start()
        try:
            assert server.state is PublisherState.PUBLISHING
            assert server.tcp_port > 0
            assert server.discovery_port > 0
            stream_id = server.stream_id
            assert stream_id is not None

            # Use Listener's discover_publishers() over loopback
            found = await discover_publishers(
                broadcast_address="127.0.0.1",
                discovery_port=server.discovery_port,
                timeout_sec=0.2,
            )
            assert len(found) == 1
            assert found[0].stream_id == str(stream_id)
            assert found[0].publisher_name == "WORKSTATION-01"
            assert found[0].platform == "windows"
            assert found[0].host == "127.0.0.1"
            assert found[0].tcp_port == server.tcp_port
            assert found[0].listeners == 0
            assert found[0].max_listeners == 5

            # Malformed discovery packets and BYE datagrams must be ignored silently
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe_sock.bind(("127.0.0.1", 0))
            probe_sock.setblocking(False)
            try:
                probe_sock.sendto(b"invalid-json", ("127.0.0.1", server.discovery_port))
                probe_sock.sendto(
                    encode_discovery(make_bye(uuid.uuid4())),
                    ("127.0.0.1", server.discovery_port),
                )
                probe_sock.sendto(
                    encode_discovery(make_discover(nonce="custom-nonce-99")),
                    ("127.0.0.1", server.discovery_port),
                )
                reply_bytes, _ = await asyncio.wait_for(
                    loop.sock_recvfrom(probe_sock, 2048),
                    timeout=0.5,
                )
                announce = decode_discovery(reply_bytes)
                assert announce["type"] == "ANNOUNCE"
                assert announce["nonce"] == "custom-nonce-99"
            finally:
                probe_sock.close()
        finally:
            await server.stop()

        assert server.state is PublisherState.IDLE
        bye_data, _ = await asyncio.wait_for(
            loop.sock_recvfrom(bye_observer, 1024),
            timeout=0.5,
        )
        bye_observer.close()
        bye_msg = decode_discovery(bye_data)
        assert bye_msg["type"] == "BYE"
        assert bye_msg["stream_id"] == str(stream_id)

    asyncio.run(_run())


def test_publisher_listener_capacity_limit_and_leave_slot_reclamation() -> None:
    async def _run() -> None:
        server = PublisherServer(
            publisher_name="StudioPC",
            bind_host="127.0.0.1",
            tcp_port=0,
            discovery_port=0,
            max_listeners=2,
            heartbeat_interval_sec=0.2,
            connection_timeout_sec=1.0,
        )
        await server.start()
        connections: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []

        try:
            # Connect 2 listeners up to max_listeners=2
            for idx in range(2):
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", server.tcp_port, limit=MAX_CONTROL_LINE
                )
                connections.append((reader, writer))
                writer.write(encode_control(make_hello(client="test", device_name=f"Client-{idx}")))
                writer.write(encode_control(make_join(uuid.uuid4(), 52000 + idx)))
                await writer.drain()
                reply = decode_control(await asyncio.wait_for(reader.readline(), timeout=1.0))
                assert reply["type"] == "JOIN_ACCEPT"
                assert reply["publisher_name"] == "StudioPC"
                assert reply["udp_port"] == 52000 + idx

            assert server.listeners_count == 2

            # 3rd listener must be rejected with JOIN_REJECT (listener_limit)
            r3, w3 = await asyncio.open_connection(
                "127.0.0.1", server.tcp_port, limit=MAX_CONTROL_LINE
            )
            try:
                w3.write(encode_control(make_hello(client="test", device_name="Client-3")))
                w3.write(encode_control(make_join(uuid.uuid4(), 52003)))
                await w3.drain()
                reject = decode_control(await asyncio.wait_for(r3.readline(), timeout=1.0))
                assert reject["type"] == "JOIN_REJECT"
                assert reject["code"] == "listener_limit"
                eof = await asyncio.wait_for(r3.readline(), timeout=1.0)
                assert eof == b""
            finally:
                w3.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(w3.wait_closed(), timeout=0.25)

            # First listener sends LEAVE -> slot frees immediately
            _, w0 = connections[0]
            w0.write(encode_control(make_leave()))
            await w0.drain()
            await _wait_until(lambda: server.listeners_count == 1)

            # Now a new listener can join cleanly
            r4, w4 = await asyncio.open_connection(
                "127.0.0.1", server.tcp_port, limit=MAX_CONTROL_LINE
            )
            connections.append((r4, w4))
            w4.write(encode_control(make_hello(client="test", device_name="Client-4")))
            w4.write(encode_control(make_join(uuid.uuid4(), 52004)))
            await w4.drain()
            accept4 = decode_control(await asyncio.wait_for(r4.readline(), timeout=1.0))
            assert accept4["type"] == "JOIN_ACCEPT"
            assert server.listeners_count == 2
        finally:
            for _, writer in connections:
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.25)
            await server.stop()

    asyncio.run(_run())


def test_publisher_evicts_silent_client_on_heartbeat_timeout() -> None:
    async def _run() -> None:
        server = PublisherServer(
            publisher_name="TimeoutTestPC",
            bind_host="127.0.0.1",
            tcp_port=0,
            discovery_port=0,
            heartbeat_interval_sec=0.05,
            connection_timeout_sec=0.18,
        )
        await server.start()
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.tcp_port, limit=MAX_CONTROL_LINE
        )
        try:
            writer.write(encode_control(make_hello(client="test", device_name="SilentClient")))
            writer.write(encode_control(make_join(uuid.uuid4(), 53000)))
            await writer.drain()
            accept = decode_control(await asyncio.wait_for(reader.readline(), timeout=1.0))
            assert accept["type"] == "JOIN_ACCEPT"
            assert server.listeners_count == 1

            # Verify server transmits periodic HEARTBEATs while client stays silent
            hb = decode_control(await asyncio.wait_for(reader.readline(), timeout=1.0))
            assert hb["type"] == "HEARTBEAT"

            # After connection_timeout_sec without client HEARTBEAT, slot is reclaimed
            await _wait_until(lambda: server.listeners_count == 0, timeout=1.0)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.25)
            await server.stop()

    asyncio.run(_run())


def test_publisher_disconnect_listener_sends_stream_stop_and_reclaims_slot() -> None:
    async def _run() -> None:
        server = PublisherServer(
            publisher_name="StudioPC",
            bind_host="127.0.0.1",
            tcp_port=0,
            discovery_port=0,
        )
        await server.start()
        client_id = str(uuid.uuid4())
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.tcp_port, limit=MAX_CONTROL_LINE
        )
        try:
            writer.write(encode_control(make_hello(client="test", device_name="KickClient")))
            writer.write(encode_control(make_join(uuid.UUID(client_id), 54000)))
            await writer.drain()
            accept = decode_control(await asyncio.wait_for(reader.readline(), timeout=1.0))
            assert accept["type"] == "JOIN_ACCEPT"
            assert server.listeners_count == 1

            # Explicitly disconnect listener via server method
            assert server.disconnect_listener(client_id) is True

            # Client should receive STREAM_STOP
            msg = decode_control(await asyncio.wait_for(reader.readline(), timeout=1.0))
            assert msg["type"] == "STREAM_STOP"
            assert msg["reason"] == "publisher_stopped"

            await _wait_until(lambda: server.listeners_count == 0)
            assert server.listeners_count == 0

            # Disconnecting non-existent client returns False
            assert server.disconnect_listener("non-existent") is False
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.25)
            await server.stop()

    asyncio.run(_run())


def test_publisher_media_fanout_and_end_to_end_listener_client_integration() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        server = PublisherServer(
            publisher_name="WindowsDesktop",
            bind_host="127.0.0.1",
            tcp_port=0,
            discovery_port=0,
            heartbeat_interval_sec=0.05,
            connection_timeout_sec=1.0,
        )
        await server.start()

        # 1. Raw UDP listener socket to inspect exact header fields
        raw_udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        raw_udp.bind(("127.0.0.1", 0))
        raw_udp.setblocking(False)
        raw_udp_port = raw_udp.getsockname()[1]

        r_raw, w_raw = await asyncio.open_connection(
            "127.0.0.1", server.tcp_port, limit=MAX_CONTROL_LINE
        )

        # 2. Full ListenerClient from audio_hub.network
        jb = JitterBuffer(target_frames=2, max_frames=10)
        listener = ListenerClient(
            jb,
            device_name="SecondWindowListener",
            heartbeat_interval_sec=0.05,
            connection_timeout_sec=1.0,
        )

        try:
            w_raw.write(encode_control(make_hello(client="raw-test", device_name="RawPeer")))
            w_raw.write(encode_control(make_join(uuid.uuid4(), raw_udp_port)))
            await w_raw.drain()
            accept_raw = decode_control(await asyncio.wait_for(r_raw.readline(), timeout=1.0))
            assert accept_raw["type"] == "JOIN_ACCEPT"

            await listener.connect("127.0.0.1", server.tcp_port)
            await _wait_until(lambda: listener.state is ListenerState.CONNECTED)
            assert server.listeners_count == 2

            # Broadcast two 5 ms PCM frames
            frame0 = b"\x01\x02\x03\x04" * (PAYLOAD_BYTES // 4)
            frame1 = b"\x05\x06\x07\x08" * (PAYLOAD_BYTES // 4)
            sent0 = server.publish_frame(frame0)
            sent1 = server.publish_frame(frame1)
            assert sent0 == 2
            assert sent1 == 2

            # Verify raw UDP datagrams received with exact sequence and timestamp_samples
            pkt0_bytes, _ = await asyncio.wait_for(
                loop.sock_recvfrom(raw_udp, 2048),
                timeout=1.0,
            )
            pkt1_bytes, _ = await asyncio.wait_for(
                loop.sock_recvfrom(raw_udp, 2048),
                timeout=1.0,
            )
            sid0, seq0, ts0, pay0 = unpack_media_header(pkt0_bytes)
            sid1, seq1, ts1, pay1 = unpack_media_header(pkt1_bytes)
            assert sid0 == server.stream_id.bytes
            assert seq0 == 0 and ts0 == 0 and bytes(pay0) == frame0
            assert sid1 == server.stream_id.bytes
            assert seq1 == 1 and ts1 == SAMPLES_PER_FRAME and bytes(pay1) == frame1

            # Verify ListenerClient transitioned to PLAYING and buffered both frames
            await _wait_until(lambda: listener.state is ListenerState.PLAYING)
            assert jb.ready is True
            assert jb.buffered_frames == 2

            status = server.status()
            assert status.packets_sent == 4
            assert status.bytes_sent == 4 * PAYLOAD_BYTES
            assert status.sequence == 2
            assert status.timestamp_samples == 2 * SAMPLES_PER_FRAME

            # Stopping Publisher sends STREAM_STOP and transitions ListenerClient to DISCONNECTED
            await server.stop()
            await _wait_until(lambda: listener.state is ListenerState.DISCONNECTED)
            assert jb.buffered_frames == 0
        finally:
            await listener.disconnect()
            w_raw.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(w_raw.wait_closed(), timeout=0.25)
            raw_udp.close()
            await server.stop()

    asyncio.run(_run())