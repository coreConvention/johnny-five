"""The suite runner must never let "the tests did not run" read like "the tests passed"."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import run_suite

RUNNER: Path = Path(run_suite.__file__)


def make_project(root: Path, **test_files: str) -> Path:
    """A small project with its own copy of the runner and these test modules."""
    tests: Path = root / "tests"
    tests.mkdir(parents=True)
    (tests / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy(RUNNER, tests / "run_suite.py")
    for name, body in test_files.items():
        (tests / f"{name}.py").write_text(body, encoding="utf-8")
    return root


def run(root: Path, *args: str, processes: int = 3) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(root / "tests" / "run_suite.py"), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "J5_SUITE_PROCESSES": str(processes)},
        timeout=90,
    )


def last_line(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout.strip().splitlines()[-1]


def test_counts_every_test_once_and_names_failures_and_skips(tmp_path: Path) -> None:
    root: Path = make_project(
        tmp_path / "p",
        test_a="import pytest\n@pytest.mark.parametrize('n', range(7))\ndef test_n(n): pass\n",
        test_b=(
            "import pytest\n"
            "def test_bad(): assert 1 == 2\n"
            "@pytest.mark.skip(reason='needs a fax machine')\ndef test_fax(): pass\n"
        ),
        test_c="import pytest\npytest.skip('not on this planet', allow_module_level=True)\n",
    )

    result = run(root)

    assert result.returncode == 1, result.stdout + result.stderr
    assert last_line(result).startswith("Suite: 7 passed, 1 failed, 2 skipped (")
    assert "tests/test_b.py::test_bad" in result.stdout
    assert "assert 1 == 2" in result.stdout
    assert "tests/test_b.py::test_fax: needs a fax machine" in result.stdout
    assert "tests/test_c.py: not on this planet" in result.stdout


def test_all_passing_exits_zero(tmp_path: Path) -> None:
    root: Path = make_project(tmp_path / "p", test_a="def test_one(): pass\ndef test_two(): pass\n")

    result = run(root)

    assert result.returncode == 0, result.stdout + result.stderr
    assert last_line(result).startswith("Suite: 2 passed, 0 failed, 0 skipped (")


def test_a_process_that_dies_quietly_is_not_a_pass(tmp_path: Path) -> None:
    root: Path = make_project(
        tmp_path / "p",
        test_a="import os\ndef test_one(): pass\ndef test_two(): os._exit(0)\ndef test_three(): pass\n",
    )

    result = run(root)

    assert result.returncode == 2
    assert last_line(result).startswith("Suite: NOT COMPLETE")


def test_a_run_ended_early_with_exit_code_zero_is_not_a_pass(tmp_path: Path) -> None:
    root: Path = make_project(
        tmp_path / "p",
        test_a=(
            "import pytest\n"
            "@pytest.mark.parametrize('n', range(24))\n"
            "def test_n(n):\n"
            "    if n in (12, 13, 14): pytest.exit('enough', returncode=0)\n"
            "    assert n < 15\n"
        ),
    )

    result = run(root)

    assert result.returncode == 2, result.stdout + result.stderr
    assert last_line(result).startswith("Suite: NOT COMPLETE: 12 tests did not finish")


def test_a_run_ended_in_a_teardown_is_not_a_pass(tmp_path: Path) -> None:
    root: Path = make_project(
        tmp_path / "p",
        test_a=(
            "import pytest\n"
            "@pytest.fixture\n"
            "def interrupted():\n"
            "    yield\n"
            "    pytest.exit('enough', returncode=0)\n"
            "def test_one(interrupted): pass\n"
        ),
    )

    result = run(root)

    assert result.returncode == 2, result.stdout + result.stderr
    assert last_line(result).startswith("Suite: NOT COMPLETE: 1 tests did not finish")


def test_a_temp_folder_that_cannot_be_removed_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with monkeypatch.context() as patched:
        patched.setattr(shutil, "rmtree", lambda folder, **_: None)
        run_suite.remove_tree(tmp_path)

    assert str(tmp_path) in capsys.readouterr().out


def test_an_empty_suite_is_not_a_pass(tmp_path: Path) -> None:
    result = run(make_project(tmp_path / "p", test_a="X = 1\n"))

    assert result.returncode == 2
    assert last_line(result).startswith("Suite: NOT COMPLETE: no tests were found")


def test_a_failure_the_console_cannot_print_is_still_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root: Path = make_project(tmp_path / "p", test_a="def test_bad(): assert 'a' == '\u00e9'\n")
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")

    result = run(root)

    assert result.returncode == 1, result.stdout + result.stderr
    assert last_line(result).startswith("Suite: 0 passed, 1 failed, 0 skipped (")


def test_a_module_that_cannot_be_imported_is_not_a_pass(tmp_path: Path) -> None:
    root: Path = make_project(
        tmp_path / "p", test_a="def test_one(): pass\n", test_b="import no_such_module_here\n"
    )

    result = run(root)

    assert result.returncode == 2
    assert last_line(result).startswith("Suite: NOT COMPLETE")
    assert "no_such_module_here" in result.stdout


def test_processes_that_collect_different_tests_are_not_a_pass(tmp_path: Path) -> None:
    root: Path = make_project(
        tmp_path / "p",
        test_a="import os, pytest\n@pytest.mark.parametrize('n', [os.getpid()])\ndef test_n(n): pass\n",
    )

    result = run(root)

    assert result.returncode == 2
    assert last_line(result).startswith("Suite: NOT COMPLETE")


def test_arguments_make_it_one_plain_pytest_run(tmp_path: Path) -> None:
    root: Path = make_project(
        tmp_path / "p", test_a="def test_one(): pass\n", test_b="def test_bad(): assert False\n"
    )

    result = run(root, "tests/test_a.py")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_nothing_is_left_in_the_checkout_or_the_temp_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root: Path = make_project(
        tmp_path / "p",
        test_a=(
            "import os, stat\n"
            "def test_one(tmp_path):\n"
            "    kept = tmp_path / 'read-only'\n"
            "    kept.write_text('x')\n"
            "    os.chmod(kept, stat.S_IREAD)\n"
        ),
    )
    before: set[Path] = set(root.rglob("*"))
    temp: Path = tmp_path / "temp"
    temp.mkdir()
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(temp))

    result = run(root)

    assert result.returncode == 0, result.stdout + result.stderr
    assert set(root.rglob("*")) == before
    assert list(temp.iterdir()) == []


def test_the_main_checkouts_environment_is_found_from_a_worktree(tmp_path: Path) -> None:
    main: Path = tmp_path / "main"
    tree: Path = tmp_path / "tree"
    main.mkdir()
    git: list[str] = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"], ["worktree", "add", "-q", str(tree)]):
        subprocess.run([*git, *args], cwd=main, check=True, capture_output=True, timeout=30)

    places: list[Path] = run_suite.candidates(tree)

    assert [os.path.normcase(p) for p in places] == [
        os.path.normcase(run_suite.venv_python(tree)),
        os.path.normcase(run_suite.venv_python(main)),
        os.path.normcase(sys.executable),
    ]


def test_an_interpreter_without_the_dev_dependencies_is_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing: Path = tmp_path / "no-python-here"
    monkeypatch.setattr(run_suite, "candidates", lambda root: [missing, Path(sys.executable)])

    python, tried = run_suite.find_python(tmp_path)

    assert python == Path(sys.executable)
    assert len(tried) == 1 and str(missing) in tried[0]


def test_no_usable_interpreter_says_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_suite, "DEV_IMPORTS", "import no_such_module_here")

    assert run_suite.main([]) == 2

    out: str = capsys.readouterr().out
    assert "no_such_module_here" in out
    assert out.strip().splitlines()[-1].startswith("Suite: NOT RUN")
