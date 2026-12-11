"""Finite reproducible benchmark; run ``python -m tests.benchmark_validation``.

Prints raw wall-clock samples and source hashes, never schema/instance payloads.
No performance assertions: measurements are evidence, not a machine-speed gate.
The same harness runs against the baseline and candidate installed module.
"""
import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import multiprocessing
import platform
import statistics
import sys
import time
from pathlib import Path

from amplifier_module_tool_mcp import connection, schema
from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.wrapper import MCPToolWrapper

SMALL = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
LARGE_SCHEMA = {"type": "object", "properties": {
    f"key{i}": {"type": "integer", "minimum": 0} for i in range(750)}}
LARGE_INSTANCE = {f"key{i}": i for i in range(750)}
LARGE_VALUE = {"value": "x" * 200_000}


async def measure(operation, samples, *, expected="success"):
    durations, outcomes = [], []
    for _ in range(samples):
        start = time.perf_counter()
        try:
            await operation()
            outcome = "success"
        except schema.SchemaValidationError:
            outcome = "validation_error"
        durations.append(round((time.perf_counter() - start) * 1000, 3))
        outcomes.append(outcome)
        if outcome != expected:
            raise RuntimeError(f"Benchmark expected {expected}, observed {outcome}")
    return {"samples_ms": durations, "outcomes": outcomes,
            "median_ms": round(statistics.median(durations), 3),
            "min_ms": min(durations), "max_ms": max(durations)}


async def run(samples):
    results = {}
    cases = {
        "schema_input_small": (SMALL, {"value": "tiny"}, "success", 3),
        "schema_instance_large": (SMALL, LARGE_VALUE, "success", 3),
        "schema_large": (LARGE_SCHEMA, LARGE_INSTANCE, "success", 3),
        "schema_invalid_value": (SMALL, {"value": 1}, "validation_error", 3),
        "schema_invalid_definition": ({"type": "not-a-type"}, {}, "validation_error", 3),
        "schema_external_ref": ({"$ref": "https://must-not-fetch.invalid/schema"}, {}, "validation_error", 3),
        "schema_unknown_dialect": ({"$schema": "https://unsupported.invalid/dialect"}, {}, "validation_error", 3),
        "schema_pathological_regex": ({"type": "string", "pattern": "^(a+)+$"}, "a" * 40 + "!", "validation_error", .4),
    }
    for name, (definition, instance, expected, timeout) in cases.items():
        async def operation():
            await schema.validate(definition, instance, timeout=timeout)
        results[name] = await measure(operation, samples, expected=expected)
        results[name]["schema_bytes"] = len(json.dumps(definition).encode())
        results[name]["instance_bytes"] = len(json.dumps(instance).encode())
    peer = str(Path(__file__).parent / "fixtures" / "benchmark_peer.py")
    client = connection.Connection({"command": sys.executable, "args": ["-I", peer]})
    try:
        start = time.perf_counter()
        await client.ready
        await client.all_tools()
        results["connect_discover_ms"] = round((time.perf_counter() - start) * 1000, 3)
        for name in ("input_only", "input_output"):
            for size, value in (("small", {"value": "tiny"}), ("large", LARGE_VALUE)):
                async def operation():
                    result = await client.request("call_tool", name, value)
                    assert result["structuredContent"] == value
                results[f"mcp_{name}_{size}"] = await measure(operation, samples)
        for name, value in (("input_only", {"value": 1}), ("invalid_output", {"value": "tiny"})):
            async def operation():
                await client.request("call_tool", name, value)
            results[f"mcp_invalid_{name}"] = await measure(operation, samples, expected="validation_error")
        result = await client.request("call_tool", "input_only", {"value": "recovered"})
        results["recovery"] = {"connected": client.is_connected, "server_calls": result["_meta"]["calls"]}
    finally:
        await client.close()
    native = MCPClient("benchmark", sys.executable, ["-I", peer], discovery="tools")
    try:
        await native.connect()
        wrapper = MCPToolWrapper("benchmark", next(t for t in native.get_tools() if t["name"] == "input_output"),
                                 native, None)
        async def operation():
            result = await wrapper.execute({"value": "tiny"})
            assert result.success and result.output["structured_content"] == {"value": "tiny"}
        results["native_core_wrapper_input_output"] = await measure(operation, samples)
    finally:
        await native.disconnect()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--label", default="candidate")
    args = parser.parse_args()
    if not 1 <= args.samples <= 100:
        parser.error("samples must be 1..100")
    print(json.dumps({
        "label": args.label, "platform": platform.platform(), "machine": platform.machine(),
        "python": sys.version, "executable": sys.executable,
        "packages": dict(sorted((d.metadata["Name"], d.version) for d in importlib.metadata.distributions())),
        "source_sha256": {m.__name__: hashlib.sha256(Path(m.__file__).read_bytes()).hexdigest()
                          for m in (schema, connection)},
        "helper_sha256": (hashlib.sha256(Path(schema.__file__).with_name("_schema_worker.py").read_bytes()).hexdigest()
                          if Path(schema.__file__).with_name("_schema_worker.py").exists() else None),
        "results": asyncio.run(run(args.samples)),
    }, indent=2))


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()