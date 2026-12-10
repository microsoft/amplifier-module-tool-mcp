"""Lossless wire-shaped values, with an explicit aggregate size limit."""

import copy
import json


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