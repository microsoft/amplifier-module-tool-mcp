"""Test-harness containment, not product execution policy.

Windows: a named Job Object is joined by a tiny launcher BEFORE the test command
starts. The parent owns the only persistent handle and kills the job on timeout
or completion; querying zero active processes verifies tree teardown.
POSIX: commands get their own session/process group, killed on teardown.
"""
import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid


class WindowsJob:
    def __init__(self, name=None):
        from ctypes import wintypes as w
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, w.LPCWSTR], w.HANDLE),
            "OpenJobObjectW": ([w.DWORD, w.BOOL, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD], w.BOOL),
            "QueryInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p], w.BOOL),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "GetCurrentProcess": ([], w.HANDLE),
            "CloseHandle": ([w.HANDLE], w.BOOL),
        }
        for fn, (args, result) in signatures.items():
            getattr(self.api, fn).argtypes = args
            getattr(self.api, fn).restype = result
        self.name = name or "Local\\mcp-portability-" + uuid.uuid4().hex
        self.handle = (self.api.OpenJobObjectW(0x1F003F, False, name) if name else
                       self.api.CreateJobObjectW(None, self.name))
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if name:
            return
        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", w.DWORD), ("min_working", ctypes.c_size_t),
                        ("max_working", ctypes.c_size_t), ("active_limit", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", ctypes.c_ulonglong * 6),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())

    def join_current(self):
        if not self.api.AssignProcessToJobObject(self.handle, self.api.GetCurrentProcess()):
            raise ctypes.WinError(ctypes.get_last_error())

    def terminate_and_verify(self):
        from ctypes import wintypes as w
        class Accounting(ctypes.Structure):
            _fields_ = [("times", ctypes.c_longlong * 4), ("faults", w.DWORD),
                        ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD)]
        if not self.api.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = Accounting()
            if not self.api.QueryInformationJobObject(self.handle, 1, ctypes.byref(result), ctypes.sizeof(result), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if result.active == 0:
                return {"kind": "windows_job", "active_processes": 0, "name": self.name}
            time.sleep(.02)
        raise RuntimeError("Owned Windows job still has active processes")

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


def execute(command, *, cwd, env, timeout):
    job = WindowsJob() if os.name == "nt" else None
    child = ([sys.executable, "-I", "-S", str(Path(__file__).resolve()), job.name, *command]
             if job else command)
    process = None
    cleanup = {}
    expired = None
    try:
        process = subprocess.Popen(child, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=not bool(job))
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            expired = exc
        finally:
            if job:
                # Covers timeout before the launcher joined the job. It cannot
                # spawn the test command until after successful job assignment.
                if process.poll() is None:
                    process.kill()
                cleanup = job.terminate_and_verify()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                    cleanup = {"kind": "posix_process_group", "termination": "SIGKILL sent"}
                except ProcessLookupError:
                    cleanup = {"kind": "posix_process_group", "termination": "already absent"}
            stdout, stderr = process.communicate(timeout=5)
            cleanup["launcher_reaped"] = process.returncode is not None
        if expired:
            expired.output, expired.stderr = stdout, stderr
            expired.cleanup = cleanup
            raise expired
        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        result.cleanup = cleanup
        return result
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()
        if job:
            job.close()


if __name__ == "__main__":
    job = WindowsJob(sys.argv[1])
    try:
        job.join_current()
    finally:
        # The parent retains the lifetime handle; target gets no job handles.
        job.close()
    raise SystemExit(subprocess.call(sys.argv[2:]))