"""Reporting contracts only: no build/install/network preparation."""
import sys
import subprocess
import json
import os

import pytest

from tests import run_installed_portability as harness
from tests.run_installed_portability import run, inventory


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
    with pytest.raises(subprocess.TimeoutExpired):
        run([sys.executable, "-u", "-c", code], cwd=tmp_path, output=output, timeout=1)
    pid = int(output.read_text().splitlines()[0])
    if os.name == "nt":
        cleanup = json.loads(output.with_suffix(".log.timeout.json").read_text())["cleanup"]
        assert cleanup["active_processes"] == 0
    else:
        # A killed orphan can briefly remain a zombie until init reaps it.
        from pathlib import Path
        state = Path(f"/proc/{pid}/stat")
        assert not state.exists() or state.read_text().split(") ")[1][0] == "Z"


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


if os.name == "nt":
    def test_unavailable_windows_job_cannot_launch_target(tmp_path):
        from tests import contained_command
        marker = tmp_path / "must-not-exist"
        result = subprocess.run(
            [sys.executable, "-I", "-S", contained_command.__file__, "Local\\missing-mcp-test-job",
             sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
            capture_output=True, timeout=5)
        assert result.returncode != 0 and not marker.exists()