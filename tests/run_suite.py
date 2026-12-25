"""Run the test suite from anywhere, and end with one line that says what ran.

    python tests/run_suite.py             the whole suite, split over several processes
    python tests/run_suite.py <args>      one plain pytest run with these arguments

Any Python 3.12 or newer can start it. It looks for the interpreter that has the
dev dependencies itself, because the one on PATH often cannot see them: an
independent reviewer runs in a sandbox, under an account that cannot read
packages installed in the user's profile, and without a network. A virtual
environment in the main checkout is readable from there and from every git
worktree, so the author and the reviewer run the same tests with the same
packages (issue #72).

The last line starts with ``Suite:``. Exit code 0 means every test ran and none
failed, 1 means some failed, 2 means the suite did not run or did not finish.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT: Path = Path(__file__).resolve().parents[1]
DEV_IMPORTS: str = "import pytest, pytest_asyncio, httpx"
FETCH_ENCODING: str = "import tiktoken; tiktoken.get_encoding('cl100k_base')"
OUTCOMES: tuple[str, ...] = ("passed", "failed", "skipped", "error", "xfailed", "xpassed")
SHARE_ENV: str = "J5_SUITE_SHARE"
RESULT_ENV: str = "J5_SUITE_RESULT"
PROCESSES_ENV: str = "J5_SUITE_PROCESSES"


# --- Inside each pytest process: this file is also the plugin that takes one share ---

_share: dict[str, Any] = {}


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    index, count = (int(part) for part in os.environ[SHARE_ENV].split("/"))
    mine: list[Any] = items[index::count]
    chosen: set[int] = {id(item) for item in mine}
    config.hook.pytest_deselected(items=[item for item in items if id(item) not in chosen])
    whole_suite: str = "\n".join(item.nodeid for item in items)
    _share["unfinished"] = [item.nodeid for item in mine]
    _share["suite"] = hashlib.sha256(whole_suite.encode("utf-8")).hexdigest()
    items[:] = mine


def pytest_runtest_logfinish(nodeid: str) -> None:
    """Called once a test's setup, body and teardown are all over."""
    _share["unfinished"].remove(nodeid)


def pytest_terminal_summary(terminalreporter: Any) -> None:
    stats: dict[str, list[Any]] = terminalreporter.stats
    _share["outcomes"] = {name: [report.nodeid for report in stats.get(name, [])] for name in OUTCOMES}
    _share["reasons"] = {
        report.nodeid: str(report.longrepr[2]).removeprefix("Skipped: ")
        for report in stats.get("skipped", [])
        if isinstance(report.longrepr, tuple)
    }
    Path(os.environ[RESULT_ENV]).write_text(json.dumps(_share), encoding="utf-8")


# --- The runner ---


def git(root: Path, *args: str) -> str:
    """What git answers in ``root``, or an empty string when it cannot."""
    try:
        answer = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL
        )
    except OSError:
        return ""
    return answer.stdout.strip() if answer.returncode == 0 else ""


def venv_python(checkout: Path) -> Path:
    return checkout / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def candidates(root: Path) -> list[Path]:
    """Interpreters to try, in order: this checkout's, the main checkout's, the one running this."""
    checkouts: list[Path] = [root]
    common: str = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and Path(common).parent != root:
        checkouts.append(Path(common).parent)
    return [*(venv_python(checkout) for checkout in checkouts), Path(sys.executable)]


def find_python(root: Path) -> tuple[Path | None, list[str]]:
    """The first interpreter that has the dev dependencies, and why the ones before it do not serve."""
    tried: list[str] = []
    for python in candidates(root):
        try:
            probe = subprocess.run(
                [str(python), "-c", DEV_IMPORTS], capture_output=True, text=True, stdin=subprocess.DEVNULL
            )
        except OSError as error:
            tried.append(f"{python}: {error.strerror or error}")
            continue
        if probe.returncode == 0:
            return python, tried
        tried.append(f"{python}: {(probe.stderr.strip().splitlines() or ['no reason given'])[-1]}")
    return None, tried


def process_count() -> int:
    """A quarter of the cores, at most 3.

    More is hardly faster and less reliable. The hook tests start many shells and
    some have a 10 second limit. On a 32-core Windows machine one of them took 3
    seconds with 3 processes and 12 to 16 with 8, for a suite of 79 and about 70.
    """
    return int(os.environ.get(PROCESSES_ENV) or min(3, max(1, (os.cpu_count() or 1) // 4)))


def remove_tree(folder: Path) -> None:
    def make_writable(function: Any, path: str, _error: BaseException) -> None:
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            function(path)
        except OSError:
            pass

    shutil.rmtree(folder, onexc=make_writable)
    if folder.exists():
        print(f"Note: {folder} could not be removed completely.")


def run_shares(command: list[str], root: Path, env: dict[str, str], scratch: Path, count: int) -> tuple[int, str]:
    """Run every share at once and add them up. Returns the exit code and the closing line's text."""
    running: list[subprocess.Popen[bytes]] = []
    for index in range(count):
        with (scratch / f"{index}.log").open("wb") as log:
            running.append(
                subprocess.Popen(
                    [*command, "-q", "--tb=short", "-p", "tests.run_suite", f"--basetemp={scratch / str(index)}"],
                    cwd=root,
                    env={**env, SHARE_ENV: f"{index}/{count}", RESULT_ENV: str(scratch / f"{index}.json")},
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            )
    codes: list[int] = [process.wait() for process in running]

    outcomes: dict[str, set[str]] = {name: set() for name in OUTCOMES}
    reasons: dict[str, str] = {}
    suites: set[str] = set()
    unfinished: list[str] = []
    problems: list[str] = []
    for index, code in enumerate(codes):
        result_file: Path = scratch / f"{index}.json"
        # 5 is pytest's "no tests ran": a share of a very small suite can be empty.
        finished: bool = code in (0, 1, 5) and result_file.exists()
        if code not in (0, 5) or not finished:
            print((scratch / f"{index}.log").read_text(encoding="utf-8", errors="replace"))
        if not finished:
            problems.append(f"process {index + 1} of {count} stopped early (pytest exit code {code})")
            continue
        share: dict[str, Any] = json.loads(result_file.read_text(encoding="utf-8"))
        suites.add(share["suite"])
        unfinished += share["unfinished"]
        reasons.update(share["reasons"])
        for name in OUTCOMES:
            outcomes[name].update(share["outcomes"][name])
    # Each process collects the suite for itself and takes every nth test. Had they
    # seen different lists, some tests could have run twice and others not at all.
    if len(suites) > 1:
        problems.append("the processes did not collect the same tests")
    # A test can end the run early and still have pytest exit with 0.
    if unfinished:
        problems.append(f"{len(unfinished)} tests did not finish")
    if not problems and not any(outcomes.values()):
        problems.append("no tests were found")

    for title, names in (("Failed", outcomes["failed"] | outcomes["error"]), ("Skipped", outcomes["skipped"])):
        if names:
            print(f"{title}:")
            for name in sorted(names):
                print(f"  {name}" + (f": {reasons[name]}" if name in reasons else ""))
    if problems:
        return 2, f"NOT COMPLETE: {'; '.join(problems)}"
    counts: str = ", ".join(
        f"{len(outcomes[name])} {name}" for name in OUTCOMES if outcomes[name] or name in ("passed", "failed", "skipped")
    )
    return (1 if outcomes["failed"] or outcomes["error"] else 0), counts


def main(args: list[str]) -> int:
    python, tried = find_python(ROOT)
    if python is None:
        print("No interpreter here has the dev dependencies. Tried:")
        for line in tried:
            print(f"  {line}")
        print('Create one in the main checkout: python -m venv .venv, then install ".[dev]" with its pip.')
        print("Suite: NOT RUN: no Python with the dev dependencies")
        return 2
    print(f"Python: {python}", flush=True)

    env: dict[str, str] = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    environment: Path = python.parents[1]
    if environment.name == ".venv" and "TIKTOKEN_CACHE_DIR" not in env:
        # tiktoken downloads its encoding on first use and keeps it in the temp
        # folder, which a sandbox replaces. Kept beside the packages instead, one
        # run with a network is enough for every later run without one. Fetched
        # here, once: on Windows two processes that both save it would collide.
        cache: Path = environment / "tiktoken-cache"
        env["TIKTOKEN_CACHE_DIR"] = str(cache)
        if not cache.is_dir() and subprocess.run([str(python), "-c", FETCH_ENCODING], env=env, capture_output=True).returncode:
            print(f"Note: tiktoken's encoding is not in {cache} and could not be downloaded,")
            print("      so the token budget tests fail here. One run of this script with a network fixes that.", flush=True)

    # Not tempfile.mkdtemp: on Windows that folder is locked to the account that
    # made it, and a sandbox account's leftovers could then never be deleted.
    scratch: Path = Path(tempfile.gettempdir()) / f"j5-suite-{os.getpid()}-{time.time_ns()}"
    scratch.mkdir()
    command: list[str] = [str(python), "-m", "pytest", "-p", "no:cacheprovider"]
    started: float = time.monotonic()
    try:
        if args:
            return subprocess.run([*command, f"--basetemp={scratch / 'one'}", *args], cwd=ROOT, env=env).returncode
        count: int = process_count()
        code, text = run_shares(command, ROOT, env, scratch, count)
    finally:
        remove_tree(scratch)
    commit: str = git(ROOT, "rev-parse", "--short", "HEAD") or "unknown"
    if git(ROOT, "status", "--porcelain"):
        commit += " with uncommitted changes"
    print(f"Suite: {text} (commit {commit}, {count} processes, {time.monotonic() - started:.0f} s)")
    return code


if __name__ == "__main__":
    # A failure's log can hold characters the console's encoding does not have.
    sys.stdout.reconfigure(errors="replace")
    sys.exit(main(sys.argv[1:]))
