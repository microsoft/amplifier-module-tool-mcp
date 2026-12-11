"""Genuine SDK server MRTR and real loopback TCP HTTP/SSE client integration."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from amplifier_module_tool_mcp.connection import Connection
from amplifier_module_tool_mcp.interaction import InteractionHandlers
from tests.fixtures.modern_features_peer import Peer
from tests.test_modern_features import defer

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(30)]


async def test_real_sdk_server_protects_and_resumes_state_once():
    c = Connection({"command": sys.executable, "args": [str(Path(__file__).parent / "fixtures/sdk_interaction_peer.py")]})
    try:
        await c.ready
        assert c.protocol_version == "2026-07-28"
        await c.all_tools()
        first = await c.invoke_tool("choose", {}, context="sdk", handlers=InteractionHandlers(form=defer))
        assert first.kind == "input_required" and first.pending.supported
        done = await c.resume(first.pending.continuation_id,
            {"choice": {"action": "accept", "content": {"value": "yes"}}}, context="sdk")
        assert done.result["content"][0]["text"] == "accept:1"
    finally:
        await c.close()
    assert c.task.done()


async def test_loopback_socket_http_json_sse_and_stream_close():
    peer, workers, writers = Peer(), set(), set()
    async def serve(reader, writer):
        workers.add(asyncio.current_task())
        writers.add(writer)
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = next(int(x.split(b":", 1)[1]) for x in header.split(b"\r\n") if x.lower().startswith(b"content-length:"))
            request = json.loads(await reader.readexactly(length))
            frames, hold = peer.handle(request)
            if not frames:
                writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            sse = hold or len(frames) > 1
            if sse:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
                for frame in frames:
                    body = ("data: " + json.dumps(frame) + "\n\n").encode()
                    writer.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                    await writer.drain()
                if hold:
                    await reader.read()  # Client cancellation closes only this POST.
                else:
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
            else:
                body = json.dumps(frames[0]).encode()
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            writers.discard(writer)
            workers.discard(asyncio.current_task())
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    c = Connection({"transport": "streamable-http", "url": f"http://127.0.0.1:{port}/mcp"})
    try:
        await c.ready
        await c.all_tools()
        task = await c.invoke_tool("task", {}, context="tcp", task=True)
        assert (await c.task_get(task.task.handle_id, context="tcp")).status == "working"
        pending = await c.invoke_tool("form", {}, context="tcp", handlers=InteractionHandlers(form=defer))
        assert (await c.resume(pending.pending.continuation_id, {"input": {"action": "decline"}}, context="tcp")).kind == "complete"
        await c.events_list()
        observed, ready = [], asyncio.Event()
        async def receive(event):
            observed.append(event)
            if event.method.endswith("/heartbeat"): ready.set()
        stream = await c.events_stream("changed", {}, receive, context="tcp")
        await asyncio.wait_for(ready.wait(), 3)
        assert len(observed) == 3
        await stream.close()
        assert (await c.invoke_tool("echo", {}, context="after")).kind == "complete"
    finally:
        await c.close()
        server.close()
        await server.wait_closed()
        for writer in list(writers): writer.close()
        if workers: await asyncio.wait_for(asyncio.gather(*list(workers), return_exceptions=True), 3)
    assert not workers and not writers
