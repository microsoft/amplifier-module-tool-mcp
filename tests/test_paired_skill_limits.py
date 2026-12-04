"""Paired checkout integration: real Core, SDK, loopback HTTP and spawned stdio.

Requires the optional amplifier_module_tool_skills consumer on the import path.
No mock transport, private consumer fixtures, host config, or large source-tree
artifacts. Integrity assertions compare only lengths/digests, never giant blobs.
"""

import asyncio
import base64
import copy
import hashlib
import inspect
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from amplifier_core import ModuleCoordinator
from mcp import ClientSession

from amplifier_module_tool_mcp import mount as mount_mcp

from .fixtures import paired_skill_limits_peer as peer

try:
    import amplifier_module_tool_skills as consumer
except ModuleNotFoundError as exc:
    if exc.name != "amplifier_module_tool_skills":
        raise  # A broken installed consumer is not an absent optional dependency.
    consumer = None

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(90)]
paired_only = pytest.mark.skipif(
    consumer is None or "extensions" not in inspect.signature(ClientSession).parameters,
    reason="paired integration requires the optional tool-skills consumer and MCP SDK 2.x",
)
CHANNEL = "mcp.skills.providers"


class ObservedCoordinator(ModuleCoordinator):
    """Observe, but do not replace, Core's real contributor registration."""

    def __init__(self):
        super().__init__()
        self.registrations = []

    def register_contributor(self, channel, name, callback):
        self.registrations.append((channel, name))
        return super().register_contributor(channel, name, callback)


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AMPLIFIER_HOME", str(home / ".amplifier"))
    for variable in (
        "AMPLIFIER_MCP_CONFIG",
        "AMPLIFIER_SKILLS_DIR",
        "AMPLIFIER_MCP_VERBOSE",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.chdir(project)


@asynccontextmanager
async def connection(tmp_path, transport, profile):
    """One actual endpoint/process; observations contain requests, never bodies."""
    trace = tmp_path / "paired-wire.jsonl"
    if transport == "stdio":
        config = {
            "command": sys.executable,
            "args": ["-I", str(Path(peer.__file__).resolve()), str(trace), profile],
        }

        def observations():
            return [json.loads(line) for line in trace.read_text().splitlines()]

        yield config, observations
        rows = observations()
        spawns = [row for row in rows if row.get("event") == "spawn"]
        assert len(spawns) == 1
        assert any(row.get("event") == "exit" for row in rows)
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(spawns[0]["pid"], 0)
        return

    endpoint = peer.Peer(profile)
    rows, tasks, writers = [], set(), set()

    async def serve(reader, writer):
        tasks.add(asyncio.current_task())
        writers.add(writer)
        try:
            while True:
                raw = await reader.readuntil(b"\r\n\r\n")
                lines = raw.decode("latin1").split("\r\n")
                headers = {
                    key.lower(): value.strip()
                    for line in lines[1:]
                    if ":" in line
                    for key, value in [line.split(":", 1)]
                }
                body = await reader.readexactly(int(headers.get("content-length", "0")))
                assert lines[0] == "POST /mcp?fixture=paired HTTP/1.1", (
                    "unexpected HTTP traffic"
                )
                request = json.loads(body)
                rows.append(
                    {"request": request, "headers": headers, "target": lines[0]}
                )
                response = endpoint.respond(request, headers)
                if "error" in response:
                    rows.append({"event": "wire-error", **response["error"]})
                payload = json.dumps(response, ensure_ascii=True).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                    + payload
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except (AssertionError, ValueError, KeyError, asyncio.LimitOverrunError) as exc:
            rows.append({"event": "http-error", "type": type(exc).__name__})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            writers.discard(writer)
            tasks.discard(asyncio.current_task())

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield (
            {
                "type": "streamable-http",
                "url": f"http://127.0.0.1:{port}/mcp?fixture=paired",
                "headers": {"Authorization": "Bearer paired-synthetic"},
            },
            lambda: list(rows),
        )
    finally:
        server.close()
        await server.wait_closed()
        for writer in list(writers):
            writer.close()
        if tasks:
            await asyncio.gather(*list(tasks))


def requests(observe):
    rows = observe()
    assert not [row for row in rows if row.get("event") in ("wire-error", "http-error")]
    return [row["request"] for row in rows if "request" in row]


def sequence(observe):
    return [(row["method"], row["params"].get("uri")) for row in requests(observe)]


def succeeded(result):
    success = result.success
    assert success, result.error
    return result.output


def denied(result):
    success = result.success
    assert success is False
    assert result.error
    # Core 2.0.2 normalizes an omitted error output to its message.
    only_error = result.output is None or result.output == result.error["message"]
    assert only_error
    assert len(result.error["message"]) < 256


def same_json(actual, expected):
    """Compare every field without pytest expanding a 512-file manifest."""
    actual_hash = hashlib.sha256(
        json.dumps(actual, sort_keys=True).encode()
    ).hexdigest()
    expected_hash = hashlib.sha256(
        json.dumps(expected, sort_keys=True).encode()
    ).hexdigest()
    assert actual_hash == expected_hash


@asynccontextmanager
async def paired(tmp_path, transport, profile="valid"):
    from amplifier_module_tool_skills.remote_skills import ReadOnlyRemoteSkillGate

    async with connection(tmp_path, transport, profile) as (server, observe):
        coordinator = ObservedCoordinator()
        try:
            cleanup = await mount_mcp(
                coordinator,
                {
                    "servers": {peer.SERVER: server},
                    "server_log_dir": str(tmp_path / "logs"),
                    "visibility": {"enabled": False},
                },
            )
            coordinator.register_cleanup(cleanup)
            cleanup = await consumer.mount(
                coordinator,
                {
                    "skills": [],
                    "cache_dir": str(tmp_path / "cache"),
                    "mcp_catalog": "lazy",
                    "mcp_servers": [peer.SERVER],
                    "visibility": {"enabled": False},
                },
            )
            coordinator.register_cleanup(cleanup)
            assert coordinator.registrations == [(CHANNEL, "tool-mcp")]
            (provider,) = await coordinator.collect_contributions(CHANNEL)
            assert provider.servers() == [peer.SERVER]
            assert provider.bind(peer.SERVER) is provider.bind(peer.SERVER)
            tool = coordinator.get("tools", "load_skill")
            assert isinstance(tool, consumer.SkillsTool)
            gate = ReadOnlyRemoteSkillGate(peer.SERVER)
            coordinator.register_capability("skills.remote_scope", gate)
            await consumer.on_session_ready(coordinator)
            assert sequence(observe) == [
                ("server/discover", None),
                ("resources/list", None),
            ]
            yield coordinator, tool, gate, observe
            before_cleanup = sequence(observe)
        finally:
            await coordinator.cleanup()
        assert sequence(observe) == before_cleanup
        assert await coordinator.collect_contributions(CHANNEL) == []
        assert provider.servers() == []
        assert not list((tmp_path / "project").rglob("SKILL.md"))
        assert not list((tmp_path / "project").rglob("*.bin"))


def remote(action="load", **extra):
    return {
        "remote_server": peer.SERVER,
        "remote_uri": peer.URI,
        "remote_action": action,
        **extra,
    }


def expected_metadata(profile="valid"):
    entry = peer.manifest(profile)
    resources = sorted(entry["resources"], key=lambda row: row["uri"])
    assert len(resources) == peer.FILE_COUNT == 512
    assert len({row["uri"] for row in resources}) == 512
    assert sum(row["size"] for row in resources) == peer.TOTAL_BYTES == 16 * 1024 * 1024
    assert {row["uri"] for row in resources} >= {peer.URI, peer.COMPANION}
    assert peer.BINARY_SIZE > 15 * 1024 * 1024
    return {
        "remote_server": peer.SERVER,
        "remote_uri": peer.URI,
        "frontmatter": copy.deepcopy(peer.FRONTMATTER),
        "resources": resources,
    }


def approval_request(metadata, action="load", resource_uri=peer.URI):
    return {
        **metadata,
        "action": action,
        "resource_uri": resource_uri,
        "manifest_sha256": hashlib.sha256(
            json.dumps(metadata, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "other_origins_in_context": [],
    }


async def test_fixture_manifest_files_are_readable():
    endpoint = peer.Peer()
    metadata = endpoint.entry["frontmatter"]["metadata"]
    assert all(
        type(key) is str and type(value) is str for key, value in metadata.items()
    )
    resources = endpoint.entry["resources"]
    assert len(resources) == 512
    assert len({row["uri"] for row in resources}) == 512
    total = 0

    def request(method, uri, request_id):
        return endpoint.respond(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": {
                    "uri": uri,
                    "_meta": {
                        peer.PREFIX + "protocolVersion": peer.VERSION,
                        peer.PREFIX + "clientInfo": {
                            "name": "fixture-contract",
                            "version": "1",
                        },
                        peer.PREFIX + "clientCapabilities": {
                            "extensions": {peer.SKILLS: {}}
                        },
                    },
                },
            }
        )

    for index, resource in enumerate(resources):
        response = request("resources/read", resource["uri"], index)
        assert "error" not in response
        result = response["result"]
        assert all(result[key] == value for key, value in peer.COMPLETE.items())
        assert len(result["contents"]) == 1
        content = result["contents"][0]
        assert content["uri"] == resource["uri"]
        assert ("text" in content) != ("blob" in content)
        raw = (
            content["text"].encode("utf-8")
            if "text" in content
            else base64.b64decode(content["blob"], validate=True)
        )
        assert len(raw) == resource["size"]
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == resource["digest"]
        total += len(raw)
    assert total == 16 * 1024 * 1024
    for method, uri in [
        ("resources/read", peer.ROOT),
        ("resources/read", peer.ROOT + "/missing.txt"),
        ("skills/get", peer.ROOT + "/missing/SKILL.md"),
        ("unknown/method", peer.URI),
    ]:
        response = request(method, uri, 512)
        assert response["error"]["code"] == -32602


@paired_only
@pytest.mark.parametrize("transport", ["http", "stdio"])
async def test_paired_exact_manifest_limits_and_on_demand_binary(tmp_path, transport):
    async with paired(tmp_path, transport) as (coordinator, tool, gate, observe):
        metadata = expected_metadata()
        approvals, scopes = [], []
        allow = False

        async def approve(request):
            assert sequence(observe)[-1] == ("skills/get", peer.URI)
            same_json(request, approval_request(metadata))
            approvals.append(copy.deepcopy(request))
            return allow

        async def scope(request):
            expected = approval_request(
                metadata, request["action"], request["resource_uri"]
            )
            same_json(request, expected)
            scopes.append(copy.deepcopy(request))
            return await gate(request)

        coordinator.register_capability("skills.remote_approval", approve)
        coordinator.register_capability("skills.remote_scope", scope)

        async def dispatch(args, name="load_skill"):
            return await gate.dispatch(tool, name, args)

        # Lazy even at ready; an explicitly empty listing cannot block direct URI use.
        initial = sequence(observe)
        listing = succeeded(await dispatch({"list": True}))
        assert listing["remote_skills"] == []
        assert not listing.get("remote_errors")
        assert sequence(observe) == initial + [("skills/list", None)]
        succeeded(await dispatch({"search": "limit-skill"}))
        # A warm, empty catalog is still reusable metadata.
        assert sequence(observe) == initial + [("skills/list", None)]
        assert len(approvals) == len(scopes) == 0

        info = succeeded(await dispatch(remote("info")))
        same_json({key: info[key] for key in metadata}, metadata)
        assert not ({"content", "blob", "skill_directory"} & info.keys())
        assert len(approvals) == len(scopes) == 0
        before = sequence(observe)
        for name, args in [
            ("bash", {"command": "printf must-not-execute"}),
            ("load_skill", {"skill_name": "limit-skill"}),
            ("load_skill", remote(remote_server="unauthorized")),
            ("mcp_paired_resource", {"uri": peer.COMPANION}),
            ("load_skill", remote("read", remote_path=peer.COMPANION_PATH)),
        ]:
            denied(await dispatch(args, name))
        assert sequence(observe) == before

        denied(await dispatch(remote()))  # explicit denial reads no bytes
        assert len(approvals) == 1 and len(scopes) == 0
        assert sequence(observe) == before + [("skills/get", peer.URI)]
        allow = True
        loaded = succeeded(await dispatch(remote()))
        assert len(approvals) == 2 and len(scopes) == 1
        same_json(scopes[0], approval_request(metadata))
        assert loaded["remote_server"] == peer.SERVER
        assert loaded["remote_uri"] == loaded["resource_uri"] == peer.URI
        assert loaded["kind"] == "remote_skill"
        # Reconstruct exact raw document: multibyte UTF-8 counts bytes, not chars.
        raw = (
            peer.DOCUMENT.removesuffix(peer.BODY.encode()) + loaded["content"].encode()
        )
        root = next(row for row in metadata["resources"] if row["uri"] == peer.URI)
        assert len(raw) == root["size"]
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == root["digest"]
        assert not ({"blob", "skill_directory", "allowed_tools"} & loaded.keys())
        assert "!`printf must-not-execute`" in loaded["content"]
        assert sequence(observe)[-2:] == [
            ("skills/get", peer.URI),
            ("resources/read", peer.URI),
        ]

        companion = succeeded(
            await dispatch(remote("read", remote_path=peer.COMPANION_PATH))
        )
        assert len(approvals) == 2 and len(scopes) == 2
        same_json(scopes[-1], approval_request(metadata, "read", peer.COMPANION))
        assert companion["remote_server"] == peer.SERVER
        assert (
            companion["remote_uri"] == peer.URI
            and companion["resource_uri"] == peer.COMPANION
        )
        assert companion["kind"] == "supporting_file"
        assert "content" not in companion and "skill_directory" not in companion
        raw = base64.b64decode(companion["blob"], validate=True)
        binary = next(
            row for row in metadata["resources"] if row["uri"] == peer.COMPANION
        )
        assert len(raw) == binary["size"] == peer.BINARY_SIZE
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == binary["digest"]

        # Gate restrictions remain in force after remote text enters context.
        before = sequence(observe)
        denied(await dispatch({"command": "printf must-not-execute"}, "bash"))
        denied(await dispatch(remote("read", remote_path="../escape.bin")))
        assert sequence(observe) == before
        assert sequence(observe) == initial + [
            ("skills/list", None),
            ("skills/get", peer.URI),  # info
            ("skills/get", peer.URI),  # denied load
            ("skills/get", peer.URI),  # approved load refresh
            ("resources/read", peer.URI),
            ("resources/read", peer.COMPANION),
        ]
        rows = requests(observe)
        assert len({(type(row["id"]), row["id"]) for row in rows}) == len(rows)
        for row in observe():
            if "request" in row:
                peer.check_request(row["request"], row.get("headers"))


@paired_only
@pytest.mark.parametrize("transport", ["http", "stdio"])
@pytest.mark.parametrize(
    ("profile", "message"),
    [
        ("size", "size mismatch"),
        ("digest", "digest mismatch"),
        ("frontmatter", "frontmatter differs"),
    ],
)
async def test_paired_rejects_unverified_root_bytes(
    tmp_path, transport, profile, message
):
    async with paired(tmp_path, transport, profile) as (
        coordinator,
        tool,
        gate,
        observe,
    ):
        metadata = expected_metadata(profile)
        approvals = []

        async def approve(request):
            same_json(request, approval_request(metadata))
            approvals.append(request)
            return True

        coordinator.register_capability("skills.remote_approval", approve)
        result = await gate.dispatch(tool, "load_skill", remote())
        denied(result)
        assert message in result.error["message"]
        assert len(approvals) == 1
        assert sequence(observe) == [
            ("server/discover", None),
            ("resources/list", None),
            ("skills/get", peer.URI),
            ("resources/read", peer.URI),
        ]
        # A failed root verification grants no companion-read window.
        before = sequence(observe)
        denied(
            await gate.dispatch(
                tool, "load_skill", remote("read", remote_path=peer.COMPANION_PATH)
            )
        )
        assert sequence(observe) == before
