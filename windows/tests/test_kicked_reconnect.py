import asyncio
import uuid
import pytest
from audio_hub.audio import JitterBuffer
from audio_hub.network import ListenerClient, ListenerState
from tests.test_network import MockPublisherServer, _wait_for_state

def test_listener_kicked_disables_auto_reconnect() -> None:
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
            assert client.auto_reconnect is True

            # Publisher sends STREAM_STOP with reason = "publisher_kicked"
            await server.send_stream_stop("publisher_kicked")
            await _wait_for_state(client, ListenerState.DISCONNECTED)
            
            # Auto-reconnect must be disabled so it doesn't reconnect back
            assert client.auto_reconnect is False
        finally:
            await client.disconnect()
            await server.stop()

    asyncio.run(_run())
