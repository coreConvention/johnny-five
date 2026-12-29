"""Tests for deploy_hooks.py: what it says about installed hooks, and what it changes (issue #67).

Every test works on a small repository of its own, with a few versions of each
hook, and on a home folder of its own. Nothing here reads or writes the real
profiles.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path("setup") / "scripts" / "deploy_hooks.py"
PROFILES = ("claude", "codex")
LIBRARY = ("lib/j5-server-tool.py", "lib/j5-runtime.js", "lib/j5-runtime.sh")
HOOKS = (
    "tool-failure-tracker.js",
    "memory-discipline-track.js",
    "memory-discipline-enforce.js",
    "memory-context-inject.sh",
    "user-prompt-correction.sh",
    "session-start-recall.sh",
    "precompact-enforce.sh",
)
FILES = (*LIBRARY, "memory-context-inject.js", "user-prompt-correction.js", *HOOKS)

# How often each file changes in the test repository. The others have one version.
VERSIONS = {"session-start-recall.sh": 3, "tool-failure-tracker.js": 2, "lib/j5-runtime.sh": 2}


def content(name: str, version: int | None = None) -> bytes:
    """The committed bytes of ``name``: its current version unless another is asked for."""
    return f"{name}\nversion {version or VERSIONS.get(name, 1)}\nend\n".encode()


def git_env(home: Path) -> dict[str, str]:
    """An environment whose home folder is ``home``, and whose git reads no configuration of the user."""
    config = home / "test.gitconfig"
    config.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    kept = {name: value for name, value in os.environ.items() if name not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    return {**kept, "HOME": str(home), "USERPROFILE": str(home), "GIT_CONFIG_GLOBAL": str(config)}


def git(repo: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True, encoding="utf-8")


def write(folder: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)


def commit(repo: Path, message: str, files: dict[str, bytes], env: dict[str, str]) -> None:
    write(repo, files)
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "-qm", message, env=env)


@pytest.fixture(scope="module")
def shared_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A clone on ``main`` whose hooks have the history in VERSIONS. Read-only: use ``repo`` to change one."""
    base = tmp_path_factory.mktemp("deploy")
    env = git_env(base)
    origin = base / "origin"
    origin.mkdir()
    git(origin, "init", "-q", env=env)
    # As on a Windows machine without this repository's .gitattributes, so that a
    # copy of the working files would not have the committed bytes.
    git(origin, "config", "core.autocrlf", "true", env=env)
    write(origin, {".gitattributes": b".githooks/* text eol=lf\n"})
    for source in (SCRIPT, Path(".githooks") / "post-merge"):
        (origin / source).parent.mkdir(parents=True, exist_ok=True)
        if (ROOT / source).exists():
            shutil.copy2(ROOT / source, origin / source)
    commit(origin, "one", {f"setup/hooks/{name}": content(name, 1) for name in FILES}, env)
    commit(origin, "two", {f"setup/hooks/{name}": content(name, 2) for name in VERSIONS}, env)
    # The third version arrives the way a pull request does.
    git(origin, "switch", "-qc", "topic", env=env)
    commit(origin, "three", {"setup/hooks/session-start-recall.sh": content("session-start-recall.sh", 3)}, env)
    git(origin, "switch", "-q", "main", env=env)
    git(origin, "merge", "-q", "--no-ff", "-m", "merge", "topic", env=env)
    clone = base / "clone"
    git(base, "clone", "-q", "-c", "core.autocrlf=true", str(origin), str(clone), env=env)
    return clone


@pytest.fixture
def repo(shared_repo: Path, tmp_path: Path) -> Path:
    """This test's own copy of the clone and of its origin."""
    for name in ("origin", "clone"):
        shutil.copytree(shared_repo.parent / name, tmp_path / name)
    clone = tmp_path / "clone"
    git(clone, "remote", "set-url", "origin", str(tmp_path / "origin"), env=git_env(tmp_path))
    return clone


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "home"
    for profile in PROFILES:
        (folder / f".{profile}").mkdir(parents=True)
    return folder


def hooks_dir(home: Path, profile: str = "claude") -> Path:
    return home / f".{profile}" / "hooks"


def install(home: Path, files: dict[str, bytes] | None = None, profiles: tuple[str, ...] = PROFILES) -> None:
    """Put every hook in the profiles, current except for ``files``."""
    for profile in profiles:
        write(hooks_dir(home, profile), {name: content(name) for name in FILES} | (files or {}))


def run(repo: Path, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(repo / SCRIPT), *args],
        cwd=home, env=git_env(home), capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


def said(output: str) -> dict[str, dict[str, str]]:
    """What a report says, by profile and file."""
    result: dict[str, dict[str, str]] = {}
    for line in output.splitlines():
        if heading := re.match(r"(claude|codex): ", line):
            result[heading[1]] = {}
        elif entry := re.match(r"  (\S+) +(\S.*)", line):
            result[list(result)[-1]][entry[1]] = entry[2]
    return result


def tree(folder: Path) -> dict[str, bytes]:
    """Every file below ``folder``, without the configuration git_env writes."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*") if path.is_file() and path.name != "test.gitconfig"
    }


def installed(home: Path, profile: str = "claude") -> dict[str, bytes]:
    """The files in a profile's hooks folder, without the backups."""
    return {name: data for name, data in tree(hooks_dir(home, profile)).items() if not name.startswith("backup-")}


def backups(home: Path, profile: str = "claude") -> list[dict[str, bytes]]:
    return [tree(folder) for folder in sorted(hooks_dir(home, profile).glob("backup-*"))]


def load(path: Path = ROOT / SCRIPT) -> ModuleType:
    spec = importlib.util.spec_from_file_location("deploy_hooks_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --- The report ---


def test_report_names_the_state_of_every_file_in_both_profiles(shared_repo: Path, home: Path) -> None:
    install(home, {
        "session-start-recall.sh": content("session-start-recall.sh", 1),
        "tool-failure-tracker.js": content("tool-failure-tracker.js", 1),
        "precompact-enforce.sh": b"precompact-enforce.sh\nmine\nend\n",
    })
    (hooks_dir(home) / "user-prompt-correction.sh").unlink()
    (hooks_dir(home) / "user-prompt-correction.js").unlink()
    (hooks_dir(home, "codex") / "memory-context-inject.js").unlink()
    before = tree(home)

    result = run(shared_repo, home)

    report = said(result.stdout)
    assert list(report) == ["claude", "codex"]
    for profile in PROFILES:
        assert set(report[profile]) == set(FILES)
        assert report[profile]["session-start-recall.sh"] == "2 versions behind"
        assert report[profile]["tool-failure-tracker.js"] == "1 version behind"
        assert report[profile]["precompact-enforce.sh"] == "locally modified, 1 line differs"
        assert report[profile]["memory-discipline-track.js"] == "current"
    assert report["claude"]["user-prompt-correction.sh"].startswith("not installed")
    # A file that an installed hook cannot run without is not a matter of taste.
    assert report["codex"]["memory-context-inject.js"] == "missing, and memory-context-inject.sh needs it"
    assert result.returncode == 1
    assert tree(home) == before


def test_a_version_made_by_solving_a_conflict_is_known(repo: Path, home: Path) -> None:
    env = git_env(home)
    name = "precompact-enforce.sh"
    git(repo, "switch", "-qc", "side", env=env)
    commit(repo, "side", {f"setup/hooks/{name}": b"side\n"}, env)
    git(repo, "switch", "-q", "main", env=env)
    commit(repo, "main", {f"setup/hooks/{name}": b"main\n"}, env)
    git(repo, "merge", "-q", "--no-commit", "-s", "ours", "side", env=env)
    commit(repo, "both", {f"setup/hooks/{name}": b"both\n"}, env)
    commit(repo, "after", {f"setup/hooks/{name}": b"after\n"}, env)
    install(home, {name: b"both\n"})

    assert said(run(repo, home).stdout)["claude"][name] == "1 version behind"


@pytest.mark.parametrize("made_by", ["a commit", "a merge"])
def test_a_version_from_another_branch_is_named_and_left_alone(made_by: str, repo: Path, home: Path) -> None:
    """Nobody edited it, but this history does not say whether it is older."""
    env = git_env(home)
    name = "precompact-enforce.sh"
    git(repo, "switch", "-qc", "side", env=env)
    if made_by == "a merge":
        git(repo, "switch", "-qc", "other", env=env)
        commit(repo, "other", {"other.txt": b"other\n"}, env)
        git(repo, "switch", "-q", "side", env=env)
        git(repo, "merge", "-q", "--no-commit", "--no-ff", "other", env=env)
    commit(repo, "side", {f"setup/hooks/{name}": b"side\n"}, env)
    side = git(repo, "rev-parse", "--short", "HEAD", env=env).stdout.strip()
    git(repo, "switch", "-q", "main", env=env)
    install(home, {name: b"side\n"})

    result = run(repo, home, "--deploy")

    assert said(result.stdout)["claude"][name] == (
        f"locally modified, 3 lines differ, as in commit {side}, which this branch does not have"
    )
    assert installed(home)[name] == b"side\n"


def test_nothing_behind_exits_with_zero(shared_repo: Path, home: Path) -> None:
    install(home, {"precompact-enforce.sh": b"mine\n"})
    (hooks_dir(home) / "tool-failure-tracker.js").unlink()

    result = run(shared_repo, home)

    assert result.returncode == 0, result.stdout + result.stderr
    assert said(result.stdout)["claude"]["tool-failure-tracker.js"].startswith("not installed")


def test_a_copy_that_differs_only_in_line_endings_says_so(shared_repo: Path, home: Path) -> None:
    install(home, {"precompact-enforce.sh": content("precompact-enforce.sh").replace(b"\n", b"\r\n")})

    text = said(run(shared_repo, home).stdout)["claude"]["precompact-enforce.sh"]

    assert text == "locally modified, only the line endings differ"


def test_a_profile_that_does_not_exist_is_skipped(shared_repo: Path, home: Path) -> None:
    (home / ".codex").rmdir()
    install(home, profiles=("claude",))

    result = run(shared_repo, home, "--deploy")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "codex: skipped" in result.stdout
    assert not (home / ".codex").exists()


def test_an_older_checkout_says_that_newer_hooks_exist(repo: Path, home: Path) -> None:
    env = git_env(home)
    install(home)
    assert "newer" not in run(repo, home).stdout
    commit(repo.parent / "origin", "four", {"setup/hooks/precompact-enforce.sh": b"four\n"}, env)
    git(repo, "fetch", "-q", env=env)

    assert "origin/main has newer hooks" in run(repo, home).stdout


def test_a_shallow_clone_says_that_it_cannot_tell(shared_repo: Path, home: Path, tmp_path: Path) -> None:
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", (shared_repo.parent / "origin").as_uri(), str(shallow), env=git_env(home))
    install(home, {"session-start-recall.sh": content("session-start-recall.sh", 1)})

    result = run(shallow, home, "--deploy")

    assert "git fetch --unshallow" in result.stdout
    assert installed(home)["session-start-recall.sh"] == content("session-start-recall.sh", 1)


# --- Deploying ---


def test_deploy_brings_both_profiles_up_to_date(shared_repo: Path, home: Path) -> None:
    install(home, {name: content(name, 1) for name in VERSIONS})
    for profile in PROFILES:
        (hooks_dir(home, profile) / "memory-context-inject.js").unlink()

    result = run(shared_repo, home, "--deploy")

    assert result.returncode == 0, result.stdout + result.stderr
    for profile in PROFILES:
        assert installed(home, profile) == {name: content(name) for name in FILES}
        assert said(result.stdout)[profile]["session-start-recall.sh"] == "updated, was 2 versions behind"
        assert said(result.stdout)[profile]["memory-context-inject.js"] == "installed"
    assert run(shared_repo, home).returncode == 0


def test_deployed_bytes_are_the_committed_ones_whatever_the_working_files_hold(shared_repo: Path, home: Path) -> None:
    name = "session-start-recall.sh"
    assert b"\r\n" in (shared_repo / "setup" / "hooks" / name).read_bytes(), "the checkout converts line endings"
    install(home, {name: content(name, 2)})

    run(shared_repo, home, "--deploy")

    assert installed(home)[name] == content(name)


def test_an_uncommitted_edit_is_not_deployed(repo: Path, home: Path) -> None:
    write(repo, {"setup/hooks/tool-failure-tracker.js": b"not finished\n"})
    install(home, {"tool-failure-tracker.js": content("tool-failure-tracker.js", 1)})

    result = run(repo, home, "--deploy")

    assert "uncommitted changes" in result.stdout
    assert installed(home)["tool-failure-tracker.js"] == content("tool-failure-tracker.js")


def test_what_is_replaced_is_kept_in_a_dated_folder(shared_repo: Path, home: Path) -> None:
    old = {name: content(name, 1) for name in VERSIONS}
    install(home, old)

    run(shared_repo, home, "--deploy")
    run(shared_repo, home, "--deploy")

    for profile in PROFILES:
        assert backups(home, profile) == [old]
        assert re.fullmatch(r"backup-\d{4}-\d\d-\d\dT\d{6}Z", next(hooks_dir(home, profile).glob("backup-*")).name)


def test_a_locally_modified_file_is_left_alone_and_the_rest_is_updated(shared_repo: Path, home: Path) -> None:
    mine = b"session-start-recall.sh\nmine\nmine too\nend\n"
    install(home, {"session-start-recall.sh": mine, "tool-failure-tracker.js": content("tool-failure-tracker.js", 1)})

    result = run(shared_repo, home, "--deploy")

    assert installed(home)["session-start-recall.sh"] == mine
    assert installed(home)["tool-failure-tracker.js"] == content("tool-failure-tracker.js")
    assert said(result.stdout)["claude"]["session-start-recall.sh"] == "locally modified, 2 lines differ"
    assert backups(home) == [{"tool-failure-tracker.js": content("tool-failure-tracker.js", 1)}]


def test_a_hook_waits_when_a_file_it_loads_is_locally_modified(shared_repo: Path, home: Path) -> None:
    """The new hook may need something the modified library does not have. The old one works today."""
    install(home, {
        "lib/j5-runtime.sh": b"mine\n",
        "session-start-recall.sh": content("session-start-recall.sh", 1),
        "tool-failure-tracker.js": content("tool-failure-tracker.js", 1),
    })

    result = run(shared_repo, home, "--deploy")

    assert installed(home)["session-start-recall.sh"] == content("session-start-recall.sh", 1)
    assert said(result.stdout)["claude"]["session-start-recall.sh"] == "2 versions behind, waits for lib/j5-runtime.sh"
    assert installed(home)["tool-failure-tracker.js"] == content("tool-failure-tracker.js")
    assert result.returncode == 1


def test_a_locally_modified_file_is_replaced_when_it_is_named(shared_repo: Path, home: Path) -> None:
    mine = {"precompact-enforce.sh": b"mine\n", "tool-failure-tracker.js": b"mine too\n"}
    install(home, mine)

    result = run(shared_repo, home, "--deploy", "--profile", "claude", "--overwrite", "precompact-enforce.sh")

    assert result.returncode == 0, result.stdout + result.stderr
    assert installed(home)["precompact-enforce.sh"] == content("precompact-enforce.sh")
    assert installed(home)["tool-failure-tracker.js"] == mine["tool-failure-tracker.js"]
    assert backups(home) == [{"precompact-enforce.sh": mine["precompact-enforce.sh"]}]
    assert installed(home, "codex")["precompact-enforce.sh"] == mine["precompact-enforce.sh"]


def make_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("this account may not create links")


THROUGH_A_LINK = "locally modified, 1 line differs, reached through a link"
LINK_TO_NOTHING = "locally modified, a link to a file that is not there"


def test_a_link_is_left_alone_and_so_is_what_it_points_to(shared_repo: Path, home: Path) -> None:
    name = "tool-failure-tracker.js"
    old = content(name, 1)
    install(home, profiles=("claude",))
    write(home, {"dotfiles/tracker.js": old})
    link = hooks_dir(home) / name
    link.unlink()
    make_link(link, home / "dotfiles" / "tracker.js")

    result = run(shared_repo, home, "--deploy")

    assert said(result.stdout)["claude"][name] == THROUGH_A_LINK
    assert link.is_symlink()

    run(shared_repo, home, "--deploy", "--profile", "claude", "--overwrite", name)

    assert not link.is_symlink()
    assert link.read_bytes() == content(name)
    assert (home / "dotfiles" / "tracker.js").read_bytes() == old


def test_a_link_to_a_file_that_is_not_there_does_not_create_it(shared_repo: Path, home: Path) -> None:
    hooks_dir(home).mkdir()
    link = hooks_dir(home) / "precompact-enforce.sh"
    make_link(link, hooks_dir(home) / "memory-context-triggers.local.json")

    result = run(shared_repo, home, "--deploy", "--profile", "claude", "--add", "all")

    assert said(result.stdout)["claude"][link.name] == LINK_TO_NOTHING
    assert link.is_symlink()
    assert not (hooks_dir(home) / "memory-context-triggers.local.json").exists()


@pytest.mark.parametrize("args", [(), ("--deploy",)], ids=["report", "deploy"])
def test_a_link_to_a_file_that_is_not_there_counts_as_missing(args: tuple[str, ...], shared_repo: Path, home: Path) -> None:
    """The hook that loads it cannot run, so this is not a matter of taste either."""
    install(home, profiles=("claude",))
    link = hooks_dir(home) / "lib" / "j5-runtime.sh"
    link.unlink()
    make_link(link, home / "nowhere.sh")

    result = run(shared_repo, home, *args)

    assert said(result.stdout)["claude"]["lib/j5-runtime.sh"] == LINK_TO_NOTHING
    assert result.returncode == 1
    assert run(shared_repo, home, *args, "--brief").stdout.startswith("johnny-five hooks: claude 1 still behind; codex")


def test_a_linked_folder_is_not_written_to(shared_repo: Path, home: Path) -> None:
    """It can be the working folder of another checkout."""
    install(home, profiles=("claude",))
    elsewhere = home / "elsewhere"
    shutil.move(hooks_dir(home) / "lib", elsewhere)
    write(elsewhere, {"j5-runtime.sh": content("lib/j5-runtime.sh", 1)})
    (elsewhere / "j5-runtime.js").unlink()
    make_link(hooks_dir(home) / "lib", elsewhere)
    before = tree(elsewhere)

    result = run(shared_repo, home, "--deploy")

    assert tree(elsewhere) == before
    report = said(result.stdout)["claude"]
    assert report["lib/j5-server-tool.py"] == "current"
    assert report["lib/j5-runtime.sh"] == THROUGH_A_LINK
    assert report["lib/j5-runtime.js"] == LINK_TO_NOTHING


def test_files_that_are_not_shipped_hooks_are_never_touched(shared_repo: Path, home: Path) -> None:
    others = {
        ".claude/settings.json": b'{"hooks": {}}',
        ".claude/settings.local.json": b"{}",
        ".claude/hooks/memory-context-triggers.local.json": b'{"commands": []}',
        ".claude/hooks/lib/other.local.json": b"{}",
        ".claude/hooks/somebody-elses.js": b"theirs",
        ".claude/hooks/state/first-message-1": b"",
        ".codex/hooks.json": b'{"hooks": {}}',
        ".codex/hooks/memory-context-triggers.local.json": b'{"commands": []}',
    }
    write(home, others)
    install(home, {name: content(name, 1) for name in VERSIONS})

    run(shared_repo, home, "--deploy")
    run(shared_repo, home, "--deploy", "--profile", "claude", "--add", "all")

    shipped = {f".{profile}/hooks/{name}" for profile in PROFILES for name in FILES}
    after = {name: data for name, data in tree(home).items() if name not in shipped and "/backup-" not in name}
    assert after == others


# --- Hooks a profile has never had ---


def test_a_hook_the_profile_never_had_stays_out_until_it_is_asked_for(shared_repo: Path, home: Path) -> None:
    plain = run(shared_repo, home, "--deploy")

    assert plain.returncode == 0
    assert installed(home) == {}
    assert "--add" in plain.stdout

    added = run(shared_repo, home, "--deploy", "--profile", "claude", "--add", "memory-context-inject.sh")

    assert added.returncode == 0, added.stdout + added.stderr
    assert set(installed(home)) == {
        "memory-context-inject.sh", "memory-context-inject.js", "lib/j5-runtime.js", "lib/j5-server-tool.py",
    }
    assert backups(home) == []
    assert installed(home, "codex") == {}


def test_every_hook_can_be_asked_for_at_once(shared_repo: Path, home: Path) -> None:
    run(shared_repo, home, "--deploy", "--profile", "codex", "--add", "all")

    assert installed(home, "codex") == {name: content(name) for name in FILES}
    if os.name != "nt":
        assert os.access(hooks_dir(home, "codex") / "session-start-recall.sh", os.X_OK)


@pytest.mark.parametrize("args", [
    ("--add", "all"),
    ("--deploy", "--add", "all"),
    ("--deploy", "--overwrite", "precompact-enforce.sh"),
    ("--deploy", "--profile", "claude", "--overwrite", "memory-context-triggers.local.json"),
    ("--deploy", "--profile", "claude", "--add", "../settings.json"),
])
def test_incomplete_or_unknown_requests_are_refused(args: tuple[str, ...], shared_repo: Path, home: Path) -> None:
    """--add and --overwrite are for one profile the user names, and for files this repository ships."""
    install(home, {"precompact-enforce.sh": b"mine\n"})
    before = tree(home)

    assert run(shared_repo, home, *args).returncode == 2
    assert tree(home) == before


# --- Safe while sessions are open ---


def test_files_arrive_before_the_files_that_load_them(
    shared_repo: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load()
    arrived: list[str] = []
    replace: Callable[..., None] = os.replace

    def record(source: Any, target: Any) -> None:
        arrived.append(Path(target).relative_to(hooks_dir(home)).as_posix())
        replace(source, target)

    monkeypatch.setattr(module.os, "replace", record)

    module.deploy(module.Source(shared_repo), hooks_dir(home), add=module.HOOKS)

    assert sorted(arrived) == sorted(FILES)
    kinds = [0 if name.startswith("lib/") else 1 if name.endswith(".js") else 2 for name in arrived]
    assert kinds == sorted(kinds)
    assert arrived[0] == "lib/j5-server-tool.py"


def test_the_temporary_file_does_not_take_the_place_of_another_file(shared_repo: Path, home: Path) -> None:
    module = load()
    name = "tool-failure-tracker.js"
    theirs = f".{name}.{os.getpid()}.new"
    install(home, {name: content(name, 1), theirs: b"theirs"})

    module.deploy(module.Source(shared_repo), hooks_dir(home))

    assert installed(home) == {other: content(other) for other in FILES} | {theirs: b"theirs"}


def test_a_file_that_is_in_use_is_replaced_once_it_is_free(
    shared_repo: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to replace a script while bash is running it."""
    module = load()
    install(home, {"session-start-recall.sh": content("session-start-recall.sh", 1)})
    refusals = [PermissionError(13, "in use"), PermissionError(13, "in use")]
    replace: Callable[..., None] = os.replace

    def busy(source: Any, target: Any) -> None:
        if refusals:
            raise refusals.pop()
        replace(source, target)

    monkeypatch.setattr(module.os, "replace", busy)

    module.deploy(module.Source(shared_repo), hooks_dir(home))

    assert installed(home) == {name: content(name) for name in FILES}


def test_a_file_that_stays_in_use_keeps_its_old_version_and_so_do_the_hooks_that_load_it(
    shared_repo: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load()
    old = {name: content(name, 1) for name in VERSIONS}
    install(home, old)
    replace: Callable[..., None] = os.replace

    def busy(source: Any, target: Any) -> None:
        if Path(target).name == "j5-runtime.sh":
            raise PermissionError(13, "in use")
        replace(source, target)

    monkeypatch.setattr(module.os, "replace", busy)
    monkeypatch.setattr(module, "WAIT_SECONDS", 0.2)

    states = {file.name: file for file in module.deploy(module.Source(shared_repo), hooks_dir(home))}

    assert states["lib/j5-runtime.sh"].text.startswith("1 version behind, could not be replaced")
    assert states["session-start-recall.sh"].text == "2 versions behind, waits for lib/j5-runtime.sh"
    # Everything is whole, and nothing is left lying around.
    assert installed(home) == {name: content(name) for name in FILES} | {
        name: old[name] for name in ("lib/j5-runtime.sh", "session-start-recall.sh")
    }


def test_a_file_edited_while_the_deploy_runs_is_not_replaced(
    shared_repo: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load()
    install(home, {"tool-failure-tracker.js": content("tool-failure-tracker.js", 1)})
    check = module.check

    def check_then_edit(*args: Any) -> Any:
        states = check(*args)
        write(hooks_dir(home), {"tool-failure-tracker.js": b"edited just now\n"})
        return states

    monkeypatch.setattr(module, "check", check_then_edit)

    module.deploy(module.Source(shared_repo), hooks_dir(home))

    assert installed(home)["tool-failure-tracker.js"] == b"edited just now\n"


@pytest.mark.parametrize("before", [content("tool-failure-tracker.js", 1), None], ids=["behind", "absent"])
def test_a_file_edited_while_the_deploy_waits_is_not_replaced(
    before: bytes | None, shared_repo: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait for a script that is in use can take seconds."""
    name = "tool-failure-tracker.js"
    module = load()
    install(home, {name: before or b""}, profiles=("claude",))
    if before is None:
        (hooks_dir(home) / name).unlink()
    replace: Callable[..., None] = os.replace
    edited: list[bool] = []

    def busy(source: Any, target: Any) -> None:
        if not edited:
            edited.append(True)
            write(hooks_dir(home), {name: b"edited just now\n"})
            raise PermissionError(13, "in use")
        replace(source, target)

    monkeypatch.setattr(module.os, "replace", busy)

    files = {file.name: file for file in module.deploy(module.Source(shared_repo), hooks_dir(home), add=[name])}

    assert "changed while this ran" in files[name].text
    assert installed(home) == {other: content(other) for other in FILES} | {name: b"edited just now\n"}


@pytest.mark.parametrize("before", [content("tool-failure-tracker.js", 1), None], ids=["behind", "absent"])
def test_a_link_made_while_the_deploy_waits_is_not_replaced(
    before: bytes | None, shared_repo: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "tool-failure-tracker.js"
    module = load()
    if before is not None:
        write(hooks_dir(home), {name: before})
    link = hooks_dir(home) / name
    replace: Callable[..., None] = os.replace

    def busy(source: Any, target: Any) -> None:
        if Path(target) == link and not link.is_symlink():
            if before is not None:
                shutil.move(link, home / "moved.js")
            make_link(link, home / "moved.js")
            raise PermissionError(13, "in use")
        replace(source, target)

    monkeypatch.setattr(module.os, "replace", busy)

    files = {file.name: file for file in module.deploy(module.Source(shared_repo), hooks_dir(home), add=[name])}

    assert "changed while this ran" in files[name].text
    assert link.is_symlink()


@pytest.mark.parametrize("branch", ["topic-2", "main"])
def test_only_merged_work_is_deployed(branch: str, repo: Path, home: Path) -> None:
    """Every session on the machine runs the installed hooks. A commit that is only local was not reviewed."""
    env = git_env(home)
    git(repo, "switch", "-qC", branch, env=env)
    commit(repo, "local", {"setup/hooks/tool-failure-tracker.js": b"not merged\n"}, env)
    install(home)
    before = tree(home)

    result = run(repo, home, "--deploy")

    assert result.returncode == 2
    assert "origin/main" in result.stderr
    assert tree(home) == before
    assert run(repo, home).returncode == 1, "reporting works on any commit"


def test_an_inherited_git_dir_does_not_change_the_source(shared_repo: Path, home: Path) -> None:
    """Git sets GIT_DIR for the hooks it runs, and it may name another repository."""
    install(home)
    env = {**git_env(home), "GIT_DIR": str(home / "nowhere")}

    result = subprocess.run([sys.executable, str(shared_repo / SCRIPT)], cwd=home, env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr


# --- The hook that deploys after a pull ---


@pytest.fixture
def armed(repo: Path, home: Path) -> Path:
    env = git_env(home)
    top = git(repo, "rev-parse", "--show-toplevel", env=env).stdout.strip()
    git(repo, "config", "core.hooksPath", f"{top}/.githooks", env=env)
    return repo


def publish(repo: Path, home: Path, files: dict[str, bytes]) -> None:
    commit(repo.parent / "origin", "newer", files, git_env(home))


def pull(repo: Path, home: Path, *args: str) -> list[str]:
    """Pull, and return what the hook printed. A pull that fails is an error here."""
    result = git(repo, *(args or ("pull", "-q")), env=git_env(home))
    return [line for line in (result.stdout + result.stderr).splitlines() if "johnny-five" in line]


def test_a_pull_that_changes_hooks_deploys_them_and_prints_one_line(armed: Path, home: Path) -> None:
    install(home, {"precompact-enforce.sh": b"mine\n"})
    (hooks_dir(home) / "memory-discipline-enforce.js").unlink()
    publish(armed, home, {"setup/hooks/tool-failure-tracker.js": b"new\n", "setup/hooks/precompact-enforce.sh": b"new\n"})

    result = git(armed, "pull", "-q", env=git_env(home))

    lines = (result.stdout + result.stderr).splitlines()
    assert len(lines) == 1, lines
    assert lines[0].startswith("johnny-five hooks: claude 1 updated, 1 locally modified; codex 1 updated, 1 locally modified")
    for profile in PROFILES:
        assert installed(home, profile)["tool-failure-tracker.js"] == b"new\n"
        assert installed(home, profile)["precompact-enforce.sh"] == b"mine\n"
    assert "memory-discipline-enforce.js" not in installed(home)


def test_a_pull_that_does_not_change_hooks_says_nothing(armed: Path, home: Path) -> None:
    install(home, {"tool-failure-tracker.js": content("tool-failure-tracker.js", 1)})
    before = tree(home)
    publish(armed, home, {"README.md": b"text\n"})

    assert pull(armed, home) == []
    assert tree(home) == before


def test_a_merge_on_another_branch_deploys_nothing(armed: Path, home: Path) -> None:
    install(home)
    before = tree(home)
    git(armed, "switch", "-qc", "topic-2", env=git_env(home))
    publish(armed, home, {"setup/hooks/tool-failure-tracker.js": b"new\n"})

    assert pull(armed, home, "pull", "-q", "origin", "main") == []
    assert (armed / "setup" / "hooks" / "tool-failure-tracker.js").read_text() == "new\n"
    assert tree(home) == before


def test_a_merge_in_a_worktree_deploys_nothing(armed: Path, home: Path, tmp_path: Path) -> None:
    """The setting is shared by every worktree of the clone."""
    env = git_env(home)
    install(home)
    before = tree(home)
    worktree = tmp_path / "worktree"
    git(armed, "worktree", "add", "-q", str(worktree), "-b", "topic-2", env=env)
    publish(armed, home, {"setup/hooks/tool-failure-tracker.js": b"new\n"})

    assert pull(worktree, home, "pull", "-q", "origin", "main") == []
    assert tree(home) == before


def test_a_local_merge_that_was_not_pushed_deploys_nothing(armed: Path, home: Path) -> None:
    """Its deploy script is as unreviewed as its hooks, so that does not run either."""
    env = git_env(home)
    install(home)
    before = tree(home)
    git(armed, "switch", "-qc", "topic-2", env=env)
    ran = home / "ran"
    commit(armed, "local", {
        "setup/hooks/tool-failure-tracker.js": b"not merged\n",
        SCRIPT.as_posix(): f"open({str(ran)!r}, 'w')\n".encode(),
    }, env)
    git(armed, "switch", "-q", "main", env=env)

    lines = pull(armed, home, "merge", "-q", "topic-2")

    assert lines == ["johnny-five hooks: not updated, this commit is not on origin/main"]
    assert not ran.exists()
    assert tree(home) == before


@pytest.mark.parametrize("breakage", ["the script crashes", "a file cannot be written"])
def test_a_deploy_that_fails_does_not_fail_the_pull(breakage: str, armed: Path, home: Path) -> None:
    changed = {"setup/hooks/tool-failure-tracker.js": b"new\n"}
    if breakage == "the script crashes":
        install(home)
        changed[SCRIPT.as_posix()] = b"raise RuntimeError('broken')\n"
        said_so = "failed"
    else:
        write(hooks_dir(home), {"lib": b"a file where a folder belongs", "tool-failure-tracker.js": content("tool-failure-tracker.js")})
        said_so = "claude 3 still behind"
    publish(armed, home, changed)

    lines = pull(armed, home)

    assert len(lines) == 1, lines
    assert git(armed, "rev-parse", "HEAD", env=git_env(home)).stdout == git(
        armed, "rev-parse", "origin/main", env=git_env(home)
    ).stdout
    assert said_so in lines[0]


def test_a_clone_that_was_not_armed_deploys_nothing(repo: Path, home: Path) -> None:
    install(home)
    publish(repo, home, {"setup/hooks/tool-failure-tracker.js": b"new\n"})

    assert pull(repo, home) == []
    assert installed(home)["tool-failure-tracker.js"] == content("tool-failure-tracker.js")


def test_the_committed_hook_can_run_everywhere() -> None:
    entry = subprocess.run(
        ["git", "ls-files", "-s", "--eol", ".githooks/post-merge"], cwd=ROOT, capture_output=True, text=True
    ).stdout
    assert entry.startswith("100755"), "git on Linux and macOS skips a hook that is not executable"
    assert "eol=lf" in entry


# --- The list of files, against the real hooks ---


def test_the_list_holds_every_shipped_file() -> None:
    """What each hook loads is checked against its code in test_hook_contracts.py."""
    module = load()
    folder = ROOT / "setup" / "hooks"
    tracked = subprocess.run(["git", "ls-files", "."], cwd=folder, capture_output=True, text=True).stdout.split()

    assert set(module.SHIPPED) == set(tracked)
    assert set(module.HOOKS) == set(HOOKS)
    assert not any(name.endswith(".local.json") for name in module.SHIPPED)
