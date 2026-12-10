"""Reporting contracts only: no build/install/network preparation."""
import sys
import subprocess

import pytest

from tests import run_installed_portability as harness
from tests.run_installed_portability import run, inventory


def test_timeout_keeps_partial_output_and_cleanup_limit(tmp_path):
    output = tmp_path / "timeout.log"
    with pytest.raises(subprocess.TimeoutExpired):
        run([sys.executable, "-u", "-c",
             "import time; print('partial-fixture',flush=True); time.sleep(10)"],
            cwd=tmp_path, output=output, timeout=.4)
    assert "partial-fixture" in output.read_text()
    assert "unverified on command timeout" in output.with_suffix(".log.timeout.json").read_text()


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