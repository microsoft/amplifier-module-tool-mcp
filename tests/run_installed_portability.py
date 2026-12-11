"""Build and qualify normal installed wheels outside both source checkouts.

Run from the repository: python tests/run_installed_portability.py --output DIR.
Requires build/hatchling in the driving interpreter. Dependency preparation uses
PyPI; tests use only local fixtures. Creates and removes its own temporary tree.
"""
import argparse
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import xml.etree.ElementTree as ET

try:
    from tests.contained_command import execute
except ModuleNotFoundError:  # Direct script invocation starts with tests/ on sys.path.
    from contained_command import execute

BASELINE = "de352125a43b5dedaea492455024f62d30e57706"
TESTS = [
    "test_schema_portability.py", "test_shared_connection.py",
    "test_public_client_options.py", "test_connect_cancellation.py",
    "test_end_to_end.py", "test_wrapper.py", "test_portability_harness.py",
]


def run(command, *, cwd, output=None, timeout=300):
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    try:
        result = execute(command, cwd=cwd, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if output:
            output.write_bytes(exc.output or b"")
            output.with_suffix(output.suffix + ".stderr").write_bytes(exc.stderr or b"")
            output.with_suffix(output.suffix + ".timeout.json").write_text(json.dumps({
                "timeout_seconds": timeout, "command": command,
                "cleanup": getattr(exc, "cleanup", {"status": "unverified; inspect before retry"}),
            }, indent=2), encoding="utf-8")
        raise
    if output:
        output.write_bytes(result.stdout)
        output.with_suffix(output.suffix + ".stderr").write_bytes(result.stderr)
        output.with_suffix(output.suffix + ".cleanup.json").write_text(
            json.dumps(result.cleanup, indent=2), encoding="utf-8")
    if result.returncode:
        sys.stderr.buffer.write(result.stderr)
        sys.stderr.buffer.write(result.stdout[-10000:])
        raise RuntimeError(f"Command failed ({result.returncode}): {command[:3]}")
    return result.stdout


def source_hash(root):
    paths = sorted((root / "amplifier_module_tool_mcp").glob("*.py"))
    paths += [root / "pyproject.toml", root / "README.md"]
    paths += sorted((root / "tests").rglob("*.py"))
    paths += sorted((root / ".github" / "workflows").glob("*.yml"))
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def inventory(python, work, destination):
    code = (
        "import importlib.metadata as m,hashlib,pathlib,json;"
        "import amplifier_module_tool_mcp as p;"
        "root=pathlib.Path(p.__file__).parent;"
        "print(json.dumps({'packages':dict(sorted((d.metadata['Name'],d.version) for d in m.distributions())),"
        "'module_sources':{f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(root.glob('*.py'))}},indent=2))"
    )
    run([str(python), "-I", "-c", code], cwd=work, output=destination)


def require_test_results(path):
    cases = ET.parse(path).getroot().findall(".//testcase")
    counts = {"tests": len(cases), "failures": 0, "errors": 0, "skipped": 0}
    for case in cases:
        for tag in ("failure", "error", "skipped"):
            counts[{"failure": "failures", "error": "errors", "skipped": "skipped"}[tag]] += len(case.findall(tag))
    mandatory = {"test_real_server_connect_discover_call_disconnect",
                 "test_real_stdio_image_reaches_core_typed_boundary",
                 "test_repeated_cancellation_waits_for_reaping",
                 "test_input_invalid_zero_output_invalid_or_timeout_one_dispatch"}
    passed = {c.get("name") for c in cases if not any(c.find(t) is not None for t in ("failure", "error", "skipped"))}
    if any(counts[k] for k in ("failures", "errors", "skipped")) or not mandatory <= passed:
        raise RuntimeError(f"Finite installed qualification incomplete: {counts}; missing {sorted(mandatory-passed)}")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--baseline", default=BASELINE)
    parser.add_argument("--require-windows", action="store_true")
    args = parser.parse_args()
    if args.require_windows and sys.platform != "win32":
        parser.error("This job requires actual native Windows")
    if not re.fullmatch("[0-9a-f]{40}", args.baseline):
        parser.error("baseline must be an exact 40-character Git commit")
    root = Path(__file__).resolve().parents[1]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    before = source_hash(root)
    candidate = run(["git", "rev-parse", "HEAD"], cwd=root).decode().strip()
    report = {"platform": platform.platform(), "python": sys.version,
              "candidate_commit": candidate, "baseline_commit": args.baseline,
              "source_sha256": before, "checks": {}, "cleanup": "pending"}
    report["build_packages"] = dict(sorted((d.metadata["Name"], d.version)
                                           for d in importlib.metadata.distributions()))
    work = None
    try:
        with tempfile.TemporaryDirectory(prefix="mcp-portability-") as temp:
            work = Path(temp)
            source = work / "baseline"
            source.mkdir()
            archive = run(["git", "archive", args.baseline], cwd=root)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
                tf.extractall(source, filter="data")
            candidate_dist, baseline_dist = work / "candidate-dist", work / "baseline-dist"
            run([sys.executable, "-m", "build", "--no-isolation", "--outdir", str(candidate_dist), str(root)],
                cwd=work, output=output / "candidate-build.log")
            run([sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir", str(baseline_dist), str(source)],
                cwd=work, output=output / "baseline-build.log")
            wheel = next(candidate_dist.glob("*.whl"))
            sdist = next(candidate_dist.glob("*.tar.gz"))
            helper = "amplifier_module_tool_mcp/_schema_worker.py"
            expected = hashlib.sha256((root / helper).read_bytes()).hexdigest()
            with zipfile.ZipFile(wheel) as zf:
                assert hashlib.sha256(zf.read(helper)).hexdigest() == expected
            with tarfile.open(sdist) as tf:
                member = next(m for m in tf.getmembers() if m.name.endswith("/" + helper))
                assert hashlib.sha256(tf.extractfile(member).read()).hexdigest() == expected
            report["checks"]["helper_wheel_sdist_hash"] = expected
            report["wheel_sha256"] = hashlib.sha256(wheel.read_bytes()).hexdigest()
            # No editable install or source-path injection in this environment.
            envdir = work / "venv"
            run([sys.executable, "-m", "venv", str(envdir)], cwd=work)
            python = envdir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                 str(wheel), "mcp==2.3.0", "amplifier-core==2.0.2",
                 "pytest>=8", "pytest-asyncio>=0.23", "pytest-timeout>=2.2"], cwd=work,
                output=output / "install.log")
            tests = work / "tests"
            shutil.copytree(root / "tests", tests, ignore=shutil.ignore_patterns("__pycache__"))
            check = (
                "import sys,pathlib,json; import amplifier_module_tool_mcp.schema as m;"
                "assert 'amplifier_core' not in sys.modules;"
                "p=pathlib.Path(m.__file__).resolve();"
                "assert pathlib.Path(sys.prefix).resolve() in p.parents;"
                "assert p.with_name('_schema_worker.py').is_file();"
                "print(json.dumps({'schema':str(p),'python':sys.executable,'prefix':sys.prefix}))"
            )
            run([str(python), "-I", "-c", check], cwd=work, output=output / "installed-import.json")
            report["checks"]["installed_outside_source"] = True
            inventory(python, work, output / "candidate-environment.json")
            run([str(python), "-m", "pytest", "-q", "--import-mode=importlib", "--asyncio-mode=strict",
                 *["tests/" + name for name in TESTS],
                 "--junitxml=" + str(output / "portability.xml")],
                cwd=work, output=output / "portability.log")
            report["checks"]["finite_tests"] = require_test_results(output / "portability.xml")
            run([str(python), "-m", "tests.benchmark_validation", "--samples", str(args.samples),
                 "--label", "candidate-" + candidate],
                cwd=work, output=output / "candidate-benchmark.json")
            run([str(python), "-m", "pip", "install", "--force-reinstall", "--no-deps",
                 str(next(baseline_dist.glob("*.whl")))], cwd=work,
                output=output / "baseline-install.log")
            inventory(python, work, output / "baseline-environment.json")
            run([str(python), "-m", "tests.benchmark_validation", "--samples", str(args.samples),
                 "--label", "baseline-" + args.baseline],
                cwd=work, output=output / "baseline-benchmark.json")
            report["checks"]["paired_benchmark"] = "passed"
        report["cleanup"] = "owned temporary tree removed"
    except Exception as exc:
        report["failure"] = type(exc).__name__
        raise
    finally:
        if work is not None:
            report["temporary_root"] = str(work)
            report["temporary_root_absent"] = not work.exists()
            if not work.exists():
                report["cleanup"] = "owned temporary tree removed"
        report["source_unchanged"] = before == source_hash(root)
        (output / "qualification.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()