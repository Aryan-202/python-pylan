"""Module for framing network messages with a binary header and variable
payload.

This module provides utility functions to pack structured message data (either
JSON-serializable dictionaries or raw bytes) along with a fixed-size binary
header, and to unpack the header back into its component metadata values.
"""

import asyncio
import json
import struct
from typing import Optional

from pylan.errors import PayloadTooLargeError

# "!BI" translates to:
# ! = Network byte order (Big-endian)
# B = 1-byte unsigned char (Message Type)
# I = 4-byte unsigned int (Payload Length)
HEADER_FORMAT = "!BI"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)
MAX_FRAME_SIZE: int = 10 * 1024 * 1024  # 10 MB limit for control/chunk frames

MSG_TYPE_TRANSFER_REQUEST = 20
MSG_TYPE_TRANSFER_ACCEPT = 21
MSG_TYPE_TRANSFER_REJECT = 22
MSG_TYPE_TRANSFER_CHUNK = 23
MSG_TYPE_TRANSFER_COMPLETE = 24


def pack_message(msg_type: int, payload: dict | bytes) -> bytes:
    """Serializes a payload and prepends a fixed-size binary header.

    Args:
        msg_type: An integer representing the application-defined message type.
        payload: The message body, which can be either a Python dictionary
            (will be converted to JSON bytes) or raw bytes.

    Returns:
        A bytes object containing the packed header immediately followed by
        the serialized payload bytes.

    Raises:
        TypeError: If the payload is neither a dictionary nor a bytes object.
    """
    if isinstance(payload, dict):
        payload_bytes = json.dumps(payload).encode("utf-8")
    elif isinstance(payload, bytes):
        payload_bytes = payload
    else:
        raise TypeError(f"Unsupported payload type: {type(payload)}")

    payload_length = len(payload_bytes)

    header = struct.pack(HEADER_FORMAT, msg_type, payload_length)

    return header + payload_bytes


def unpack_header(header_bytes: bytes) -> tuple[int, int]:
    """Unpacks a raw byte stream into message metadata values.

    Args:
        header_bytes: A bytes object of exact length `HEADER_SIZE` (5 bytes).

    Returns:
        A tuple containing:
            - msg_type (int): The application-defined message identifier.
            - payload_length (int): The length of the upcoming payload in
            bytes.

    Raises:
        struct.error: If `header_bytes` is not exactly equal to `HEADER_SIZE`.
    """
    msg_type, payload_length = struct.unpack(HEADER_FORMAT, header_bytes)
    return msg_type, payload_length


async def read_frame(
    reader: asyncio.StreamReader,
    *,
    max_frame_size: int = MAX_FRAME_SIZE,
    timeout: Optional[float] = None,
) -> tuple[int, bytes]:
    """Read and validate a single length-prefixed frame from an async stream.

    Validates the declared payload length against ``max_frame_size`` before
    allocating memory or reading the frame body.

    Args:
        reader: Connected :class:`asyncio.StreamReader` to read from.
        max_frame_size: Maximum allowed payload length in bytes. Defaults to
            :data:`MAX_FRAME_SIZE`.
        timeout: Optional timeout in seconds applied to each stream read.

    Returns:
        A tuple containing ``(msg_type, body_bytes)``.

    Raises:
        ValueError: If ``max_frame_size`` is negative.
        PayloadTooLargeError: If the declared payload length exceeds
            ``max_frame_size``.
        asyncio.IncompleteReadError: If EOF is reached before the full frame is
            received.
        asyncio.TimeoutError: If ``timeout`` expires while waiting for data.
    """
    if max_frame_size < 0:
        raise ValueError("max_frame_size must be non-negative.")

    header_coro = reader.readexactly(HEADER_SIZE)
    header_bytes = (
        await asyncio.wait_for(header_coro, timeout=timeout)
        if timeout is not None
        else await header_coro
    )
    msg_type, payload_length = unpack_header(header_bytes)

    if payload_length > max_frame_size:
        raise PayloadTooLargeError(
            f"Frame payload length {payload_length} exceeds maximum allowed "
            f"size ({max_frame_size} bytes).",
            payload_length=payload_length,
            max_frame_size=max_frame_size,
        )

    body_coro = reader.readexactly(payload_length)
    body_bytes = (
        await asyncio.wait_for(body_coro, timeout=timeout)
        if timeout is not None
        else await body_coro
    )
    return msg_type, body_bytes
