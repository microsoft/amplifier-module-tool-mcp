"""Finite portable validator launch/cleanup contracts; no network or real account."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from amplifier_module_tool_mcp import schema

pytestmark = pytest.mark.timeout(20)
SIMPLE = {"type": "object", "properties": {"value": {"type": "string"}}}


@pytest.fixture
def processes(monkeypatch):
    """Retain real OS process handles, not multiprocessing's incomplete registry."""
    started = []
    original = subprocess.Popen
    def tracked(*args, **kwargs):
        process = original(*args, **kwargs)
        started.append(process)
        return process
    monkeypatch.setattr(schema.subprocess, "Popen", tracked)
    yield started
    # Even a failed assertion must not leak the finite fixture process.
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
        if process.stdin:
            process.stdin.close()
        if process.stdout:
            process.stdout.close()


def assert_reaped(process):
    assert process.returncode is not None
    assert process.stdin.closed and process.stdout.closed
    if os.name == "posix":
        # Not merely dead: its parent has actually consumed the exit status.
        with pytest.raises(ChildProcessError):
            os.waitpid(process.pid, os.WNOHANG)
    if os.name == "nt":
        import ctypes
        status = ctypes.c_ulong()
        assert ctypes.windll.kernel32.GetExitCodeProcess(
            ctypes.c_void_p(int(process._handle)), ctypes.byref(status))
        assert status.value != 259  # STILL_ACTIVE
    assert not [t for t in threading.enumerate() if t.name == "mcp-schema-io"]


@pytest.mark.asyncio
async def test_normal_validation_reaped(processes):
    await schema.validate(SIMPLE, {"value": "valid"})
    assert len(processes) == 1
    assert_reaped(processes[0])


@pytest.mark.asyncio
async def test_isolated_validation_does_not_write_import_caches(tmp_path, monkeypatch, processes):
    original_worker = Path(schema.__file__).with_name("_schema_worker.py")
    (tmp_path / "bytecode_probe.py").write_text("value = 'imported'\n")
    (tmp_path / "_schema_worker.py").write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(tmp_path)!r})\n"
        "import bytecode_probe\n"
        # Protect borrowed dependencies even when exercising the unfixed launch.
        "sys.dont_write_bytecode = True\n"
        "import runpy\n"
        f"runpy.run_path({str(original_worker)!r}, run_name='__main__')\n"
    )
    monkeypatch.setattr(schema, "__file__", str(tmp_path / "schema.py"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    await schema.validate(SIMPLE, {"value": "valid"})
    assert len(processes) == 1
    assert_reaped(processes[0])
    assert not list(tmp_path.rglob("*.pyc"))


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_reaping(processes, monkeypatch):
    original = schema.subprocess.Popen
    entered_kill, release_kill = threading.Event(), threading.Event()
    def paused_kill(*args, **kwargs):
        process = original(*args, **kwargs)
        kill = process.kill
        def kill_after_release():
            entered_kill.set()
            assert release_kill.wait(5), "Test cleanup release never arrived"
            kill()
        process.kill = kill_after_release
        return process
    monkeypatch.setattr(schema.subprocess, "Popen", paused_kill)
    task = asyncio.create_task(schema.validate(
        {"type": "string", "pattern": "^(a+)+$"}, "a" * 40 + "!", timeout=5))
    try:
        for _ in range(200):
            if processes:
                break
            await asyncio.sleep(.01)
        assert processes
        task.cancel()
        assert await asyncio.to_thread(entered_kill.wait, 2)
        task.cancel()
        await asyncio.sleep(.05)
        task.cancel()
        await asyncio.sleep(.05)
        assert not task.done()  # Cleanup ownership survives every cancellation.
        release_kill.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert_reaped(processes[0])
    finally:
        release_kill.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["slow_read", "early_exit", "bad_response", "dependencies"])
async def test_large_input_startup_and_worker_failure_are_bounded(processes, monkeypatch, mode):
    original = schema.subprocess.Popen
    code = {
        "slow_read": "import time; time.sleep(10)",
        "early_exit": "raise SystemExit(7)",
        "bad_response": "import sys; sys.stdin.buffer.read(); print('unexpected-private-data')",
        "dependencies": "import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'dependencies_missing')",
    }[mode]
    def fixture_worker(args, **kwargs):
        return original([sys.executable, "-I", "-c", code], **kwargs)
    monkeypatch.setattr(schema.subprocess, "Popen", fixture_worker)
    start = time.monotonic()
    with pytest.raises(schema.SchemaValidationError) as error:
        await schema.validate(SIMPLE, {"value": "x" * 250_000}, timeout=.4)
    assert "private" not in str(error.value)
    assert time.monotonic() - start < 2
    assert_reaped(processes[0])
    if mode == "dependencies":
        assert "selected Python environment" in str(error.value)


@pytest.mark.asyncio
async def test_timeout_includes_slow_start_before_payload(monkeypatch):
    original = schema._validate_bounded
    called = []
    def delayed(*args):
        time.sleep(.1)
        return original(*args)
    monkeypatch.setattr(schema, "_validate_bounded", delayed)
    monkeypatch.setattr(schema.subprocess, "Popen", lambda *args, **kwargs: called.append(True))
    with pytest.raises(schema.SchemaValidationError, match="time limit"):
        await schema.validate(SIMPLE, {}, timeout=.05)
    assert not called  # Already expired work cannot spawn after scheduling delay.


@pytest.mark.asyncio
async def test_deadline_checked_after_process_creation(processes, monkeypatch):
    original = schema.subprocess.Popen
    def slow_creation(*args, **kwargs):
        process = original(*args, **kwargs)
        time.sleep(.08)
        return process
    monkeypatch.setattr(schema.subprocess, "Popen", slow_creation)
    with pytest.raises(schema.SchemaValidationError, match="time limit"):
        await schema.validate(SIMPLE, {}, timeout=.05)
    assert_reaped(processes[0])


@pytest.mark.asyncio
async def test_already_completed_late_output_cannot_be_accepted(processes, monkeypatch):
    original = threading.Thread
    class InlineIO:
        def __init__(self, target):
            self.target = target
        def start(self):
            self.target()
            time.sleep(.1)
        def is_alive(self):
            return False
        def join(self, timeout=None):
            pass
    def thread(*args, **kwargs):
        if kwargs.get("name") == "mcp-schema-io":
            return InlineIO(kwargs["target"])
        return original(*args, **kwargs)
    monkeypatch.setattr(schema.threading, "Thread", thread)
    with pytest.raises(schema.SchemaValidationError, match="time limit"):
        await schema.validate(SIMPLE, {}, timeout=.08)
    assert_reaped(processes[0])


@pytest.mark.asyncio
async def test_preparation_and_cleanup_do_not_block_loop(monkeypatch):
    shape, bounded = schema._shape, schema._validate_bounded
    def slow_shape(*args, **kwargs):
        time.sleep(.04)
        return shape(*args, **kwargs)
    def slow_cleanup(*args, **kwargs):
        try:
            return bounded(*args, **kwargs)
        finally:
            time.sleep(.1)
    monkeypatch.setattr(schema, "_shape", slow_shape)
    monkeypatch.setattr(schema, "_validate_bounded", slow_cleanup)
    task = asyncio.create_task(schema.validate(SIMPLE, {"value": "valid"}))
    beats = 0
    while not task.done():
        await asyncio.sleep(.005)
        beats += 1
    await task
    assert beats >= 15
    assert not [t for t in threading.enumerate() if t.name.startswith("mcp-schema-")]


def test_width_and_huge_scalar_refused_before_serialization(monkeypatch):
    original = schema.json.dumps
    def bounded_dump(value, *args, **kwargs):
        if isinstance(value, (dict, list)) or (isinstance(value, str) and len(value) > 1_000_000):
            pytest.fail("Oversized input reached serialization")
        return original(value, *args, **kwargs)
    monkeypatch.setattr(schema.json, "dumps", bounded_dump)
    for value in ([0] * 20_001, dict.fromkeys(range(20_001)), "x" * 1_000_001):
        with pytest.raises(schema.SchemaValidationError):
            schema._shape(value)


@pytest.mark.asyncio
async def test_launch_failure_is_sanitized(monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("private-argument-value")
    monkeypatch.setattr(schema.subprocess, "Popen", unavailable)
    with pytest.raises(schema.SchemaValidationError, match="could not start") as error:
        await schema.validate(SIMPLE, {})
    assert "private" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_thread", ["mcp-schema-owner", "mcp-schema-io"])
async def test_thread_start_failure_closes_owned_resources(processes, monkeypatch, failed_thread):
    start = threading.Thread.start
    def fail_selected(thread):
        if thread.name == failed_thread:
            raise RuntimeError("private resource failure")
        return start(thread)
    monkeypatch.setattr(threading.Thread, "start", fail_selected)
    with pytest.raises(schema.SchemaValidationError, match="could not start"):
        await schema.validate(SIMPLE, {})
    if failed_thread == "mcp-schema-owner":
        assert not processes
    else:
        assert_reaped(processes[0])


@pytest.mark.asyncio
async def test_empty_schema_fast_path_still_checks_input_bounds(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Empty schema must not create a process")
    monkeypatch.setattr(schema.subprocess, "Popen", unexpected)
    await schema.validate({}, {"null": None, "text": "valid"})
    with pytest.raises(schema.SchemaValidationError, match="size limit"):
        await schema.validate({}, "x" * 1_000_001)
    with pytest.raises(schema.SchemaValidationError, match="complexity"):
        await schema.validate({}, [0] * 20_001)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -1, True, "3", float("nan"), float("inf")])
async def test_invalid_timeout_rejected(value):
    with pytest.raises(ValueError, match="positive"):
        await schema.validate(SIMPLE, {}, timeout=value)


@pytest.mark.asyncio
async def test_frozen_runtime_refuses_before_relaunch(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(schema.subprocess, "Popen", lambda *a, **k: pytest.fail("Frozen app relaunched"))
    with pytest.raises(schema.SchemaValidationError, match="frozen"):
        await schema.validate(SIMPLE, {})
    await schema.validate({}, None)  # No interpreter needed for the exact identity schema.


@pytest.mark.parametrize("entry", ["command", "stdin", "unguarded", "guarded", "module", "console_style", "thread"]
                         + (["windows_selector", "windows_proactor"] if os.name == "nt" else []))
def test_host_entrypoints_not_reexecuted_with_forced_spawn(tmp_path, entry):
    # This path is the actual imported module owner: source in source tests,
    # site-packages in installed-wheel tests. The child is always launched
    # outside the checkout, and its validator never imports this host script.
    owner = str(Path(schema.__file__).resolve().parent.parent)
    prefix = (
        "import sys,asyncio,multiprocessing,threading\n"
        f"sys.path.insert(0, {owner!r})\n"
        "multiprocessing.set_start_method('spawn', force=True)\n"
        "print('HOST_START', flush=True)\n"
        "from amplifier_module_tool_mcp.schema import validate\n"
    )
    call = "asyncio.run(validate({'type':'string'}, 'valid')); print('VALIDATED', flush=True)"
    body = prefix + (
        f"def main():\n    {call}\nif __name__ == '__main__':\n    main()\n"
        if entry in {"guarded", "console_style"} else call + "\n"
    )
    if entry == "thread":
        body = prefix + f"def work():\n    {call}\nthread=threading.Thread(target=work)\nthread.start()\nthread.join()\n"
    if entry.startswith("windows_"):
        policy = "WindowsSelectorEventLoopPolicy" if entry.endswith("selector") else "WindowsProactorEventLoopPolicy"
        body = prefix + f"asyncio.set_event_loop_policy(asyncio.{policy}())\n" + call + "\n"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    if entry == "command":
        command, input_text = [sys.executable, "-c", body], None
    elif entry == "stdin":
        command, input_text = [sys.executable, "-"], body
    else:
        path = tmp_path / "host_entry.py"
        path.write_text(body, encoding="utf-8")
        command = [sys.executable, "-m", "host_entry"] if entry == "module" else [sys.executable, str(path)]
        input_text = None
    result = subprocess.run(command, input=input_text, text=True, capture_output=True,
                            cwd=tmp_path, env=env, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["HOST_START", "VALIDATED"]


@pytest.mark.asyncio
async def test_offline_refs_dialects_null_and_schema_errors():
    await schema.validate({"type": "null"}, None)
    await schema.validate({"$defs": {"x": {"type": "integer"}}, "$ref": "#/$defs/x"}, 1)
    # Draft7 permits a tuple-form items that Draft2020-12 rejects.
    await schema.validate({"$schema": "http://json-schema.org/draft-07/schema#",
                           "items": [{"type": "integer"}]}, [1])
    for definition in (
        {"$ref": "file:///never-read-this"},
        {"$ref": "https://never-fetch.invalid/schema"},
        {"type": "invalid-type"},
        {"$schema": "https://unknown.invalid/dialect"},
        {"items": [{"type": "integer"}]},
    ):
        with pytest.raises(schema.SchemaValidationError):
            await schema.validate(definition, [1])


@pytest.mark.asyncio
async def test_input_invalid_zero_output_invalid_or_timeout_one_dispatch(monkeypatch):
    from amplifier_module_tool_mcp import connection
    peer = str(Path(__file__).parent / "fixtures" / "benchmark_peer.py")
    c = connection.Connection({"command": sys.executable, "args": ["-I", peer]})
    try:
        await c.ready
        await c.all_tools()
        with pytest.raises(schema.SchemaValidationError):
            await c.request("call_tool", "input_only", {"value": 1})
        # First successful request proves invalid input did not reach the server.
        assert (await c.request("call_tool", "input_only", {"value": "probe"}))["_meta"]["calls"] == 1
        with pytest.raises(schema.SchemaValidationError):
            await c.request("call_tool", "invalid_output", {"value": "mutate"})
        assert (await c.request("call_tool", "input_only", {"value": "probe"}))["_meta"]["calls"] == 3
        validate = schema.validate
        async def bounded(definition, value):
            pathological = definition.get("properties", {}).get("value", {}).get("pattern")
            await validate(definition, value, timeout=.5 if pathological else 3)
        monkeypatch.setattr(connection, "validate", bounded)
        with pytest.raises(schema.SchemaValidationError, match="time limit"):
            await c.request("call_tool", "slow_output", {"value": "mutate"})
        assert (await c.request("call_tool", "input_only", {"value": "probe"}))["_meta"]["calls"] == 5
        assert c.is_connected  # Result-validation failure is not a sticky transport failure.
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_real_stdio_image_reaches_core_typed_boundary():
    from amplifier_module_tool_mcp.client import MCPClient
    from amplifier_module_tool_mcp.wrapper import MCPToolWrapper
    peer = str(Path(__file__).parent / "fixtures" / "benchmark_peer.py")
    c = MCPClient("fixture", sys.executable, ["-I", peer], discovery="tools")
    try:
        await c.connect()
        tool = next(t for t in c.get_tools() if t["name"] == "image")
        result = await MCPToolWrapper("fixture", tool, c, None).execute({"value": "image"})
        assert result.success and result.content[1].type == "image"
        rendered = result.model_dump()
        image = rendered["content"][1]["source"]
        assert image["type"] == "base64" and image["media_type"] == "image/png"
        assert image["data"].startswith("iVBOR")
        assert image["data"] not in result.get_serialized_output()
        assert result.output["mcp_result"]["_meta"]["calls"] == 1
    finally:
        await c.disconnect()