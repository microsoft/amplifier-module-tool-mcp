"""Full SDK parsing and Skills-only byte projection; no previews or truncation."""
import base64
import hashlib
import json

import pytest

from amplifier_module_tool_mcp.results import ResultTooLarge
from amplifier_module_tool_mcp.skills_transport import SKILL_RAW_BYTES, SKILL_WIRE_BYTES
from tests.test_modern_features import connected

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(90)]


@pytest.mark.parametrize("transport", ["stdio", "http", "http-sse"])
@pytest.mark.parametrize("kind", ["text", "binary", "overflow"])
async def test_full_skill_resource_limit_keeps_exact_bytes(monkeypatch, transport, kind):
    async with connected(monkeypatch, "http" if transport == "http-sse" else transport,
                         mode="sse" if transport == "http-sse" else "normal") as (c, _):
        assert c.max_result_bytes == 1_000_000
        uri = "skill://large/" + kind
        if kind == "overflow":
            with pytest.raises(ResultTooLarge): await c.skills_read_resource(uri, timeout=60)
        else:
            result = await c.skills_read_resource(uri, timeout=60)
            assert "text" not in result["contents"][0]
            raw = base64.b64decode(result["contents"][0]["blob"], validate=True)
            size = SKILL_RAW_BYTES
            expected = (b"\x00" * size if kind == "text" else
                        (b"\x00\r\n\xc3\xbc" * ((size + 4) // 5))[:size])
            assert len(raw) == size and hashlib.sha256(raw).digest() == hashlib.sha256(expected).digest()
            assert len(json.dumps(result, ensure_ascii=False).encode()) <= SKILL_WIRE_BYTES < 48_000_000
            # Ordinary resource and tool results retain the original ceiling.
            with pytest.raises(ResultTooLarge):
                await c.request("read_resource", "skill://large/ordinary-text", timeout=60)
        assert c.is_connected and c.max_result_bytes == 1_000_000
        assert (await c.invoke_tool("echo", {}, context="after-large")).kind == "complete"
