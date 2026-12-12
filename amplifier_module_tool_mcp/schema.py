"""Offline JSON Schema validation in a time-bounded disposable subprocess.

Schemas and instances are untrusted. The worker has no reference retriever:
external refs cannot trigger HTTP or filesystem reads. Killing a timed-out
validator stops pathological regex/recursive-schema work rather than leaving a
thread running. This is a computation boundary, not a security sandbox.
"""

import asyncio
import json
import math
import subprocess
import sys
import threading
import time
from pathlib import Path

from jsonschema.validators import validator_for


class SchemaValidationError(ValueError):
    pass


def _shape(value, *, max_bytes=1_000_000, max_depth=64, max_nodes=20_000):
    pending = [(value, 0)]
    count, size = 0, 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > max_depth or count > max_nodes:
            raise SchemaValidationError("MCP JSON exceeds validation complexity limits")
        if type(item) in (dict, list):
            # Check width before expanding it into a second allocation.
            if len(item) > max_nodes - count - len(pending):
                raise SchemaValidationError("MCP JSON exceeds validation complexity limits")
            size += 2 + 2 * max(0, len(item) - 1)
        if type(item) is dict:
            for key in item:
                if type(key) is not str:
                    raise SchemaValidationError("MCP JSON object keys must be strings")
                if len(key) > max_bytes:
                    raise SchemaValidationError("MCP JSON exceeds validation size limit")
                size += len(json.dumps(key).encode()) + 2
                if size > max_bytes:
                    raise SchemaValidationError("MCP JSON exceeds validation size limit")
            pending.extend((v, depth + 1) for v in item.values())
        elif type(item) is list:
            pending.extend((v, depth + 1) for v in item)
        else:
            if type(item) is str and len(item) > max_bytes:
                raise SchemaValidationError("MCP JSON exceeds validation size limit")
            if item is not None and type(item) not in (str, bool, int, float):
                raise SchemaValidationError("MCP value must be exact JSON")
            if type(item) is int and item.bit_length() > max_bytes * 4:
                raise SchemaValidationError("MCP JSON exceeds validation size limit")
            try:
                size += len(json.dumps(item, allow_nan=False).encode())
            except (ValueError, OverflowError):
                raise SchemaValidationError("MCP value must be finite JSON") from None
        if size > max_bytes:
            raise SchemaValidationError("MCP JSON exceeds validation size limit")


def validate_schema(schema):
    """Cheap catalog preflight; expensive validation always runs in the worker."""
    if not isinstance(schema, dict):
        raise SchemaValidationError("MCP schema must be an object")
    _shape(schema, max_bytes=256_000)
    if "$schema" in schema and validator_for(schema, default=None) is None:
        raise SchemaValidationError("Unsupported MCP JSON Schema dialect")


def _validate_bounded(payload, deadline, cancelled):
    """Own process creation, communication and cleanup in one bounded thread.

    A fresh isolated interpreter executes only our trusted worker file. Unlike
    multiprocessing spawn, it never imports/reruns the host's __main__, needs no
    host main guard, and works from stdin/notebooks and Windows selector loops.
    No schema, argument or credential is placed in argv, files or diagnostics.
    """
    if cancelled.is_set():
        return
    if time.monotonic() >= deadline:
        raise SchemaValidationError("MCP schema validation exceeded its time limit")
    process = None
    exchange = None
    exchange_started = False
    response = []
    errors = []
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(__file__).with_name("_schema_worker.py"))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            # Avoid a console flash for Windows GUI hosts using normal Python.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if time.monotonic() >= deadline:
            raise SchemaValidationError("MCP schema validation exceeded its time limit")
        if cancelled.is_set():
            return
        def communicate():
            try:
                response.append(process.communicate(payload)[0])
            except Exception as exc:
                errors.append(type(exc).__name__)
        # Older supported Windows CPython versions write stdin synchronously
        # inside communicate(), before its timeout check. A bounded owner must
        # remain able to kill/reap a child that never consumes a large payload.
        exchange = threading.Thread(target=communicate, name="mcp-schema-io", daemon=True)
        exchange.start()
        exchange_started = True
        while exchange.is_alive():
            if cancelled.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SchemaValidationError("MCP schema validation exceeded its time limit")
            exchange.join(timeout=min(.02, remaining))
        if time.monotonic() >= deadline:
            raise SchemaValidationError("MCP schema validation exceeded its time limit")
        output = response[0] if response and not errors else None
        if output == b"dependencies_missing":
            raise SchemaValidationError(
                "Install MCP validation dependencies into the selected Python environment; "
                "isolated workers cannot use PYTHONPATH or user-site-only dependencies")
        if process.returncode != 0 or output not in (b"ok", b"invalid", b"schema_error"):
            raise SchemaValidationError("MCP schema validator exited without a valid result")
        if output == b"invalid":
            raise SchemaValidationError("MCP value does not match its declared schema")
        if output == b"schema_error":
            raise SchemaValidationError("MCP schema is invalid or has an unresolved offline reference")
    except (OSError, RuntimeError):
        raise SchemaValidationError("MCP schema validator could not start") from None
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                raise SchemaValidationError("MCP validator process did not terminate") from None
            finally:
                if exchange_started:
                    exchange.join(timeout=1)
                    if exchange.is_alive():
                        raise SchemaValidationError("MCP validator pipes did not close")
                process.stdin.close()
                process.stdout.close()


async def validate(schema, instance, *, timeout=3):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("MCP validation timeout must be positive and finite")
    deadline = time.monotonic() + timeout
    if schema != {} and getattr(sys, "frozen", False):
        # A frozen app's executable is not a Python CLI. Relaunching it with
        # worker flags can restart the UI/service recursively. Do not guess.
        raise SchemaValidationError("MCP validation requires a normal Python installation; frozen executables are unsupported")
    cancelled = threading.Event()
    loop = asyncio.get_running_loop()
    task = loop.create_future()
    def settled(error):
        # Cleanup is complete, but do not settle the caller until the owner
        # itself has exited. No event-loop-blocking join is necessary.
        if owner.is_alive():
            loop.call_later(.001, settled, error)
        elif error is None:
            task.set_result(None)
        else:
            task.set_exception(error)
    def run():
        try:
            validate_schema(schema)
            _shape(instance)
            if time.monotonic() >= deadline:
                raise SchemaValidationError("MCP schema validation exceeded its time limit")
            if schema != {}:
                # Encoding is off the event loop and only after scalar/width
                # checks, which cannot allocate an unbounded duplicate value.
                payload = json.dumps([schema, instance], allow_nan=False).encode()
                _validate_bounded(payload, deadline, cancelled)
        except Exception as exc:
            loop.call_soon_threadsafe(settled, exc)
        else:
            loop.call_soon_threadsafe(settled, None)
    # Do not queue behind unrelated default-executor jobs: the deadline includes
    # the complete worker lifecycle, and cleanup retains this exact owner.
    owner = threading.Thread(target=run, name="mcp-schema-owner", daemon=True)
    try:
        owner.start()
    except RuntimeError:
        raise SchemaValidationError("MCP validator owner could not start") from None
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        # Repeated task.cancel() must not abandon the thread/process owner.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if task.done() and not task.cancelled():
            task.exception()
        raise