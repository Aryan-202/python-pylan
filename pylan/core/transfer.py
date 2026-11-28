"""Core async file transfer logic with framing, integrity, and cleanup."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional

from pylan.core.protocol import (
    MAX_FRAME_SIZE,
    MSG_TYPE_TRANSFER_ACCEPT,
    MSG_TYPE_TRANSFER_CHUNK,
    MSG_TYPE_TRANSFER_COMPLETE,
    MSG_TYPE_TRANSFER_REJECT,
    MSG_TYPE_TRANSFER_REQUEST,
    pack_message,
    read_frame,
)
from pylan.errors import ChecksumMismatchError, TransferError

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE: int = 64 * 1024
DEFAULT_TRANSFER_TIMEOUT: float = 10.0
DEFAULT_HANDSHAKE_TIMEOUT: float = 15.0

ProgressCallback = Callable[[int, int], None]


@dataclass(frozen=True)
class TransferMetadata:
    """Validated metadata parsed from an incoming transfer request."""

    file_name: str
    file_size: Optional[int]
    sha256: Optional[str] = None
    sender_alias: Optional[str] = None


@dataclass(frozen=True)
class TransferResult:
    """Outcome summary returned by core send and receive operations."""

    accepted: bool
    file_name: str
    file_size: int
    bytes_transferred: int
    sha256: str
    file_path: Optional[Path] = None
    rejection_reason: Optional[str] = None
    unexpected_response_type: Optional[int] = None


def compute_file_sha256(
    file_path: str | Path,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> str:
    """Compute the lowercase hexadecimal SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as file_obj:
        while chunk := file_obj.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


def sanitize_filename(
    raw_name: str,
    default: str = "unnamed_transfer",
) -> str:
    """Strip directory traversal components and return a safe base name."""
    cleaned = raw_name.replace("\x00", "").replace("\\", "/")
    candidate = Path(cleaned).name
    if not candidate or candidate in (".", ".."):
        return default
    return candidate


def _part_path_for(target_path: Path) -> Path:
    """Return the temporary ``.part`` path associated with ``target_path``."""
    return target_path.with_suffix(target_path.suffix + ".part")


def resolve_unique_path(directory: str | Path, file_name: str) -> Path:
    """Return a non-colliding path in ``directory`` with ``(1)``, ``(2)``."""
    out_dir = Path(directory)
    safe_name = sanitize_filename(file_name)
    candidate = out_dir / safe_name
    if not candidate.exists() and not _part_path_for(candidate).exists():
        return candidate

    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        numbered = out_dir / f"{stem} ({counter}){suffix}"
        if not numbered.exists() and not _part_path_for(numbered).exists():
            return numbered
        counter += 1


def _validate_sha256(raw_digest: Any) -> str:
    """Validate and normalize a hexadecimal SHA-256 digest string."""
    if (
        not isinstance(raw_digest, str)
        or len(raw_digest) != 64
        or not all(ch in "0123456789abcdefABCDEF" for ch in raw_digest)
    ):
        raise ValueError("Invalid sha256 digest in transfer metadata.")
    return raw_digest.lower()


def parse_transfer_request(
    initial_body: bytes,
    default_name: str = "unnamed_transfer",
) -> TransferMetadata:
    """Parse and validate a JSON ``MSG_TYPE_TRANSFER_REQUEST`` body.

    Args:
        initial_body: Raw UTF-8 JSON payload from the transfer request frame.
        default_name: Fallback file name when none is supplied.

    Returns:
        A validated :class:`TransferMetadata` instance.

    Raises:
        ValueError: If the payload is not a JSON object or has invalid fields.
        UnicodeDecodeError: If ``initial_body`` is not valid UTF-8.
        json.JSONDecodeError: If ``initial_body`` is not valid JSON.
    """
    meta: Any = json.loads(initial_body.decode("utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("Transfer metadata must be a JSON object.")

    raw_name = meta.get("file_name")
    file_name = (
        sanitize_filename(raw_name, default=default_name)
        if isinstance(raw_name, str)
        else default_name
    )

    raw_size = meta.get("file_size")
    file_size: Optional[int] = None
    if raw_size is not None:
        if isinstance(raw_size, bool) or not isinstance(raw_size, int):
            raise ValueError("Invalid file_size in transfer metadata.")
        if raw_size < 0:
            raise ValueError("file_size cannot be negative.")
        file_size = raw_size

    raw_sha256 = meta.get("sha256")
    sha256 = _validate_sha256(raw_sha256) if raw_sha256 is not None else None

    raw_alias = meta.get("alias")
    sender_alias = str(raw_alias) if raw_alias is not None else None

    return TransferMetadata(
        file_name=file_name,
        file_size=file_size,
        sha256=sha256,
        sender_alias=sender_alias,
    )


async def send_file(
    host: str,
    port: int,
    file_path: str | Path,
    *,
    sender_alias: Optional[str] = None,
    timeout: float = DEFAULT_TRANSFER_TIMEOUT,
    handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    max_frame_size: int = MAX_FRAME_SIZE,
    on_progress: Optional[ProgressCallback] = None,
) -> TransferResult:
    """Connect to a remote PyLan receiver and stream a file over TCP.

    Args:
        host: Destination IPv4 address or hostname.
        port: Destination TCP port.
        file_path: Local path to the regular file to transmit.
        sender_alias: Optional sender display alias sent in request metadata.
        timeout: TCP connection timeout in seconds.
        handshake_timeout: Timeout in seconds for reading the receiver's
            accept/reject response frame.
        chunk_size: Maximum payload bytes per ``MSG_TYPE_TRANSFER_CHUNK``
            frame.
        max_frame_size: Maximum control response frame size accepted.
        on_progress: Optional callback invoked as
            ``(bytes_sent, total_bytes)``.

    Returns:
        A :class:`TransferResult` describing whether the transfer was accepted
        and the number of bytes transmitted.

    Raises:
        FileNotFoundError: If ``file_path`` does not point to a regular file.
        ConnectionError: If connecting fails or the peer disconnects
            mid-stream.
        PayloadTooLargeError: If the receiver sends an oversized response
            frame.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    file_name = path.name
    file_size = path.stat().st_size

    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise ConnectionError(
            f"Could not connect to {host}:{port}: {exc}"
        ) from exc

    try:
        request_payload: dict[str, Any] = {
            "file_name": file_name,
            "file_size": file_size,
        }
        if sender_alias is not None:
            request_payload["alias"] = sender_alias

        writer.write(pack_message(MSG_TYPE_TRANSFER_REQUEST, request_payload))
        await writer.drain()

        msg_type, body = await read_frame(
            reader,
            max_frame_size=max_frame_size,
            timeout=handshake_timeout,
        )

        if msg_type != MSG_TYPE_TRANSFER_ACCEPT:
            reason: Optional[str] = None
            if msg_type == MSG_TYPE_TRANSFER_REJECT:
                reason = "rejected by receiver"
                try:
                    response = json.loads(body.decode("utf-8"))
                    if isinstance(response, dict):
                        reason = str(response.get("reason", "unknown"))
                except Exception:
                    pass
            return TransferResult(
                accepted=False,
                file_name=file_name,
                file_size=file_size,
                bytes_transferred=0,
                sha256="",
                file_path=path,
                rejection_reason=reason,
                unexpected_response_type=(
                    None if msg_type == MSG_TYPE_TRANSFER_REJECT else msg_type
                ),
            )

        sent_bytes = 0
        hasher = hashlib.sha256()
        with open(path, "rb") as file_obj:
            while chunk := file_obj.read(chunk_size):
                hasher.update(chunk)
                writer.write(pack_message(MSG_TYPE_TRANSFER_CHUNK, chunk))
                await writer.drain()
                sent_bytes += len(chunk)
                if on_progress is not None:
                    on_progress(sent_bytes, file_size)

        sha256 = hasher.hexdigest()
        writer.write(
            pack_message(MSG_TYPE_TRANSFER_COMPLETE, {"sha256": sha256})
        )
        await writer.drain()

        return TransferResult(
            accepted=True,
            file_name=file_name,
            file_size=file_size,
            bytes_transferred=sent_bytes,
            sha256=sha256,
            file_path=path,
        )
    except (asyncio.IncompleteReadError, ConnectionResetError) as exc:
        raise ConnectionError(
            "Peer disconnected prematurely during transfer."
        ) from exc
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def receive_file(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    output_dir: str | Path,
    metadata: TransferMetadata,
    *,
    max_frame_size: int = MAX_FRAME_SIZE,
    on_progress: Optional[ProgressCallback] = None,
) -> TransferResult:
    """Accept an incoming file transfer, verify integrity, and save atomically.

    Writes incoming chunks into a temporary ``.part`` file, cleans it up if any
    framing, I/O, size, or SHA-256 verification error occurs, and atomically
    moves the completed file to a collision-safe target path via
    :func:`os.replace`.

    Args:
        reader: Stream reader connected to the sending peer.
        writer: Stream writer connected to the sending peer.
        output_dir: Target directory where the received file will be stored.
        metadata: Validated metadata from the initial transfer request.
        max_frame_size: Maximum payload size allowed per incoming frame.
        on_progress: Optional callback invoked as
            ``(bytes_received, expected_total_bytes)``.

    Returns:
        A :class:`TransferResult` pointing to the saved file and SHA-256
        digest.

    Raises:
        PayloadTooLargeError: If an incoming frame exceeds ``max_frame_size``.
        ChecksumMismatchError: If the computed SHA-256 digest does not match
            the expected digest.
        TransferError: If an unexpected frame type or size mismatch occurs.
        asyncio.IncompleteReadError: If the sender disconnects prematurely.
    """
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target_path = resolve_unique_path(out_dir, metadata.file_name)
    part_path = _part_path_for(target_path)

    writer.write(pack_message(MSG_TYPE_TRANSFER_ACCEPT, {}))
    await writer.drain()

    hasher = hashlib.sha256()
    received_bytes = 0
    expected_total = metadata.file_size or 0
    complete_sha256: Optional[str] = None
    completed = False
    renamed = False

    try:
        with open(part_path, "wb") as out_file:
            while True:
                msg_type, body = await read_frame(
                    reader,
                    max_frame_size=max_frame_size,
                )
                if msg_type == MSG_TYPE_TRANSFER_CHUNK:
                    out_file.write(body)
                    hasher.update(body)
                    received_bytes += len(body)
                    if on_progress is not None:
                        on_progress(received_bytes, expected_total)
                elif msg_type == MSG_TYPE_TRANSFER_COMPLETE:
                    if body:
                        try:
                            complete_meta = json.loads(body.decode("utf-8"))
                        except Exception:
                            complete_meta = None
                        if isinstance(complete_meta, dict):
                            raw_complete_sha = complete_meta.get("sha256")
                            if raw_complete_sha is not None:
                                complete_sha256 = _validate_sha256(
                                    raw_complete_sha
                                )
                    completed = True
                    break
                else:
                    raise TransferError(
                        f"Unexpected transfer message type: {msg_type}"
                    )

        if not completed:
            raise TransferError("Transfer did not complete cleanly.")

        if (
            metadata.file_size is not None
            and received_bytes != metadata.file_size
        ):
            raise TransferError(
                f"Transfer size mismatch: expected {metadata.file_size} "
                f"bytes, received {received_bytes} bytes."
            )

        actual_sha256 = hasher.hexdigest()
        for expected_sha in (metadata.sha256, complete_sha256):
            if expected_sha is not None and actual_sha256 != expected_sha:
                raise ChecksumMismatchError(
                    f"SHA-256 mismatch for '{metadata.file_name}': "
                    f"expected {expected_sha}, got {actual_sha256}."
                )

        if target_path.exists():
            target_path = resolve_unique_path(out_dir, metadata.file_name)
        os.replace(part_path, target_path)
        renamed = True

        return TransferResult(
            accepted=True,
            file_name=target_path.name,
            file_size=received_bytes,
            bytes_transferred=received_bytes,
            sha256=actual_sha256,
            file_path=target_path,
        )
    finally:
        if not renamed:
            part_path.unlink(missing_ok=True)
