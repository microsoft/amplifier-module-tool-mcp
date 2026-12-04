"""Real Core registry + released SDK + local stdio peer, without a consumer or network."""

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

from amplifier_module_tool_mcp import mount

from .fixtures.stdio_skills import (
    BOUNDARY_FILE,
    BOUNDARY_TEXT,
    BOUNDARY_URI,
    METADATA_CASES,
    SKILL_BYTES,
    boundary_content,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(15)]
CHANNEL = "mcp.skills.providers"
URI = "skill://docs/review/SKILL.md"
REFERENCE = "skill://docs/review/references/checklist.md"
MODERN_SDK = "extensions" in inspect.signature(ClientSession).parameters
modern_only = pytest.mark.skipif(
    not MODERN_SDK, reason="MCP SDK 1.x lacks modern Skills"
)
PEER = Path(__file__).resolve().parent / "fixtures" / "stdio_skills.py"


class ObservedCoordinator(ModuleCoordinator):
    """Observe registration without replacing Core's contributor machinery."""

    def __init__(self):
        super().__init__()
        self.registrations = []

    def register_contributor(self, channel, name, callback):
        assert callable(callback)
        self.registrations.append((channel, name))
        return super().register_contributor(channel, name, callback)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(project)


def config_for(tmp_path, profiles):
    return {
        "servers": {
            label: {
                "command": sys.executable,
                "args": ["-I", str(PEER), str(tmp_path / f"{label}.jsonl"), profile],
            }
            for label, profile in profiles.items()
        },
        "verbose_servers": True,
        "visibility": {"enabled": False},
    }


@asynccontextmanager
async def mounted(coordinator, config):
    cleanup = await mount(coordinator, config)
    try:
        yield
    finally:
        await cleanup()
    assert not coordinator.get("tools")
    assert await coordinator.collect_contributions(CHANNEL) == []


def trace_at(tmp_path, label="docs"):
    text = (tmp_path / f"{label}.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def requests(tmp_path, method=None, label="docs"):
    return [
        row
        for row in trace_at(tmp_path, label)
        if "method" in row and (method is None or row["method"] == method)
    ]


def check_wire(tmp_path, label="docs", *, legacy=False, offered=True, lazy=True):
    assert sum(row.get("event") == "spawn" for row in trace_at(tmp_path, label)) == 1
    rows = requests(tmp_path, label=label)
    methods = [row["method"] for row in rows]
    assert methods.count("server/discover") == int(MODERN_SDK)
    for method in ("initialize", "notifications/initialized"):
        assert methods.count(method) == int(legacy or not MODERN_SDK)
    assert methods.count("tools/list") == 1
    if MODERN_SDK and not legacy:
        offers = [row["offer"] for row in rows if "offer" in row]
        assert offers and all(value == ({} if offered else None) for value in offers)
    if lazy:
        assert not any(method.startswith("skills/") for method in methods)
        assert not any(row["uri"] in {URI, REFERENCE} for row in rows)


async def provider_from(coordinator):
    (provider,) = await coordinator.collect_contributions(CHANNEL)
    assert coordinator.registrations == [(CHANNEL, "tool-mcp")]
    return provider


async def ordinary_primitives(coordinator, label="docs", *, resources=True):
    cases = [
        ("echo", {"message": "ordinary tool"}, "content", "ordinary tool"),
        ("prompt_greet", {"who": "fixture"}, "messages", "Hello fixture"),
    ]
    if resources:
        cases.append(("resource_ordinary", {}, "content", "ordinary resource"))
    for suffix, arguments, key, expected in cases:
        tool = coordinator.get("tools", f"mcp_{label}_{suffix}")
        assert tool is not None
        result = await tool.execute(arguments)
        assert result.success, result.error
        assert expected in result.output[key]


async def assert_revoked(provider, bound):
    assert provider.servers() == []
    with pytest.raises(ValueError):
        provider.bind("docs")
    for operation, args in [
        (bound.list_page, ()),
        (bound.get, (URI,)),
        (bound.read, (URI,)),
    ]:
        with pytest.raises(ValueError):
            await operation(*args)


@modern_only
async def test_stdio_account_drift_withholds_inflight_bytes_until_fresh_connection(tmp_path, monkeypatch):
    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": "modern"})):
        provider = await provider_from(coordinator)
        old = provider.bind("docs")
        # The connection owner, not the contributed provider, has this API.
        client = coordinator.get("tools", "mcp_docs_echo").client
        received, release = asyncio.Event(), asyncio.Event()
        send = client.session.send_request

        async def delayed(*args, **kwargs):
            result = await send(*args, **kwargs)
            received.set()
            await release.wait()
            return result

        monkeypatch.setattr(client.session, "send_request", delayed)
        read = asyncio.create_task(old.read(URI))
        await received.wait()
        client.env["ACCOUNT"] = "replacement"
        release.set()
        with pytest.raises(ValueError, match="connection changed"):
            await read
        client.env.pop("ACCOUNT")
        await assert_revoked(provider, old)
        await client.disconnect()
        await client.connect()
        new = provider.bind("docs")
        assert new is not old and new is provider.bind("docs")
        assert (await new.list_page())["nextCursor"] == "page-two"
        with pytest.raises(ValueError):
            await old.read(URI)
        assert len(requests(tmp_path, "resources/read")) == 1


@modern_only
async def test_default_provider_is_lazy_on_one_owned_connection(tmp_path):
    coordinator = ObservedCoordinator()
    config = config_for(tmp_path, {"docs": "modern"})
    original = copy.deepcopy(config)
    # A named project candidate is not host configuration or launch authority.
    project_config = Path.cwd() / ".amplifier"
    project_config.mkdir()
    candidate = config_for(tmp_path, {"project-only": "modern"})["servers"]
    (project_config / "mcp.json").write_text(json.dumps({"mcpServers": candidate}))
    async with mounted(coordinator, config):
        provider = await provider_from(coordinator)
        assert provider.servers() == ["docs"]
        assert await coordinator.collect_contributions(CHANNEL) == [provider]
        bound = provider.bind("docs")
        assert provider.bind("docs") is bound
        for label in ("not-configured", "project-only"):
            with pytest.raises(ValueError):
                provider.bind(label)
        assert not (tmp_path / "project-only.jsonl").exists()
        await ordinary_primitives(coordinator)
        check_wire(tmp_path)
        first = await bound.list_page()
        assert first["skills"] == [] and first["nextCursor"] == "page-two"
        (entry,) = (await bound.list_page(first["nextCursor"]))["skills"]
        assert entry["uri"] == URI
        assert entry["frontmatter"] == {
            "name": "review",
            "description": "Review a sample document.",
        }
        assert {r["uri"] for r in entry["resources"]} == {URI, REFERENCE}
        assert (await bound.get(URI))["skill"] == entry
        for uri, expected in [
            (URI, "Read references/checklist.md."),
            (REFERENCE, "Check the résumé date.\n"),
        ]:
            result = await bound.read(uri)
            (content,) = result["contents"]
            assert result["resultType"] == "complete"
            assert content["uri"] == uri and content["mimeType"] == "text/markdown"
            assert expected in content["text"]
        assert [r["cursor"] for r in requests(tmp_path, "skills/list")] == [
            None,
            "page-two",
        ]
        assert [r["uri"] for r in requests(tmp_path, "skills/get")] == [URI]
        assert [r["uri"] for r in requests(tmp_path, "resources/read")] == [
            "fixture://docs/ordinary",
            URI,
            REFERENCE,
        ]
        check_wire(tmp_path, lazy=False)
        assert config == original
    before = trace_at(tmp_path)
    await assert_revoked(provider, bound)
    assert trace_at(tmp_path) == before
    if os.name == "posix":
        pid = next(row["pid"] for row in before if row.get("event") == "spawn")
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@modern_only
@pytest.mark.parametrize("selection", [["chosen"], []], ids=["narrow", "disabled"])
async def test_selection_and_unknown_config_keep_ordinary_connections(
    tmp_path, selection
):
    coordinator = ObservedCoordinator()
    profiles = dict.fromkeys(("chosen", "other", "unknown"), "modern")
    config = config_for(tmp_path, profiles)
    config["servers"]["unknown"]["unknown_account_setting"] = "synthetic"
    # Explicitly selected but unknown configuration must still not offer Skills.
    config["skills_servers"] = selection + ["unknown"] if selection else []
    async with mounted(coordinator, config):
        providers = await coordinator.collect_contributions(CHANNEL)
        assert [p.servers() for p in providers] == ([selection] if selection else [])
        if selection:
            provider = await provider_from(coordinator)
            for label in ("other", "unknown"):
                with pytest.raises(ValueError):
                    provider.bind(label)
        for label in config["servers"]:
            await ordinary_primitives(coordinator, label)
            check_wire(tmp_path, label, offered=label in selection)
        if selection:
            assert (await provider.bind("chosen").get(URI))["skill"]["uri"] == URI
            check_wire(tmp_path, "chosen", lazy=False)


@pytest.mark.parametrize(
    "profile",
    [
        pytest.param("no-skills", marks=modern_only),
        pytest.param("no-resources", marks=modern_only),
        "legacy",
    ],
)
async def test_unsupported_or_legacy_peers_keep_normal_primitives(tmp_path, profile):
    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": profile})):
        assert await coordinator.collect_contributions(CHANNEL) == []
        await ordinary_primitives(coordinator, resources=profile != "no-resources")
        check_wire(tmp_path, legacy=profile == "legacy")


@modern_only
async def test_remount_same_label_never_revives_old_handles(tmp_path):
    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": "modern"})):
        old_provider = await provider_from(coordinator)
        old_bound = old_provider.bind("docs")
        await old_bound.list_page()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    async with mounted(coordinator, config_for(replacement, {"docs": "modern"})):
        (provider,) = await coordinator.collect_contributions(CHANNEL)
        assert provider is not old_provider and provider.servers() == ["docs"]
        before_old, before_new = trace_at(tmp_path), trace_at(replacement)
        await assert_revoked(old_provider, old_bound)
        assert trace_at(tmp_path) == before_old and trace_at(replacement) == before_new
        assert (await provider.bind("docs").get(URI))["skill"]["uri"] == URI
        for path in (tmp_path, replacement):
            check_wire(path, lazy=False)


@modern_only
@pytest.mark.timeout(60)
@pytest.mark.parametrize("mode", ["text", "blob"])
async def test_stdio_full_16mib_512_file_unlisted_skill(tmp_path, mode):
    """Actual subprocess pipes, no SDK patch; decoded bytes must be intact."""
    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": f"boundary-{mode}"})):
        provider = await provider_from(coordinator)
        bound = provider.bind("docs")
        assert (await bound.list_page())["skills"] == []
        entry = (await bound.get(BOUNDARY_URI))["skill"]
        assert len(entry["resources"]) == 512
        assert sum(item["size"] for item in entry["resources"]) == SKILL_BYTES
        assert (await bound.read(BOUNDARY_URI))["contents"][0]["text"] == BOUNDARY_TEXT
        result = await bound.read(BOUNDARY_FILE)
        content = result["contents"][0]
        raw = (
            base64.b64decode(content["blob"], validate=True) if mode == "blob"
            else content["text"].encode()
        )
        expected = next(item for item in entry["resources"] if item["uri"] == BOUNDARY_FILE)
        assert len(raw) == expected["size"] == len(boundary_content(mode))
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == expected["digest"]
        wire_bytes = max(
            row["wire_bytes"] for row in trace_at(tmp_path)
            if row.get("rpc_method") == "resources/read"
        )
        assert wire_bytes > len(raw) * (6 if mode == "text" else 4 / 3)
        assert result["cacheScope"] == "private" and type(result["ttlMs"]) is int
        assert (await bound.read("fixture://docs/unlisted/empty-509"))["contents"][0]["text"] == ""
        await ordinary_primitives(coordinator)
        assert bound is provider.bind("docs")


@modern_only
@pytest.mark.parametrize("method,mutation", METADATA_CASES)
async def test_stdio_requires_complete_typed_cache_metadata(tmp_path, method, mutation):
    coordinator = ObservedCoordinator()
    config = config_for(tmp_path, {"docs": "modern"})
    config["servers"]["docs"]["args"].append(json.dumps({"method": method, **mutation}))
    async with mounted(coordinator, config):
        bound = (await provider_from(coordinator)).bind("docs")
        operation = {
            "skills/list": bound.list_page,
            "skills/get": lambda: bound.get(URI),
            "resources/read": lambda: bound.read(URI),
        }[method]
        with pytest.raises(ValueError, match="MCP Skills"):
            await operation()
        assert bound._current()
        # A malformed Skills result does not obstruct unrelated ordinary I/O.
        tool = coordinator.get("tools", "mcp_docs_echo")
        assert (await tool.execute({"message": "ordinary"})).success


@modern_only
async def test_skills_stdio_framing_is_bounded_and_handles_split_utf8(monkeypatch):
    from amplifier_module_tool_mcp import stdio_skills

    class Fragments:
        def __init__(self, chunks):
            self.chunks = chunks

        async def __aiter__(self):
            for chunk in self.chunks:
                yield chunk

    line = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"text": "résumé"}},
        ensure_ascii=False,
    ).encode()
    monkeypatch.setattr(stdio_skills, "MAX_READ_JSON_BYTES", len(line))
    # Single-byte chunks exercise UTF-8 splits; two lines in one chunk exercise
    # leftover framing without coalescing/backpressure changes.
    chunks = [line[i:i + 1] for i in range(len(line))]
    chunks.extend([b"\n" + line + b"\n"])
    results = [item async for item in stdio_skills.framed_messages(Fragments(chunks), lambda: True)]
    assert len(results) == 2
    assert all(item.message.result == {"text": "résumé"} for item in results)
    with pytest.raises(ValueError, match="envelope size"):
        _ = [
            item async for item in stdio_skills.framed_messages(
                Fragments([line, b" \n"]), lambda: True
            )
        ]
    invalid = [
        item async for item in stdio_skills.framed_messages(Fragments([b"invalid\n"]))
    ]
    assert len(invalid) == 1 and isinstance(invalid[0], ValueError)
    assert str(invalid[0]) == "Invalid MCP stdio message"


@modern_only
async def test_unknown_stdio_lifecycle_retains_ordinary_without_skills(tmp_path, monkeypatch):
    from amplifier_module_tool_mcp import stdio_skills

    monkeypatch.setattr(stdio_skills, "available", lambda: False)
    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": "modern"})):
        assert await coordinator.collect_contributions(CHANNEL) == []
        await ordinary_primitives(coordinator)
        check_wire(tmp_path, offered=False)


@modern_only
@pytest.mark.parametrize("profile", ["no-skills", "no-resources", "legacy"])
async def test_offered_stdio_without_declaration_keeps_ordinary_unbounded(tmp_path, monkeypatch, profile):
    from amplifier_module_tool_mcp import stdio_skills

    # Even discovery/handshake replies exceed this deliberately tiny cap.
    monkeypatch.setattr(stdio_skills, "MAX_READ_JSON_BYTES", 32)
    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": profile})):
        assert await coordinator.collect_contributions(CHANNEL) == []
        tool = coordinator.get("tools", "mcp_docs_echo")
        result = await tool.execute({"message": "x" * 8192})
        assert result.success and "x" * 8192 in result.output["content"]
        check_wire(tmp_path, legacy=profile == "legacy")
    assert_one_process_gone(tmp_path)


def assert_one_process_gone(tmp_path):
    spawns = [row for row in trace_at(tmp_path) if row.get("event") == "spawn"]
    assert len(spawns) == 1
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(spawns[0]["pid"], 0)


@modern_only
async def test_negotiated_stdio_enforces_read_wire_cap(tmp_path, monkeypatch):
    from amplifier_module_tool_mcp import stdio_skills

    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": "modern"})):
        bound = (await provider_from(coordinator)).bind("docs")
        monkeypatch.setattr(stdio_skills, "MAX_READ_JSON_BYTES", 32)
        with pytest.raises(ValueError, match="MCP Skills"):
            await bound.read(URI)
    assert_one_process_gone(tmp_path)


@modern_only
@pytest.mark.parametrize("release", ["2.2.0", "2.3.1", "3.0.0"])
async def test_unverified_sdk_release_uses_normal_stdio_once(tmp_path, monkeypatch, release):
    from amplifier_module_tool_mcp import stdio_skills

    monkeypatch.setattr(stdio_skills, "version", lambda _: release)
    assert not stdio_skills.available()
    coordinator = ObservedCoordinator()
    async with mounted(coordinator, config_for(tmp_path, {"docs": "modern"})):
        assert await coordinator.collect_contributions(CHANNEL) == []
        await ordinary_primitives(coordinator)
        check_wire(tmp_path, offered=False)
    assert_one_process_gone(tmp_path)


@modern_only
@pytest.mark.parametrize("phase", ["negotiation", "read"])
async def test_actual_offered_stdio_cancellation_joins_process(tmp_path, phase):
    from amplifier_module_tool_mcp.client import MCPClient

    method = "server/discover" if phase == "negotiation" else "resources/read"
    server = config_for(tmp_path, {"docs": "modern"})["servers"]["docs"]
    server["args"].append(json.dumps({"delay": method, "method": "unused"}))
    client = MCPClient("docs", **server, offer_skills=True, verbose_servers=True)

    async def wait_for_request():
        while not (tmp_path / "docs.jsonl").exists() or not requests(tmp_path, method):
            await asyncio.sleep(0.01)

    task = None
    try:
        if phase == "negotiation":
            task = asyncio.create_task(client.connect())
        else:
            await client.connect()
            assert client._skills is not None
            task = asyncio.create_task(client._skills.read(URI))
        await asyncio.wait_for(wait_for_request(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 6)
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(client.disconnect(), 6)
    assert client.session is None and client._skills is None
    assert_one_process_gone(tmp_path)
