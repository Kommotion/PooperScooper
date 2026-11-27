"""Utility for server administration via source rcon."""

from __future__ import annotations

import asyncio
import socket
import struct
import time
from dataclasses import dataclass
from enum import Enum

from loguru import logger

SOCKET_TIMEOUT = 10.0
MAX_PACKET_SIZE = 4096 * 16


class RCONPacketType(Enum):
    SERVERDATA_AUTH = 3
    SERVERDATA_AUTH_RESPONSE = 2
    SERVERDATA_EXECCOMMAND = 2
    SERVERDATA_RESPONSE_VALUE = 0


@dataclass
class RconPacket:
    # https://developer.valvesoftware.com/wiki/Source_RCON_Protocol#Basic_Packet_Structure
    size: int = None
    id: int = None
    type: RCONPacketType = None
    body: str = None
    terminator: bytes = b"\x00"
    RCON_PACKET_HEADER_LENGTH: int = 12
    RCON_PACKET_TERMINATOR_LENGTH: int = 2

    def pack(self):
        body_encoded = (
            self.body.encode("ascii") + self.terminator
        )  # The packet body field is a null-terminated string encoded in ASCII
        # size is the number of bytes after the size field: id + type + body + 2 nulls.
        self.size = 8 + len(body_encoded) + 1
        return (
            struct.pack("<iii", self.size, self.id, self.type.value)
            + body_encoded
            + self.terminator
        )

    @staticmethod
    def unpack(packet: bytes):
        """Parse one Source RCON packet, framed on the little-endian size field."""
        if len(packet) < 4:
            return RconPacket(size=None, id=None, type=None, body="Invalid packet")
        size = struct.unpack("<i", packet[:4])[0]
        needed = 4 + size
        if size < 10 or len(packet) < needed:
            return RconPacket(size=None, id=None, type=None, body="Invalid packet")
        request_id, typ = struct.unpack("<ii", packet[4:12])
        body_bytes = packet[12:needed - 2]
        body = body_bytes.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        return RconPacket(size=size, id=request_id, type=typ, body=body)

    @staticmethod
    def iter_packets(buffer: bytes) -> list["RconPacket"]:
        """Split a concatenated buffer into framed packets."""
        packets: list[RconPacket] = []
        offset = 0
        while offset + 4 <= len(buffer):
            size = struct.unpack("<i", buffer[offset:offset + 4])[0]
            needed = 4 + size
            if size < 10 or offset + needed > len(buffer):
                break
            packets.append(RconPacket.unpack(buffer[offset:offset + needed]))
            offset += needed
        return packets


def _recv_exact(sock: socket.socket, length: int) -> bytes:
    chunks = b""
    while len(chunks) < length:
        part = sock.recv(length - len(chunks))
        if not part:
            break
        chunks += part
    return chunks


def receive_packet(sock: socket.socket) -> bytes:
    """Read one size-framed Source RCON packet from the socket."""
    header = _recv_exact(sock, 4)
    if len(header) < 4:
        return header
    size = struct.unpack("<i", header)[0]
    if size < 10 or size > MAX_PACKET_SIZE:
        return header
    rest = _recv_exact(sock, size)
    return header + rest


class SourceRcon:
    def __init__(self, server_ip: str, rcon_port: int, rcon_password: str) -> None:
        self.SERVER_IP = server_ip
        self.RCON_PORT = rcon_port
        self.RCON_PASSWORD = rcon_password

        self.AUTH_FAILED_RESPONSE = -1

    def _packet_type_value(self, packet: RconPacket):
        typ = packet.type
        if isinstance(typ, RCONPacketType):
            return typ.value
        return typ

    async def create_packet(
        self,
        command: str,
        request_id: int = 1,
        type: RCONPacketType = RCONPacketType.SERVERDATA_EXECCOMMAND,
    ) -> bytes:
        packet = RconPacket(id=request_id, type=type, body=command)
        final_packet = packet.pack()

        logger.debug(f"Final packet: {final_packet}")
        return final_packet

    def _receive_all_sync(self, sock: socket.socket, bytes_in: int = 4096) -> bytes:
        # Kept for compatibility; framed receive is preferred.
        response = b""
        while True:
            try:
                part = sock.recv(bytes_in)
                if not part:
                    break
                response += part
                if len(part) < bytes_in:
                    break
            except socket.error as e:
                logger.error(f"Error receiving data: {e}")
                break
        return response

    async def receive_all(self, sock: socket.socket, bytes_in: int = 4096) -> bytes:
        return await asyncio.to_thread(self._receive_all_sync, sock, bytes_in)

    def _check_auth_response_sync(self, auth_response_packet: bytes) -> bool:
        packets = RconPacket.iter_packets(auth_response_packet)
        if not packets:
            packets = [RconPacket.unpack(auth_response_packet)]
        for unpacked_packet in packets:
            if unpacked_packet.size is None:
                continue
            if self._packet_type_value(unpacked_packet) != RCONPacketType.SERVERDATA_AUTH_RESPONSE.value:
                continue
            return unpacked_packet.id != self.AUTH_FAILED_RESPONSE
        logger.error("Invalid response or wrong packet type.")
        return False

    async def check_auth_response(self, auth_response_packet: bytes) -> bool:
        return self._check_auth_response_sync(auth_response_packet)

    def _auth_to_rcon_sync(self, sock: socket.socket) -> bool:
        logger.debug("Authenticating to server rcon before sending command.")
        packet = RconPacket(id=1, type=RCONPacketType.SERVERDATA_AUTH, body=self.RCON_PASSWORD)
        sock.sendall(packet.pack())

        collected = b""
        for _ in range(8):
            raw = receive_packet(sock)
            if not raw:
                break
            collected += raw
            if self._check_auth_response_sync(collected):
                logger.debug("rcon authentication successful.")
                return True
            packets = RconPacket.iter_packets(collected)
            for item in packets:
                if (
                    item.size is not None
                    and self._packet_type_value(item) == RCONPacketType.SERVERDATA_AUTH_RESPONSE.value
                    and item.id == self.AUTH_FAILED_RESPONSE
                ):
                    logger.error("rcon authentication failed.")
                    return False
        logger.error("rcon authentication failed.")
        return False

    async def auth_to_rcon(self, socket: socket.socket) -> bool:
        return await asyncio.to_thread(self._auth_to_rcon_sync, socket)

    def _establish_connection_sync(self, sock: socket.socket) -> bool:
        tries = 0
        max_tries = 5
        while tries < max_tries:
            try:
                sock.settimeout(SOCKET_TIMEOUT)
                sock.connect((self.SERVER_IP, self.RCON_PORT))
                logger.debug("Socket connection successful.")
                return True
            except Exception as e:
                logger.error(f"Failed to connect to socket. Error: {e}")
                tries += 1
                if tries < max_tries:
                    # This sync helper is always run in a worker thread.
                    time.sleep(1)
        return False

    async def establish_connection(self, socket: socket.socket) -> bool:
        return await asyncio.to_thread(self._establish_connection_sync, socket)

    def _execute_command_sync(self, sock: socket.socket, command: str) -> str:
        packet = RconPacket(id=1, type=RCONPacketType.SERVERDATA_EXECCOMMAND, body=command)
        sock.sendall(packet.pack())
        raw = receive_packet(sock)
        unpacked_packet = RconPacket.unpack(raw)
        logger.debug(f"Command response: {unpacked_packet.body}")
        return unpacked_packet.body

    async def execute_command(self, socket: socket.socket, command: str) -> str:
        return await asyncio.to_thread(self._execute_command_sync, socket, command)

    def _send_command_sync(self, command: str, args: list | None = None) -> str:
        args = args or []
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(SOCKET_TIMEOUT)
            if not self._establish_connection_sync(sock):
                return "Failed to establish connection."

            if not self._auth_to_rcon_sync(sock):
                return "Authentication failed. not running command."

            # if command == "broadcast", replace spaces with \x1F in args[0](broadcast message string expected) to create fake spaces.
            if command.lower() == "broadcast":
                command = command + " " + args[0].replace(" ", "\x1F")
            else:
                command = command + " " + " ".join(args)

            logger.debug(f"Sending command: {command}")
            return self._execute_command_sync(sock, command)

    async def _send_command(self, command: str, args: list = []) -> str:
        return await asyncio.to_thread(self._send_command_sync, command, args)

    async def send_command(self, command: str, args: list = []) -> str:
        tries = 0
        max_tries = 5
        response = None

        while tries < max_tries:
            try:
                response = await asyncio.wait_for(
                    self._send_command(command, args),
                    timeout=SOCKET_TIMEOUT * 8,
                )
            except asyncio.TimeoutError:
                logger.debug("rcon command timed out. Retrying in 5 seconds")
                await asyncio.sleep(5)
                tries += 1
                response = "Failed to establish connection."
                continue
            if response == "Failed to establish connection.":
                logger.debug("Failed to establish connection. Retrying in 5 seconds")
                await asyncio.sleep(5)
                tries += 1
            else:
                return response
        return response
