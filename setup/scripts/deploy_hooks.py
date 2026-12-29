#!/usr/bin/env python3
"""Compare the installed hooks with this repository, and bring them up to date.

    python setup/scripts/deploy_hooks.py              say what is behind, change nothing
    python setup/scripts/deploy_hooks.py --deploy     update what is behind

Hooks run from copies in ~/.claude/hooks and ~/.codex/hooks, so merging a change
to setup/hooks updates neither. An installed file is matched against every
version this repository has ever had of it. That tells an older version, which is
safe to replace, from one somebody edited, which is not (issue #67).

This never edits a client's settings, and only ever writes the files in SHIPPED.
Exit code 0: nothing is behind. 1: something is, or still is. 2: it did not run.
"""

from __future__ import annotations

import argparse
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time


FOLDER = "setup/hooks"
COMMAND = "python setup/scripts/deploy_hooks.py"

# Every file this repository installs, with the files it loads. Installed in this
# order: a session can start a hook at any moment, so what a hook loads has to be
# there before the hook. The .sh files are last because they start the others.
SHIPPED: dict[str, tuple[str, ...]] = {
    "lib/j5-server-tool.py": (),
    "lib/j5-runtime.js": ("lib/j5-server-tool.py",),
    "lib/j5-runtime.sh": ("lib/j5-server-tool.py",),
    "memory-context-inject.js": ("lib/j5-runtime.js",),
    "user-prompt-correction.js": ("lib/j5-runtime.js",),
    "tool-failure-tracker.js": ("lib/j5-runtime.js",),
    "memory-discipline-track.js": ("lib/j5-runtime.js",),
    "memory-discipline-enforce.js": ("lib/j5-runtime.js",),
    "memory-context-inject.sh": ("memory-context-inject.js",),
    "user-prompt-correction.sh": ("user-prompt-correction.js",),
    "session-start-recall.sh": ("lib/j5-runtime.sh",),
    "precompact-enforce.sh": ("lib/j5-runtime.sh",),
}
# The files a client's settings name. No other shipped file loads these.
HOOKS: tuple[str, ...] = tuple(
    name for name in SHIPPED if not any(name in parts for parts in SHIPPED.values())
)
PROFILES = ("claude", "codex")

CURRENT, BEHIND, MODIFIED, MISSING, ABSENT = "current", "behind", "modified", "missing", "absent"

# Windows does not let a script be replaced while bash runs it. The slowest hook
# takes about 7 seconds, when it has to load the model itself.
WAIT_SECONDS: float = 15

# Git sets these for the hooks it runs. They would make it answer for another repository.
_INHERITED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX")


class DeployError(RuntimeError):
    """The check or the deploy cannot be done at all."""


@dataclass
class HookFile:
    """One shipped file in one profile."""

    name: str
    state: str
    text: str
    """What the report says about it."""
    found: str = ""
    """The blob id of the installed copy, or nothing when there is none."""
    linked: bool = False
    """Whether it, or the folder it is in, is a link. Then it is kept in a place that is not ours to write."""
    changed: bool = False
    backup: Path | None = None

    @property
    def behind(self) -> bool:
        # A link to nothing is the user's, so it is not replaced. But no hook can run or load it.
        return self.state in (BEHIND, MISSING) or (self.state == MODIFIED and not self.found)


def parts_of(name: str) -> list[str]:
    """Everything ``name`` loads, directly or through another file, nearest first."""
    parts: list[str] = list(SHIPPED[name])
    for part in parts:
        parts += [deeper for deeper in SHIPPED[part] if deeper not in parts]
    return parts


class Source:
    """The hooks as committed in the checkout at ``root``, and every version they ever had."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.commit: str = self._text("rev-parse", "--short", "HEAD")
        self.branch: str = self._text("symbolic-ref", "--quiet", "--short", "HEAD", optional=True)
        self.published: str = (
            self._text("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", optional=True) or "origin/main"
        )
        """The remote's default branch. What is on it was merged."""
        self.versions: dict[str, list[str]] = self._versions()

    def _git(self, *args: str, given: bytes = b"", optional: bool = False) -> bytes:
        env = {name: value for name, value in os.environ.items() if name not in _INHERITED}
        try:
            answer = subprocess.run(["git", "-C", str(self.root), *args], input=given, capture_output=True, env=env)
        except OSError as error:
            raise DeployError(f"git could not be started: {error}") from error
        if answer.returncode == 0:
            return answer.stdout
        if optional:
            return b""
        raise DeployError(f"git {args[0]}: {answer.stderr.decode('utf-8', 'replace').strip()}")

    def _text(self, *args: str, optional: bool = False) -> str:
        return self._git(*args, optional=optional).decode("utf-8", "replace").strip()

    def _versions(self) -> dict[str, list[str]]:
        """The blob ids each shipped file has had, the committed one first and the oldest last."""
        found: dict[str, list[str]] = {}
        for entry in self._git("ls-tree", "-r", "-z", "HEAD", "--", FOLDER).split(b"\0")[:-1]:
            details, path = entry.decode("utf-8", "replace").split("\t", 1)
            found[path] = [details.split()[2]]
        # Merges are compared with each parent (-m): one that solved a conflict made a version of its own.
        commits = self._git("rev-list", "--full-history", "--topo-order", "HEAD", "--", FOLDER)
        changes = self._git(
            "diff-tree", "--stdin", "-r", "-m", "--root", "--no-commit-id", "--no-renames", "--raw", "-z", "--", FOLDER,
            given=commits,
        ).split(b"\0")
        for details, path in zip(changes[::2], changes[1::2]):
            blob = details.split()[3].decode()
            if (versions := found.get(path.decode("utf-8", "replace"))) and blob.strip("0") and blob not in versions:
                versions.append(blob)
        try:
            return {name: found[f"{FOLDER}/{name}"] for name in SHIPPED}
        except KeyError as error:
            raise DeployError(f"commit {self.commit} does not have {error.args[0]}") from error

    def content(self, name: str) -> bytes:
        """The committed bytes. Not the working file's: core.autocrlf may have changed those."""
        return self._git("cat-file", "blob", self.versions[name][0])

    def blob_id(self, content: bytes) -> str:
        """The id git gives ``content``, in this repository's hash."""
        algorithm = "sha1" if len(next(iter(self.versions.values()))[0]) == 40 else "sha256"
        return hashlib.new(algorithm, b"blob %d\0" % len(content) + content).hexdigest()

    def elsewhere(self, name: str, blob: str) -> str:
        """The commit outside this history that made ``blob`` the content of ``name``, if there is one."""
        commits = self._text(
            "log", "--all", "--full-history", "-m", "--reverse", "--format=%h", f"--find-object={blob}", "--", f"{FOLDER}/{name}",
            optional=True,
        )
        return commits.partition("\n")[0]

    def merged(self) -> bool:
        """Whether the remote's default branch has every commit this checkout has."""
        return self._text("rev-list", "--count", f"{self.published}..HEAD", optional=True) == "0"

    def notes(self) -> list[str]:
        """What the reader has to know about this checkout to trust the report."""
        notes: list[str] = []
        if self._text("--no-optional-locks", "status", "--porcelain", "--", FOLDER):
            notes.append(f"{FOLDER} has uncommitted changes. They are not compared and not deployed.")
        if self._text("rev-list", "--count", f"HEAD..{self.published}", "--", FOLDER, optional=True) not in ("", "0"):
            notes.append(f"{self.published} has newer hooks than this checkout, and a copy of those counts as locally modified here.")
        if self._text("rev-parse", "--is-shallow-repository") == "true":
            notes.append("This clone has no full history, so an older version counts as locally modified. Run: git fetch --unshallow")
        return notes


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _difference(installed: bytes, committed: bytes) -> str:
    matcher = SequenceMatcher(None, committed.splitlines(), installed.splitlines(), autojunk=False)
    lines = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal")
    if not lines:
        return "only the line endings differ"
    return "1 line differs" if lines == 1 else f"{lines} lines differ"


def _linked(hooks_dir: Path, name: str) -> bool:
    expected = os.path.join(os.path.realpath(hooks_dir), name)
    return os.path.normcase(os.path.realpath(hooks_dir / name)) != os.path.normcase(expected)


def check(source: Source, hooks_dir: Path) -> list[HookFile]:
    """The state of every shipped file in ``hooks_dir``, in the order they are installed."""
    installed: dict[str, bytes] = {
        name: (hooks_dir / name).read_bytes() for name in SHIPPED if (hooks_dir / name).is_file()
    }
    needed_by: dict[str, str] = {}
    for name in installed:
        for part in parts_of(name):
            needed_by.setdefault(part, name)

    files: list[HookFile] = []
    for name, versions in source.versions.items():
        found = source.blob_id(installed[name]) if name in installed else ""
        linked = _linked(hooks_dir, name)
        if found == versions[0]:
            state, text = CURRENT, "current"
        elif linked and not found:
            state, text = MODIFIED, "locally modified, a link to a file that is not there"
        elif not found and name in needed_by:
            state, text = MISSING, f"missing, and {needed_by[name]} needs it"
        elif not found:
            state, text = ABSENT, "not installed"
        elif found in versions and not linked:
            state, text = BEHIND, f"{_count(versions.index(found), 'version')} behind"
        else:
            state, text = MODIFIED, f"locally modified, {_difference(installed[name], source.content(name))}"
            if linked:
                text += ", reached through a link"
            elif commit := source.elsewhere(name, found):
                text += f", as in commit {commit}, which this branch does not have"
        files.append(HookFile(name, state, text, found, linked))
    return files


def deploy(
    source: Source,
    hooks_dir: Path,
    add: Collection[str] = (),
    overwrite: Collection[str] = (),
    *,
    dry_run: bool = False,
) -> list[HookFile]:
    """Update what is behind in ``hooks_dir``, and return the state of every file afterwards.

    ``add`` names hooks to install although the profile never had them.
    ``overwrite`` names files to replace although somebody edited them.
    """
    files = check(source, hooks_dir)
    wanted = {name for hook in add for name in (hook, *parts_of(hook))}
    deadline = time.monotonic() + WAIT_SECONDS
    backup: Path | None = None
    kept: set[str] = set()
    for file in files:
        if file.state == ABSENT and file.name in wanted:
            file.state = MISSING
        if file.state in (CURRENT, ABSENT):
            continue
        if file.state == MODIFIED and file.name not in overwrite:
            kept.add(file.name)
            continue
        # The new version may need something its library got at the same time. The
        # old one works with what is there today, so it stays until both can go.
        waits_for = next((part for part in parts_of(file.name) if part in kept), None)
        if waits_for:
            file.text += f", waits for {waits_for}"
            kept.add(file.name)
            continue
        if not dry_run:
            try:
                if file.found:
                    backup = backup or _new_backup_folder(hooks_dir)
                    file.backup = backup
                _replace(hooks_dir, file, source, deadline)
            except OSError as error:
                file.text += f", could not be replaced: {error.strerror or error}"
                kept.add(file.name)
                continue
        file.text = f"updated, was {file.text}" if file.found else "installed"
        file.state = CURRENT
        file.changed = True
    return files


def _new_backup_folder(hooks_dir: Path) -> Path:
    name = f"backup-{datetime.now(timezone.utc):%Y-%m-%dT%H%M%SZ}"
    for suffix in ("", *(f"-{number}" for number in range(2, 100))):
        try:
            (hooks_dir / (name + suffix)).mkdir()
        except FileExistsError:
            continue
        return hooks_dir / (name + suffix)
    raise FileExistsError(f"{hooks_dir / name} already exists")


def _replace(hooks_dir: Path, file: HookFile, source: Source, deadline: float) -> None:
    """Put the committed version in place in one step, after saving what is there in ``file.backup``."""
    path = hooks_dir / file.name
    mode = 0o644
    if file.backup:
        saved = file.backup / file.name
        saved.parent.mkdir(exist_ok=True)
        shutil.copy2(path, saved)
        mode = stat.S_IMODE(path.stat().st_mode)
    if path.suffix == ".sh":
        mode |= 0o111

    path.parent.mkdir(parents=True, exist_ok=True)
    handle, fresh_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".new", dir=path.parent)
    fresh = Path(fresh_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(source.content(file.name))
            stream.flush()
            os.fsync(stream.fileno())
        fresh.chmod(mode)
        while True:
            # Checked before each try, because the wait leaves time to edit the file.
            found = source.blob_id(path.read_bytes()) if path.exists() else ""
            if (found, _linked(hooks_dir, file.name)) != (file.found, file.linked):
                raise OSError("it changed while this ran")
            try:
                os.replace(fresh, path)
                return
            except PermissionError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
    finally:
        fresh.unlink(missing_ok=True)


def require_merged(source: Source) -> None:
    """Every session on the machine runs the installed hooks, so only merged ones are installed."""
    if not source.merged():
        raise DeployError(f"only what is on {source.published} is deployed, and commit {source.commit} is not")


def _brief(profile: str, files: list[HookFile]) -> str:
    counts = (
        (sum(file.changed for file in files), "updated"),
        (sum(file.behind for file in files), "still behind"),
        (sum(file.state == MODIFIED and not file.behind for file in files), "locally modified"),
    )
    return f"{profile} " + (", ".join(f"{number} {what}" for number, what in counts if number) or "nothing to update")


def _advice(files: list[HookFile], deployed: bool) -> list[str]:
    lines: list[str] = []
    if any(file.behind for file in files) and not deployed:
        lines.append(f"Update what is behind: {COMMAND} --deploy")
    if any(file.state == MODIFIED for file in files):
        lines.append("A locally modified file is replaced only when you name it: --deploy --profile <profile> --overwrite <file>")
        lines.append(f"Look at the difference first: git diff --no-index {FOLDER}/<file> <installed file>")
    if any(file.state == ABSENT and file.name in HOOKS for file in files):
        lines.append("A hook that is not installed is added only when you name it: --deploy --profile <profile> --add <hook>")
        lines.append("It does nothing until the client's settings name it: docs/INTEGRATION.md")
    return lines


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compare the installed hooks with this repository, and update them.")
    parser.add_argument("--deploy", action="store_true", help="update what is behind; without it nothing is changed")
    parser.add_argument("--profile", action="append", choices=PROFILES, help="only this profile (default: each that exists)")
    parser.add_argument(
        "--add", nargs="+", action="extend", default=[], metavar="HOOK", choices=[*HOOKS, "all"],
        help="also install this hook, which the profile never had, or all of them",
    )
    parser.add_argument(
        "--overwrite", nargs="+", action="extend", default=[], metavar="FILE", choices=list(SHIPPED),
        help="also replace this file, although it was modified locally",
    )
    parser.add_argument("--brief", action="store_true", help="print one line")
    args = parser.parse_args(argv)
    if args.add or args.overwrite:
        if not args.deploy:
            parser.error("--add and --overwrite only mean something with --deploy")
        if len(set(args.profile or ())) != 1:
            parser.error("--add and --overwrite need one --profile")
    if "all" in args.add:
        args.add = list(HOOKS)
    return args


def _run(args: argparse.Namespace) -> int:
    source = Source(Path(__file__).resolve().parents[2])
    if args.deploy:
        require_merged(source)
    report: list[str] = [f"Hooks as committed in {source.commit} ({source.branch or 'no branch'})", ""]
    brief: list[str] = []
    everything: list[HookFile] = []
    for profile in PROFILES:
        folder = Path.home() / f".{profile}"
        if args.profile and profile not in args.profile:
            continue
        if not args.profile and not folder.is_dir():
            report += [f"{profile}: skipped, there is no {folder}", ""]
            continue
        hooks_dir = folder / "hooks"
        files = deploy(source, hooks_dir, args.add, args.overwrite) if args.deploy else check(source, hooks_dir)
        everything += files
        brief.append(_brief(profile, files))
        report += [f"{profile}: {hooks_dir}", *(f"  {file.name:<30}{file.text}" for file in files)]
        backup = next((file.backup for file in files if file.changed and file.backup), None)
        report += [f"  What was replaced is in {backup}", ""] if backup else [""]

    if args.brief:
        unfinished = any(file.behind or file.state == MODIFIED for file in everything)
        print(f"johnny-five hooks: {'; '.join(brief) or 'no profile'}" + (f". See: {COMMAND}" if unfinished else ""))
    else:
        print("\n".join([*report, *source.notes(), *_advice(everything, args.deploy)]).rstrip())
    return 1 if any(file.behind for file in everything) else 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return _run(args)
    except (DeployError, OSError) as error:
        if args.brief:
            print(f"johnny-five hooks: the deploy failed: {' '.join(str(error).split())}. See: {COMMAND}")
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    # A path can hold characters the console's encoding does not have.
    sys.stdout.reconfigure(errors="replace")
    sys.exit(main())
