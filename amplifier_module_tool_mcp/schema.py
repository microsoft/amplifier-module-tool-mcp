"""Offline JSON Schema validation in a time-bounded disposable subprocess.

Schemas and instances are untrusted. The worker has no reference retriever:
external refs cannot trigger HTTP or filesystem reads. Killing a timed-out
validator stops pathological regex/recursive-schema work rather than leaving a
thread running. This is a computation boundary, not a security sandbox.
"""

import asyncio
import json
import multiprocessing

from jsonschema import Draft202012Validator
from jsonschema.validators import validator_for
from referencing import Registry


class SchemaValidationError(ValueError):
    pass


def _shape(value, *, max_bytes=1_000_000, max_depth=64, max_nodes=20_000):
    pending = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > max_depth or count > max_nodes:
            raise SchemaValidationError("MCP JSON exceeds validation complexity limits")
        if isinstance(item, dict):
            pending.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, list):
            pending.extend((v, depth + 1) for v in item)
    if len(json.dumps(value, allow_nan=False).encode()) > max_bytes:
        raise SchemaValidationError("MCP JSON exceeds validation size limit")


def _validator(schema):
    _shape(schema, max_bytes=256_000)
    cls = validator_for(schema, default=None) if "$schema" in schema else Draft202012Validator
    if cls is None:
        raise SchemaValidationError("Unsupported MCP JSON Schema dialect")
    cls.check_schema(schema)
    return cls(schema, registry=Registry())


def _validate_worker(pipe, schema, instance):
    try:
        _shape(instance)
        validator = _validator(schema)
        error = next(validator.iter_errors(instance), None)
        # Do not echo schema/argument values (they may contain credentials).
        pipe.send(None if error is None else "MCP value does not match its declared schema")
    except BaseException as exc:
        pipe.send(f"MCP schema validation failed ({type(exc).__name__})")
    finally:
        pipe.close()


def validate_schema(schema):
    """Cheap catalog preflight; expensive validation always runs in the worker."""
    if not isinstance(schema, dict):
        raise SchemaValidationError("MCP schema must be an object")
    _shape(schema, max_bytes=256_000)
    if "$schema" in schema and validator_for(schema, default=None) is None:
        raise SchemaValidationError("Unsupported MCP JSON Schema dialect")


def _validate_bounded(schema, instance, timeout):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_validate_worker, args=(sender, schema, instance))
    try:
        process.start()
        sender.close()
        if not receiver.poll(timeout):
            raise SchemaValidationError("MCP schema validation exceeded its time limit")
        message = receiver.recv()
        if message:
            raise SchemaValidationError(message)
    finally:
        sender.close()
        receiver.close()
        if process.pid:
            if process.is_alive():
                process.terminate()
            process.join(timeout=1)
            if process.is_alive():
                process.kill()
                process.join(timeout=1)
            if process.is_alive():
                raise SchemaValidationError("MCP validator process did not terminate")
            process.close()


async def validate(schema, instance, *, timeout=3):
    validate_schema(schema)
    _shape(instance)
    # The thread only owns a bounded child process; cancellation joins cleanup.
    task = asyncio.create_task(asyncio.to_thread(_validate_bounded, schema, instance, timeout))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise