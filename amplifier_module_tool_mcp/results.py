"""Lossless wire-shaped values, with an explicit aggregate size limit."""

import copy
import json
import hashlib


class ResultTooLarge(ValueError):
    """The remote operation returned, but its result exceeds the caller's limit."""


def wire(value):
    """Keep aliases, extension metadata and explicit null; omit absent fields."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if isinstance(value, dict):
        return {k: wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire(v) for v in value]
    return copy.deepcopy(value)


def bounded_result(value, max_bytes=1_000_000):
    result = wire(value)
    if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode()) > max_bytes:
        raise ResultTooLarge("MCP result exceeds the size limit; the operation was not replayed")
    return result


def native_tool_result(*, success, output, error=None):
    """Deliver images through Core's typed boundary, never base64 in model text.

    The output keeps the original metadata and a digest/index reference in place
    of image bytes. Audio has no Core content type and remains bounded MCP data;
    it is not advertised as playable/model audio support.
    """
    from amplifier_core import ToolResult

    images = []
    def project(value):
        if isinstance(value, dict):
            if value.get("type") == "image" and isinstance(value.get("data"), str):
                data = value["data"]
                images.append({"type": "image", "source": {
                    "type": "base64", "media_type": value["mimeType"], "data": data}})
                return {**{k: project(v) for k, v in value.items() if k != "data"},
                        "data": {"contentIndex": len(images),
                                 "encoding": "base64",
                                 "sha256": hashlib.sha256(data.encode()).hexdigest()}}
            return {k: project(v) for k, v in value.items()}
        if isinstance(value, list):
            return [project(v) for v in value]
        return value
    projected = project(output)
    content = ([{"type": "text", "text": json.dumps(projected, ensure_ascii=False)}, *images]
               if images else None)
    return ToolResult(success=success, output=projected, error=error, content=content)