"""Unit tests for core file transfer framing, integrity, and atomic writes."""

import asyncio
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pylan.core.protocol import (
    HEADER_FORMAT,
    HEADER_SIZE,
    MAX_FRAME_SIZE,
    MSG_TYPE_TRANSFER_ACCEPT,
    MSG_TYPE_TRANSFER_CHUNK,
    MSG_TYPE_TRANSFER_COMPLETE,
    MSG_TYPE_TRANSFER_REQUEST,
    pack_message,
    unpack_header,
)
from pylan.core.transfer import (
    TransferMetadata,
    compute_file_sha256,
    parse_transfer_request,
    receive_file,
    resolve_unique_path,
    sanitize_filename,
    send_file,
)
from pylan.errors import (
    ChecksumMismatchError,
    PayloadTooLargeError,
    TransferError,
)


def make_writer() -> Mock:
    """Create a mock asyncio StreamWriter."""
    writer = Mock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    return writer


class TestTransferHelpers(unittest.TestCase):
    """Verify filename sanitization, collisions, and request parsing."""

    def test_sanitize_filename_strips_traversal(self) -> None:
        """Strip POSIX and Windows paths and reject dot names."""
        self.assertEqual(sanitize_filename("../../secret.txt"), "secret.txt")
        self.assertEqual(
            sanitize_filename("C:\\Users\\alice\\notes.txt"), "notes.txt"
        )
        self.assertEqual(sanitize_filename(".."), "unnamed_transfer")
        self.assertEqual(sanitize_filename(""), "unnamed_transfer")

    def test_resolve_unique_path_appends_incrementing_suffix(self) -> None:
        """Append (1), (2), ... when target or .part files already exist."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            first = resolve_unique_path(base, "report.txt")
            self.assertEqual(first, base / "report.txt")

            first.write_bytes(b"existing")
            second = resolve_unique_path(base, "report.txt")
            self.assertEqual(second, base / "report (1).txt")

            (base / "report (1).txt.part").write_bytes(b"in-progress")
            third = resolve_unique_path(base, "report.txt")
            self.assertEqual(third, base / "report (2).txt")

    def test_parse_transfer_request_validates_fields(self) -> None:
        """Reject invalid JSON, negative sizes, and bad SHA-256 values."""
        valid_sha = "A" * 64
        meta = parse_transfer_request(
            json.dumps(
                {
                    "file_name": "../doc.pdf",
                    "file_size": 128,
                    "sha256": valid_sha,
                    "alias": "Laptop",
                }
            ).encode("utf-8")
        )
        self.assertEqual(meta.file_name, "doc.pdf")
        self.assertEqual(meta.file_size, 128)
        self.assertEqual(meta.sha256, "a" * 64)
        self.assertEqual(meta.sender_alias, "Laptop")

        with self.assertRaises(ValueError):
            parse_transfer_request(b"[]")
        with self.assertRaises(ValueError):
            parse_transfer_request(json.dumps({"file_size": -1}).encode())
        with self.assertRaises(ValueError):
            parse_transfer_request(json.dumps({"sha256": "not-hex"}).encode())


class TestTransferAsync(unittest.IsolatedAsyncioTestCase):
    """Verify send_file and receive_file streaming, integrity, and cleanup."""

    async def test_send_file_reports_progress_and_sha256(self) -> None:
        """Stream chunks, invoke on_progress, and send sha256 on finish."""
        content = b"hello world!" * 20
        expected_sha = hashlib.sha256(content).hexdigest()
        reader = asyncio.StreamReader()
        reader.feed_data(pack_message(MSG_TYPE_TRANSFER_ACCEPT, {}))
        writer = make_writer()
        progress_updates: list[tuple[int, int]] = []

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "greeting.txt"
            src.write_bytes(content)

            with patch(
                "pylan.core.transfer.asyncio.open_connection",
                new=AsyncMock(return_value=(reader, writer)),
            ):
                result = await send_file(
                    "192.0.2.10",
                    44000,
                    src,
                    chunk_size=64,
                    on_progress=lambda sent, total: progress_updates.append(
                        (sent, total)
                    ),
                )

        self.assertTrue(result.accepted)
        self.assertEqual(result.bytes_transferred, len(content))
        self.assertEqual(result.sha256, expected_sha)
        self.assertEqual(progress_updates[-1], (len(content), len(content)))

        complete_frame = writer.write.call_args_list[-1].args[0]
        msg_type, body_len = unpack_header(complete_frame[:HEADER_SIZE])
        self.assertEqual(msg_type, MSG_TYPE_TRANSFER_COMPLETE)
        complete_body = json.loads(
            complete_frame[HEADER_SIZE:HEADER_SIZE + body_len]
        )
        self.assertEqual(complete_body, {"sha256": expected_sha})

    async def test_send_file_rejects_oversized_response_frame(self) -> None:
        """Abort before allocating when receiver sends an oversized header."""
        reader = asyncio.StreamReader()
        reader.feed_data(
            struct.pack(HEADER_FORMAT, MSG_TYPE_TRANSFER_ACCEPT, 0xFFFFFFFF)
        )
        writer = make_writer()

        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "small.bin"
            src.write_bytes(b"abc")
            with patch(
                "pylan.core.transfer.asyncio.open_connection",
                new=AsyncMock(return_value=(reader, writer)),
            ):
                with self.assertRaises(PayloadTooLargeError):
                    await send_file("192.0.2.10", 44000, src)

        writer.close.assert_called_once()

    async def test_receive_file_atomic_write_and_collision_rename(
        self,
    ) -> None:
        """Write to .part, check SHA-256, and avoid overwriting files."""
        payload = b"important payload bytes"
        sha = hashlib.sha256(payload).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            existing = out_dir / "data.bin"
            existing.write_bytes(b"original content")

            reader = asyncio.StreamReader()
            reader.feed_data(
                pack_message(MSG_TYPE_TRANSFER_CHUNK, payload[:10])
                + pack_message(MSG_TYPE_TRANSFER_CHUNK, payload[10:])
                + pack_message(MSG_TYPE_TRANSFER_COMPLETE, {"sha256": sha})
            )
            writer = make_writer()
            progress: list[tuple[int, int]] = []

            result = await receive_file(
                reader,
                writer,
                out_dir,
                TransferMetadata(
                    file_name="data.bin",
                    file_size=len(payload),
                    sha256=sha,
                ),
                on_progress=lambda rec, tot: progress.append((rec, tot)),
            )

            self.assertEqual(existing.read_bytes(), b"original content")
            saved = out_dir / "data (1).bin"
            self.assertEqual(result.file_path, saved)
            self.assertEqual(saved.read_bytes(), payload)
            self.assertEqual(compute_file_sha256(saved), sha)
            self.assertFalse((out_dir / "data (1).bin.part").exists())
            self.assertEqual(progress[-1], (len(payload), len(payload)))

    async def test_receive_file_cleans_part_file_on_checksum_mismatch(
        self,
    ) -> None:
        """Delete .part file and raise ChecksumMismatchError on bad digest."""
        payload = b"corrupted payload"
        wrong_sha = "0" * 64
        reader = asyncio.StreamReader()
        reader.feed_data(
            pack_message(MSG_TYPE_TRANSFER_CHUNK, payload)
            + pack_message(MSG_TYPE_TRANSFER_COMPLETE, {"sha256": wrong_sha})
        )
        writer = make_writer()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            with self.assertRaises(ChecksumMismatchError):
                await receive_file(
                    reader,
                    writer,
                    out_dir,
                    TransferMetadata(
                        file_name="bad.bin",
                        file_size=len(payload),
                    ),
                )
            self.assertEqual(list(out_dir.iterdir()), [])

    async def test_receive_file_cleans_part_file_on_incomplete_stream(
        self,
    ) -> None:
        """Delete .part file when the sender disconnects before completion."""
        reader = asyncio.StreamReader()
        reader.feed_data(pack_message(MSG_TYPE_TRANSFER_CHUNK, b"partial"))
        reader.feed_eof()
        writer = make_writer()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            with self.assertRaises(asyncio.IncompleteReadError):
                await receive_file(
                    reader,
                    writer,
                    out_dir,
                    TransferMetadata(file_name="dropped.bin", file_size=100),
                )
            self.assertEqual(list(out_dir.iterdir()), [])

    async def test_receive_file_rejects_oversized_chunk_and_cleans_part(
        self,
    ) -> None:
        """Raise PayloadTooLargeError before allocating and delete .part."""
        reader = asyncio.StreamReader()
        reader.feed_data(
            struct.pack(
                HEADER_FORMAT, MSG_TYPE_TRANSFER_CHUNK, MAX_FRAME_SIZE + 1
            )
        )
        writer = make_writer()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            with self.assertRaises(PayloadTooLargeError):
                await receive_file(
                    reader,
                    writer,
                    out_dir,
                    TransferMetadata(file_name="huge.bin", file_size=10),
                )
            self.assertEqual(list(out_dir.iterdir()), [])

    async def test_receive_file_rejects_unexpected_frame_type(self) -> None:
        """Raise TransferError and delete .part on unexpected frame types."""
        reader = asyncio.StreamReader()
        reader.feed_data(pack_message(MSG_TYPE_TRANSFER_REQUEST, {}))
        writer = make_writer()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            with self.assertRaises(TransferError):
                await receive_file(
                    reader,
                    writer,
                    out_dir,
                    TransferMetadata(file_name="weird.bin", file_size=0),
                )
            self.assertEqual(list(out_dir.iterdir()), [])
