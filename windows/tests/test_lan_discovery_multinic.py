"""Regression tests for multi-interface Windows LAN discovery, IP selection, and BYE broadcast."""

from __future__ import annotations

import asyncio
import socket
import uuid
from typing import Any

import pytest

from audio_hub import network, publisher_server
from audio_hub.network import LanBroadcastTarget, discover_publishers
from audio_hub.protocol import (
    decode_discovery,
    encode_discovery,
    make_announce,
)
from audio_hub.publisher_server import PublisherServer, get_local_lan_ip


def test_get_local_lan_ip_prefers_physical_subnet_over_virtual_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_targets = [
        ("192.168.1.42", "192.168.1.255"),
        ("10.0.85.2", "10.0.85.255"),
        ("172.24.112.1", "172.24.127.255"),
    ]
    monkeypatch.setattr(publisher_server, "_enumerate_lan_ipv4_targets", lambda: fake_targets)

    assert get_local_lan_ip() == "192.168.1.42"


def test_discover_publishers_probes_all_lan_interfaces_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        stream_id = uuid.uuid4()
        probes_received: list[tuple[str, str]] = []
        loop = asyncio.get_running_loop()

        class FakePublisherResponder(asyncio.DatagramProtocol):
            def __init__(self, label: str) -> None:
                self._label = label
                self.transport: asyncio.DatagramTransport | None = None

            def connection_made(self, transport: asyncio.BaseTransport) -> None:
                assert isinstance(transport, asyncio.DatagramTransport)
                self.transport = transport

            def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
                msg = decode_discovery(data)
                if msg["type"] != "DISCOVER" or self.transport is None:
                    return
                probes_received.append((self._label, str(msg["nonce"])))
                announce = make_announce(
                    nonce=str(msg["nonce"]),
                    stream_id=stream_id,
                    publisher_name="Studio PC",
                    platform="windows",
                    tcp_port=45800,
                    listeners=1,
                    max_listeners=5,
                )
                self.transport.sendto(encode_discovery(announce), addr)

        t1, _ = await loop.create_datagram_endpoint(
            lambda: FakePublisherResponder("nic1"),
            local_addr=("127.0.0.1", 0),
        )
        t2, _ = await loop.create_datagram_endpoint(
            lambda: FakePublisherResponder("nic2"),
            local_addr=("127.0.0.1", 0),
        )

        try:
            port1 = int(t1.get_extra_info("sockname")[1])
            port2 = int(t2.get_extra_info("sockname")[1])

            sent_destinations: list[tuple[str, int]] = []
            orig_create = loop.create_datagram_endpoint

            async def spy_create_datagram_endpoint(protocol_factory, local_addr=None, **kwargs):
                transport, proto = await orig_create(protocol_factory, local_addr=local_addr, **kwargs)
                orig_sendto = transport.sendto

                def wrapped_sendto(data: bytes, addr=None):
                    if addr is not None:
                        sent_destinations.append(addr)
                        if addr[0] == "192.168.1.255":
                            return orig_sendto(data, ("127.0.0.1", port1))
                        if addr[0] == "10.0.0.255":
                            return orig_sendto(data, ("127.0.0.1", port2))
                    return orig_sendto(data, addr)

                transport.sendto = wrapped_sendto  # type: ignore[method-assign]
                return transport, proto

            monkeypatch.setattr(
                network,
                "get_lan_broadcast_targets",
                lambda: [
                    LanBroadcastTarget(local_ip="127.0.0.1", broadcast_ip="192.168.1.255"),
                    LanBroadcastTarget(local_ip="127.0.0.1", broadcast_ip="10.0.0.255"),
                ],
            )
            monkeypatch.setattr(loop, "create_datagram_endpoint", spy_create_datagram_endpoint)

            found = await discover_publishers(discovery_port=45801, timeout_sec=0.15)

            assert any(dst[0] == "192.168.1.255" for dst in sent_destinations)
            assert any(dst[0] == "10.0.0.255" for dst in sent_destinations)
            assert {label for label, _ in probes_received} == {"nic1", "nic2"}
            assert len(found) == 1
            assert found[0].stream_id == str(stream_id)
            assert found[0].publisher_name == "Studio PC"
        finally:
            t1.close()
            t2.close()

    asyncio.run(_run())


def test_publisher_server_stop_sends_bye_to_all_lan_interfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        received_byes: list[dict[str, object]] = []
        sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sink.bind(("127.0.0.1", 0))
        sink.settimeout(0.5)
        sink_port = sink.getsockname()[1]

        routed_targets: list[tuple[str, int]] = []
        orig_socket = publisher_server.socket.socket

        class SpyUdpSocket:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._sock = orig_socket(*args, **kwargs)

            def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
                routed_targets.append(addr)
                if addr[0] in ("192.168.1.255", "255.255.255.255"):
                    return self._sock.sendto(data, ("127.0.0.1", sink_port))
                return len(data)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._sock, name)

        monkeypatch.setattr(
            publisher_server,
            "_enumerate_lan_ipv4_targets",
            lambda: [("127.0.0.1", "192.168.1.255")],
        )
        monkeypatch.setattr(publisher_server.socket, "socket", SpyUdpSocket)

        server = PublisherServer(
            publisher_name="Test Publisher",
            bind_host="127.0.0.1",
            tcp_port=0,
            discovery_port=0,
            bye_broadcast_port=sink_port,
        )
        try:
            await server.start()
            expected_stream_id = str(server.stream_id)
            await server.stop()

            while True:
                try:
                    data, _ = sink.recvfrom(1024)
                    received_byes.append(decode_discovery(data))
                except TimeoutError:
                    break

            assert any(dst == ("192.168.1.255", sink_port) for dst in routed_targets)
            assert any(
                msg.get("type") == "BYE" and msg.get("stream_id") == expected_stream_id
                for msg in received_byes
            )
        finally:
            sink.close()

    asyncio.run(_run())