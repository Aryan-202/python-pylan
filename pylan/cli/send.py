"""Send files to a discovered PyLan peer node."""

import asyncio
from contextlib import ExitStack
import logging
import os
from typing import Any, Optional

import click

from pylan.core.transfer import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_TRANSFER_TIMEOUT,
    send_file,
)

logger = logging.getLogger(__name__)

CHUNK_SIZE = DEFAULT_CHUNK_SIZE  # 64 KB per network chunk
NETWORK_TIMEOUT = DEFAULT_TRANSFER_TIMEOUT  # 10s timeout for handshakes


async def execute_transfer(host: str, port: int, file_path: str) -> None:
    """Connect to receiver, negotiate transfer, and stream file contents.

    Args:
        host: Destination IP address or hostname.
        port: Destination TCP port.
        file_path: Local filesystem path to the file to transmit.
    """
    file_name = os.path.basename(file_path)
    reported = 0

    with ExitStack() as stack:
        bar: Optional[Any] = None

        def on_progress(sent_bytes: int, total_bytes: int) -> None:
            nonlocal bar, reported
            if bar is None:
                bar = stack.enter_context(
                    click.progressbar(
                        length=total_bytes,
                        label=f"Sending {file_name}",
                    )
                )
            delta = sent_bytes - reported
            if delta > 0:
                bar.update(delta)
                reported = sent_bytes

        result = await send_file(
            host,
            port,
            file_path,
            timeout=NETWORK_TIMEOUT,
            handshake_timeout=NETWORK_TIMEOUT,
            chunk_size=CHUNK_SIZE,
            on_progress=on_progress,
        )

    if not result.accepted:
        if result.unexpected_response_type is not None:
            click.secho(
                f"Unexpected response code: {result.unexpected_response_type}",
                fg="red",
            )
        else:
            click.secho(
                f"Transfer rejected: {result.rejection_reason or 'unknown'}",
                fg="red",
            )
        return

    click.secho(
        f"\nSuccessfully sent {result.file_name} ({result.file_size} bytes) "
        f"to {host}:{port}",
        fg="green",
    )


@click.command()
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--to",
    "-t",
    "target",
    required=True,
    help="Target peer address in HOST or HOST:PORT format.",
)
def send(file: str, target: str) -> None:
    """Send a file to a remote PyLan receiver node."""
    if ":" in target:
        host, port_str = target.split(":", 1)
        try:
            port = int(port_str)
        except ValueError:
            click.secho(f"Invalid port: {port_str}", fg="red", err=True)
            raise SystemExit(1)
    else:
        host, port = target, 44000

    try:
        asyncio.run(execute_transfer(host, port, file))
    except Exception as exc:
        click.secho(f"Transfer failed: {exc}", fg="red", err=True)
        raise SystemExit(1)
