"""Reporting contracts only: no build/install/network preparation."""
import sys
import subprocess
import json
import os
from pathlib import Path
import time

import pytest

from tests import run_installed_portability as harness
from tests.run_installed_portability import run, inventory


def assert_no_live_process(pid):
    """Check the actual fixture PID, independently of the cleanup sidecar."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes as w
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        api.OpenProcess.restype = w.HANDLE
        api.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        api.WaitForSingleObject.restype = w.DWORD
        api.CloseHandle.argtypes = [w.HANDLE]
        api.CloseHandle.restype = w.BOOL
        handle = api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE only.
        if not handle:
            # A missing PID is absent; access denied is NOT cleanup evidence.
            assert ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER
            return
        try:
            assert api.WaitForSingleObject(handle, 2000) == 0  # Signalled: exited.
        finally:
            assert api.CloseHandle(handle)
    else:
        deadline = time.monotonic() + 2
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            # A killed orphan can remain a zombie until init reaps it. A zombie
            # is not running; retain that distinction from PID absence.
            if sys.platform.startswith("linux"):
                try:
                    state = Path(f"/proc/{pid}/stat").read_text()
                except FileNotFoundError:
                    return
                if state.rsplit(") ", 1)[1][0] == "Z":
                    return
            else:
                result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                        capture_output=True, text=True, timeout=1)
                if (result.returncode == 1 and not result.stdout.strip()
                        or result.returncode == 0 and result.stdout.lstrip().startswith("Z")):
                    return
                assert result.returncode == 0, result.stderr
            # SIGKILL delivery is asynchronous; observe exit, never send a
            # second cleanup signal or equate a transient running state to gone.
            assert time.monotonic() < deadline, f"Fixture process {pid} remains live"
            time.sleep(.01)


def test_timeout_keeps_partial_output_and_cleanup(tmp_path):
    output = tmp_path / "timeout.log"
    with pytest.raises(subprocess.TimeoutExpired):
        run([sys.executable, "-u", "-c",
             "import time; print('partial-fixture',flush=True); time.sleep(10)"],
            cwd=tmp_path, output=output, timeout=.4)
    assert "partial-fixture" in output.read_text()
    cleanup = json.loads(output.with_suffix(".log.timeout.json").read_text())["cleanup"]
    assert cleanup["launcher_reaped"]
    if os.name == "nt":
        assert cleanup["active_processes"] == 0


def test_inventory_records_versions_and_source_hashes(tmp_path, monkeypatch):
    # Unit-test the report expression against this source environment. The
    # installed harness separately exercises its actual isolated subprocess.
    import contextlib
    import io
    def local_run(command, *, cwd, output):
        assert command[1:3] == ["-I", "-c"]
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            exec(command[3], {})
        output.write_text(text.getvalue())
    monkeypatch.setattr(harness, "run", local_run)
    output = tmp_path / "environment.json"
    inventory(sys.executable, tmp_path, output)
    import json
    result = json.loads(output.read_text())
    assert result["packages"]["jsonschema"]
    assert len(result["module_sources"]["schema.py"]) == 64
    assert len(result["module_sources"]["_schema_worker.py"]) == 64


@pytest.mark.parametrize("leader_exits", [False, True])
def test_timeout_contains_descendant_with_inherited_pipes(tmp_path, leader_exits):
    child = "import time; time.sleep(20)"
    code = ("import subprocess,sys,time; "
            f"p=subprocess.Popen([sys.executable,'-c',{child!r}]); "
            "print(p.pid,flush=True); " + ("pass" if leader_exits else "time.sleep(20)"))
    output = tmp_path / "tree.log"
    command = [sys.executable, "-u", "-c", code]
    if not leader_exits:
        # The blocking leader still MUST time out on every platform.
        with pytest.raises(subprocess.TimeoutExpired):
            run(command, cwd=tmp_path, output=output, timeout=1)
        cleanup = json.loads(output.with_suffix(".log.timeout.json").read_text())["cleanup"]
    else:
        # Original Windows run48607718058 completed successfully here: unlike
        # POSIX descriptors, the grandchild need not inherit the captured pipe
        # handles. Either EOF/completion or pipe timeout is legitimate after
        # the leader exits. Both paths must remove the actual live descendant.
        try:
            run(command, cwd=tmp_path, output=output, timeout=1)
        except subprocess.TimeoutExpired:
            cleanup = json.loads(output.with_suffix(".log.timeout.json").read_text())["cleanup"]
        else:
            cleanup = json.loads(output.with_suffix(".log.cleanup.json").read_text())
    assert cleanup["launcher_reaped"]
    pid = int(output.read_text().splitlines()[0])
    if os.name == "nt":
        assert cleanup["kind"] == "windows_job"
        assert cleanup["active_processes"] == 0
    else:
        assert cleanup["kind"] == "posix_process_group"
    assert_no_live_process(pid)


def test_cleanup_pid_check_rejects_running_process():
    with pytest.raises(AssertionError):
        assert_no_live_process(os.getpid())


def test_junit_missing_or_skipped_mandatory_e2e_rejected(tmp_path):
    xml = tmp_path / "results.xml"
    for text in ("<testsuites><testsuite/></testsuites>",
                 '<testsuites><testsuite><testcase name="test_real_server_connect_discover_call_disconnect"><skipped/></testcase></testsuite></testsuites>'):
        xml.write_text(text)
        with pytest.raises(RuntimeError, match="incomplete"):
            harness.require_test_results(xml)


def test_success_cleans_lingering_descendant(tmp_path):
    child = "import time; time.sleep(20)"
    command = ("import subprocess,sys; "
               f"p=subprocess.Popen([sys.executable,'-c',{child!r}], stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
               "print(p.pid,flush=True)")
    output = tmp_path / "success-tree.log"
    run([sys.executable, "-c", command], cwd=tmp_path, output=output, timeout=5)
    cleanup = json.loads(output.with_suffix(".log.cleanup.json").read_text())
    assert cleanup["launcher_reaped"]
    if os.name == "nt":
        assert cleanup["active_processes"] == 0
    assert_no_live_process(int(output.read_text().strip()))


if os.name == "nt":
    def test_unavailable_windows_job_cannot_launch_target(tmp_path):
        from tests import contained_command
        marker = tmp_path / "must-not-exist"
        result = subprocess.run(
            [sys.executable, "-I", "-S", contained_command.__file__, "Local\\missing-mcp-test-job",
             sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
            capture_output=True, timeout=5)
        assert result.returncode != 0 and not marker.exists()