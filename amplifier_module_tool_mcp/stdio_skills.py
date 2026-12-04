"""Bounded linear-time framing for opt-in Skills stdio connections.

SDK 2.3's stdout reader repeatedly copies an accumulating line. A valid 16 MiB
file can become a 96 MiB JSON line and miss the provider's deadline. Retain the
SDK's process creation, serialization and shielded shutdown policy, replacing
only that connection's pipe pump. No SDK globals or other clients are changed.
"""

from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version

import anyio
import mcp.client.stdio as sdk
from mcp import types
from mcp.shared.message import SessionMessage

from .skills_provider import MAX_READ_JSON_BYTES


def available() -> bool:
    # Private lifecycle APIs are inspected/tested only on this exact release.
    try:
        if version("mcp") != "2.3.0":
            return False
    except PackageNotFoundError:
        return False
    return all(callable(getattr(sdk, name, None)) for name in (
        "_get_executable_command", "_create_platform_compatible_process",
        "_stop_server_process", "_drain_stdout", "_aclose_all",
    )) and hasattr(types, "jsonrpc_message_adapter")


async def framed_messages(stdout, eligible=lambda: False):
    """Linear UTF-8 framing; impose Skills bounds only after peer declaration."""
    buffer = bytearray()
    async for chunk in stdout:
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if eligible() and len(buffer) + len(part) > MAX_READ_JSON_BYTES:
                raise ValueError("MCP stdio message exceeds the supported envelope size")
            buffer.extend(part)
            if index < len(parts) - 1:
                try:
                    message = types.jsonrpc_message_adapter.validate_json(buffer, by_name=False)
                except ValueError:
                    # Do not retain/log validation diagnostics containing peer bytes.
                    yield ValueError("Invalid MCP stdio message")
                else:
                    yield SessionMessage(message)
                buffer.clear()


@asynccontextmanager
async def skills_stdio_client(server, errlog=None, *, eligible=lambda: False):
    command = await sdk._get_executable_command(server.command)
    process = await sdk._create_platform_compatible_process(
        command=command, args=server.args,
        env=sdk.get_default_environment() | (server.env or {}),
        errlog=errlog, cwd=server.cwd,
    )
    read_writer, read = anyio.create_memory_object_stream(0)
    write, write_reader = anyio.create_memory_object_stream(0)
    writer_done = anyio.Event()

    async def stdout_reader():
        try:
            async with read_writer:
                try:
                    async for message in framed_messages(process.stdout, eligible):
                        await read_writer.send(message)
                except ValueError:
                    # Close the session's input on oversized frames before draining.
                    pass
                finally:
                    read_writer.close()
                    await sdk._drain_stdout(process)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, ConnectionError):
            pass

    async def stdin_writer():
        try:
            async with write_reader:
                async for message in write_reader:
                    wire = message.message.model_dump_json(by_alias=True, exclude_unset=True)
                    await process.stdin.send((wire + "\n").encode("utf-8"))
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
            await read_writer.aclose()
        finally:
            writer_done.set()

    async with anyio.create_task_group() as group:
        group.start_soon(stdout_reader)
        group.start_soon(stdin_writer)
        try:
            yield read, write
        finally:
            with anyio.CancelScope(shield=True):
                read.close()
                write.close()
                with anyio.move_on_after(0.5) as flush:
                    await writer_done.wait()
                if flush.cancelled_caught:
                    # Match the SDK's Python 3.11 cancellation resynchronization.
                    await anyio.lowlevel.cancel_shielded_checkpoint()
                await sdk._stop_server_process(process)
                await sdk._aclose_all(read, write, read_writer, write_reader)
                await anyio.lowlevel.checkpoint()
            group.cancel_scope.cancel()
    await anyio.lowlevel.cancel_shielded_checkpoint()