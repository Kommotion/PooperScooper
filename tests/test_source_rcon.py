"""Source RCON packet framing and off-loop command sending."""

from __future__ import annotations

import asyncio
import struct
import time

from cogs.utils.palworld_utils.palworld_rcon.source_rcon import (
    RCONPacketType,
    RconPacket,
    SourceRcon,
)


def _packet(request_id: int, typ: RCONPacketType, body: str = "") -> bytes:
    return RconPacket(id=request_id, type=typ, body=body).pack()


def test_unpack_single_well_formed_packet():
    raw = _packet(7, RCONPacketType.SERVERDATA_RESPONSE_VALUE, "hello")
    parsed = RconPacket.unpack(raw)
    assert parsed.size is not None
    assert parsed.id == 7
    assert parsed.type == RCONPacketType.SERVERDATA_RESPONSE_VALUE.value
    assert parsed.body == "hello"


def test_unpack_does_not_bleed_into_a_second_packet():
    first = _packet(1, RCONPacketType.SERVERDATA_RESPONSE_VALUE, "")
    second = _packet(1, RCONPacketType.SERVERDATA_AUTH_RESPONSE, "")
    combined = first + second
    parsed = RconPacket.unpack(combined)
    assert parsed.id == 1
    assert parsed.type == RCONPacketType.SERVERDATA_RESPONSE_VALUE.value
    packets = RconPacket.iter_packets(combined)
    assert len(packets) == 2
    assert packets[1].type == RCONPacketType.SERVERDATA_AUTH_RESPONSE.value


def test_auth_response_accepts_concatenated_auth_packets():
    empty = _packet(1, RCONPacketType.SERVERDATA_RESPONSE_VALUE, "")
    auth = _packet(1, RCONPacketType.SERVERDATA_AUTH_RESPONSE, "")
    rcon = SourceRcon("127.0.0.1", 25575, "secret")
    assert rcon._check_auth_response_sync(empty + auth) is True
    failed = _packet(-1, RCONPacketType.SERVERDATA_AUTH_RESPONSE, "")
    assert rcon._check_auth_response_sync(empty + failed) is False


def test_send_command_does_not_block_the_event_loop():
    rcon = SourceRcon("127.0.0.1", 1, "secret")

    def hanging_send(command, args=None):
        time.sleep(0.25)
        return "ok"

    rcon._send_command_sync = hanging_send

    async def run():
        started = time.monotonic()
        task = asyncio.create_task(rcon._send_command("info"))
        await asyncio.sleep(0.05)
        mid = time.monotonic()
        # The event loop should still be able to sleep while the worker runs.
        assert mid - started < 0.2
        assert await task == "ok"

    asyncio.run(run())
