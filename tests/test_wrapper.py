"""Tests for MCP tool wrapper."""

import json

import pytest
from amplifier_core import ToolResult
from mcp.types import CallToolResult

from mcp.shared.exceptions import MCPError
from amplifier_module_tool_mcp.wrapper import MCPToolWrapper


class MockMCPClient:
    """Mock MCP client for testing."""

    def __init__(self):
        self.call_count = 0
        self.last_tool_name = None
        self.last_arguments = None

    async def call_tool(self, tool_name: str, arguments: dict):
        """Mock call_tool method."""
        self.call_count += 1
        self.last_tool_name = tool_name
        self.last_arguments = arguments

        return CallToolResult(content=[{"type": "text", "text": "Mock tool output"}])


@pytest.mark.asyncio
async def test_wrapper_initialization(sample_tool_def, mock_hooks):
    """Test tool wrapper initialization."""
    client = MockMCPClient()
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)

    assert wrapper.server_name == "test-server"
    assert wrapper.tool_name == "test_tool"
    assert wrapper.name == "mcp_test-server_test_tool"
    assert wrapper.description == "A test tool"
    assert "properties" in wrapper.input_schema


@pytest.mark.asyncio
async def test_wrapper_execute(sample_tool_def, mock_hooks):
    """Test tool execution through wrapper."""
    client = MockMCPClient()
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)

    # Execute tool
    result = await wrapper.execute({"input": "test"})

    # Verify result is ToolResult
    assert isinstance(result, ToolResult)
    assert result.success is True
    assert isinstance(result.output, dict)
    assert "content" in result.output
    assert "Mock tool output" in result.output["content"]
    assert client.call_count == 1
    assert client.last_tool_name == "test_tool"
    assert client.last_arguments == {"input": "test"}


@pytest.mark.asyncio
async def test_native_images_use_typed_core_content_without_text_base64(sample_tool_def, mock_hooks):
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ioAAAAASUVORK5CYII="
    class ImageClient:
        async def call_tool(self, *args):
            return CallToolResult(content=[{"type": "image", "mimeType": "image/png", "data": png}],
                                  _meta={"ui": {"resourceUri": "ui://fixture"}})
    result = await MCPToolWrapper("fixture", sample_tool_def, ImageClient(), mock_hooks).execute({})
    assert result.success
    assert result.content[1].type == "image"
    dumped = result.model_dump()
    assert dumped["content"][1]["source"]["data"] == png
    assert png not in result.get_serialized_output()
    assert png not in dumped["content"][0]["text"]
    assert result.output["mcp_result"]["_meta"]["ui"]["resourceUri"] == "ui://fixture"


@pytest.mark.asyncio
async def test_structured_content_cannot_bypass_native_size_limit(sample_tool_def, mock_hooks):
    class LargeClient:
        async def call_tool(self, *args):
            return CallToolResult(content=[], structured_content={"large": "x" * 10000})
    result = await MCPToolWrapper("fixture", sample_tool_def, LargeClient(), mock_hooks,
                                  max_content_size=100).execute({})
    assert not result.success
    assert "size limit" in result.error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("business", [
    {"type": "image", "data": "not media"},
    {"type": "image", "data": "not media", "mimeType": "business/value"},
    {"content": [{"type": "image", "data": "nested business data"}]},
])
async def test_image_shaped_business_json_is_not_protocol_media(sample_tool_def, mock_hooks, business):
    class BusinessClient:
        async def call_tool(self, *args):
            return CallToolResult(content=[], structured_content=business, _meta=business)
    result = await MCPToolWrapper("fixture", sample_tool_def, BusinessClient(), mock_hooks).execute({})
    assert result.success and result.content is None
    assert result.output["structured_content"] == business
    assert result.output["mcp_result"]["structuredContent"] == business
    assert result.output["mcp_result"]["_meta"] == business


@pytest.mark.asyncio
async def test_wrapper_error_handling(sample_tool_def, mock_hooks):
    """Test tool wrapper error handling."""

    class FailingClient:
        async def call_tool(self, tool_name: str, arguments: dict):
            raise RuntimeError("Tool execution failed")

    client = FailingClient()
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)

    # Execute tool (should handle error gracefully)
    result = await wrapper.execute({"input": "test"})

    # Verify result is ToolResult with error
    assert isinstance(result, ToolResult)
    assert result.success is False
    assert result.error is not None
    assert "message" in result.error


@pytest.mark.asyncio
async def test_tool_name_sanitization(mock_hooks):
    """Test that tool names with special characters are sanitized."""
    client = MockMCPClient()

    tool_def = {
        "name": "get user.info (v2)",
        "description": "Get user info",
        "input_schema": {"type": "object", "properties": {}},
    }

    wrapper = MCPToolWrapper("test-server", tool_def, client, mock_hooks)

    # Only a-zA-Z0-9_- should remain in the name
    assert " " not in wrapper.name
    assert "." not in wrapper.name
    assert "(" not in wrapper.name
    assert ")" not in wrapper.name
    assert wrapper.name == "mcp_test-server_get_user_info__v2_"


@pytest.mark.asyncio
async def test_tool_input_schema_json_serializable(sample_tool_def, mock_hooks):
    """Test that the tool input_schema is fully JSON-serializable."""
    client = MockMCPClient()
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)

    # Must not raise TypeError
    serialized = json.dumps(wrapper.input_schema)
    assert isinstance(serialized, str)


@pytest.mark.asyncio
async def test_wrapper_execute_surfaces_structured_content(sample_tool_def, mock_hooks):
    """structuredContent/structured_content from the server is surfaced, not discarded."""

    class StructuredResultClient:
        async def call_tool(self, tool_name: str, arguments: dict):
            return CallToolResult(content=[{"type": "text", "text": "text form"}],
                                  structured_content={"result": 5})

    client = StructuredResultClient()
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)

    result = await wrapper.execute({"input": "test"})

    assert result.success is True
    assert result.output is not None
    assert result.output["structured_content"] == {"result": 5}


@pytest.mark.asyncio
async def test_wrapper_execute_structured_content_absent_defaults_to_none(
    sample_tool_def, mock_hooks
):
    """A server that never returns structuredContent gets None, not an error.

    structuredContent is genuinely optional -- absence must not raise
    (unlike a renamed-but-mandatory field, which sdk_field still refuses to
    silently default).
    """
    client = (
        MockMCPClient()
    )  # MockResult above has no structured_content attribute at all
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)

    result = await wrapper.execute({"input": "test"})

    assert result.success is True
    assert result.output is not None
    assert result.output["structured_content"] is None


@pytest.mark.asyncio
async def test_wrapper_execute_surfaces_mcp_protocol_error(sample_tool_def, mock_hooks):
    """An MCPProtocolError raised by the client is distinguished from a generic failure.

    Its code/data/explanation must be preserved in ToolResult.error so a
    caller can tell a protocol-level rejection (real JSON-RPC error code)
    apart from a transport failure (connection refused, timeout, etc.).
    """

    class ProtocolFailingClient:
        async def call_tool(self, tool_name: str, arguments: dict):
            raise MCPError(
                code=-32021,
                message="missing capability",
                data={"requiredCapabilities": ["elicitation"]},
            )

    client = ProtocolFailingClient()
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)

    result = await wrapper.execute({"input": "test"})

    assert isinstance(result, ToolResult)
    assert result.success is False
    assert result.error is not None
    assert result.error["mcp_error_code"] == -32021
    assert result.error["mcp_error_data"] == {"requiredCapabilities": ["elicitation"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wire_result", "success", "text", "structured"),
    [
        ({"content": []}, True, "", None),
        (
            {
                "content": [{"type": "text", "text": "Created work"}],
                "isError": False,
                "structuredContent": {"id": "work-1"},
            },
            True,
            "Created work",
            {"id": "work-1"},
        ),
        ({"content": [], "isError": True}, False, "", None),
        (
            {
                "content": [{"type": "text", "text": "Invalid source_input_id"}],
                "isError": True,
                "structuredContent": {"reason": "unknown_source"},
            },
            False,
            "Invalid source_input_id",
            {"reason": "unknown_source"},
        ),
    ],
    ids=["default-success", "structured-success", "empty-error", "structured-error"],
)
async def test_wrapper_preserves_sdk_tool_result_status(
    sample_tool_def, mock_hooks, wire_result, success, text, structured
):
    """A valid MCP tool refusal is not success or a JSON-RPC/transport error.

    Parse the protocol envelope through the actual installed SDK. This covers
    its real default and field aliases on both supported SDK major versions.
    """
    sdk_result = CallToolResult.model_validate(wire_result)

    class ResultClient:
        calls = 0

        async def call_tool(self, name, arguments):
            self.calls += 1
            return sdk_result

    client = ResultClient()
    wrapper = MCPToolWrapper("test-server", sample_tool_def, client, mock_hooks)
    result = await wrapper.execute({"input": "test"})

    assert result.success is success
    assert result.output["content"] == text
    assert result.output["structured_content"] == structured
    assert result.output["mcp_server"] == "test-server"
    assert result.output["mcp_tool"] == "test_tool"
    assert result.output["content_size_chars"] == len(text)
    assert result.output["content_truncated"] is False
    assert client.calls == 1
    if success:
        assert result.error is None
    else:
        assert result.error["mcp_is_error"] is True
        assert result.error["message"]
        assert result.error["mcp_server"] == "test-server"
        assert result.error["mcp_tool"] == "test_tool"
        assert "mcp_error_code" not in result.error
        assert "mcp_error_data" not in result.error
