"""Stand-in executables for the hook tests, and a way to count what a hook starts.

Not a test module. The hooks that run on every prompt and every tool call are
Node scripts, so a shell function named ``docker`` cannot stand in for the real
one: it has to be a file the operating system can start. On Windows that means
an ``.exe``. Python's own installer bundle carries a small launcher made for
this: it starts Python on the zip archive appended to it.
"""

from __future__ import annotations

import ensurepip
import functools
import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

# The stand-ins need the standard library only. A virtual environment's python
# is itself a launcher on Windows, so the one behind it saves a process start.
_PYTHON: str = getattr(sys, "_base_executable", None) or sys.executable

# `docker ps` lists $J5_TEST_CONTAINERS. `docker exec` prints $J5_TEST_ANSWER
# when it is set, and otherwise runs the Python it is sent, on the host, against
# the engine in $J5_TEST_ENGINE. Every call is recorded in $J5_TEST_DOCKER_LOG.
# Only what a hook forwards with -e reaches a real container, so only that is
# recorded and passed on.
_DOCKER: str = '''
import json, os, subprocess, sys

args = sys.argv[1:]
forwarded = [args[i + 1] for i, arg in enumerate(args) if arg == "-e"]
sent = {name: os.environ[name] for name in forwarded if name in os.environ}
if os.environ.get("J5_TEST_DOCKER_LOG"):
    with open(os.environ["J5_TEST_DOCKER_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps({"command": args[0], "sent": sent}) + "\\n")
if args[0] == "ps":
    sys.stdout.buffer.write("".join(name + "\\n" for name in os.environ.get("J5_TEST_CONTAINERS", "johnny-five").split()).encode())
elif args[0] == "exec":
    script = sys.stdin.buffer.read()
    if "J5_TEST_ANSWER" in os.environ:
        sys.stdout.buffer.write(os.environ["J5_TEST_ANSWER"].encode("utf-8"))
    else:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NB_", "J5_SERVER"))}
        env.update(sent, PYTHONPATH=os.environ["J5_TEST_ENGINE"])
        sys.exit(subprocess.run([sys.executable, "-"], input=script, env=env).returncode)
else:
    sys.exit(1)
'''


@functools.cache
def _windows_launcher() -> bytes:
    wheel: Path = next((Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl"))
    with zipfile.ZipFile(wheel) as bundle:
        return bundle.read("pip/_vendor/distlib/t64.exe")


def install_command(folder: Path, name: str, source: str) -> Path:
    """Create an executable called ``name`` in ``folder`` that runs the Python in ``source``."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        script: Path = folder / name
        script.write_text(f"#!{_PYTHON}\n{source}", encoding="utf-8")
        script.chmod(0o755)
        return script
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("__main__.py", source)
    program: Path = folder / f"{name}.exe"
    program.write_bytes(_windows_launcher() + f'#!"{_PYTHON}"\n'.encode() + archive.getvalue())
    return program


def path_with_fake_docker(folder: Path) -> str:
    """A PATH on which ``docker`` is the stand-in, installed in ``folder``."""
    install_command(folder, "docker", _DOCKER)
    return str(folder) + os.pathsep + os.environ["PATH"]


def count_processes(command: list[str], **options: Any) -> tuple[int, subprocess.CompletedProcess[bytes]]:
    """Run ``command`` and count every process it starts, itself included. Windows only.

    A job object keeps the count: each process a member starts joins the job,
    however short its life and however deep in the tree.
    """
    import ctypes
    from ctypes import wintypes

    class Accounting(ctypes.Structure):
        _fields_ = [
            ("times", ctypes.c_int64 * 4),
            ("page_faults", wintypes.DWORD),
            ("total_processes", wintypes.DWORD),
            ("active_processes", wintypes.DWORD),
            ("terminated_processes", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [wintypes.HANDLE]

    create_suspended = 0x4
    payload: bytes = options.pop("input", b"")
    timeout: float = options.pop("timeout", 60)
    job = kernel32.CreateJobObjectW(None, None)
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=create_suspended, **options,
        )
        # Held until it is in the job, so nothing it starts can be missed.
        joined = kernel32.AssignProcessToJobObject(job, int(process._handle))
        error = ctypes.get_last_error()
        resume(int(process._handle))
        try:
            stdout, stderr = process.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        if not joined:
            raise ctypes.WinError(error)
        accounting = Accounting()
        basic_accounting_information = 1
        if not kernel32.QueryInformationJobObject(
            job, basic_accounting_information, ctypes.byref(accounting), ctypes.sizeof(accounting), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return accounting.total_processes, subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        kernel32.CloseHandle(job)
