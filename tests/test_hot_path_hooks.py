"""The two hooks that run before every prompt and every tool call (issues #42 and #41).

``user-prompt-correction`` and ``memory-context-inject`` almost always have
nothing to do, and the client waits for them anyway. They run as one Node
process, which starts ``git`` and ``docker`` only when there is something to
look up. The whole hook runs here, from its ``.sh`` entry point, with a
stand-in ``docker`` executable.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.fake_commands import count_processes, install_command, path_with_fake_docker
from tests.test_hook_contracts import (
    HOOKS_DIR,
    ROOT,
    _bash_executable,
    _clean_env,
    _fixture,
    _git_bash_path,
    _is_dir,
)

PROMPT_HOOK: str = "user-prompt-correction.sh"
TOOL_HOOK: str = "memory-context-inject.sh"
LOCAL_TRIGGERS: str = "memory-context-triggers.local.json"
ANSWER: str = '{"hookSpecificOutput": {"hookEventName": "Stub", "additionalContext": "container reached"}}'


class Hooks:
    """The hooks deployed to a temporary home and run inside a project, with every docker call recorded."""

    def __init__(self, tmp_path: Path) -> None:
        self.folder: Path = tmp_path / "home" / "hooks"
        shutil.copytree(HOOKS_DIR, self.folder, ignore=shutil.ignore_patterns("state", LOCAL_TRIGGERS))
        self.project: Path = tmp_path / "project"
        self.project.mkdir()
        self.log: Path = tmp_path / "docker.jsonl"
        self.env: dict[str, str] = _clean_env({
            "PATH": path_with_fake_docker(tmp_path / "bin"),
            "J5_TEST_ANSWER": ANSWER,
            "J5_TEST_DOCKER_LOG": str(self.log),
            # The stand-in project is not a repository; without the ceiling git
            # would find the one this test suite lives in.
            "GIT_CEILING_DIRECTORIES": str(tmp_path),
        })

    def command(self, hook: str) -> list[str]:
        return [_bash_executable(), _git_bash_path(self.folder / hook)]

    def run(self, hook: str, payload: dict[str, Any], cwd: Path | None = None) -> str:
        """Run a hook on a payload; return the context it adds, or '' when it adds none."""
        result = subprocess.run(
            self.command(hook),
            input=json.dumps({"session_id": "s-42", "cwd": str(self.project)} | payload).encode("utf-8"),
            cwd=cwd or self.project,
            env=self.env,
            capture_output=True,
            check=False,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == b""
        return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"] if result.stdout else ""

    def submit(self, prompt: str, **fields: Any) -> str:
        return self.run(PROMPT_HOOK, {"hook_event_name": "UserPromptSubmit", "prompt": prompt} | fields)

    def use_tool(self, tool: str, tool_input: dict[str, Any], **fields: Any) -> str:
        return self.run(
            TOOL_HOOK, {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input} | fields
        )

    def after_the_first_message(self, session: str = "s-42") -> None:
        self.state(f"first-message-{session}").parent.mkdir(exist_ok=True)
        self.state(f"first-message-{session}").touch()

    def state(self, name: str) -> Path:
        return self.folder / "state" / name

    def lookups(self) -> list[dict[str, str]]:
        """What each `docker exec` was sent, in order."""
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.is_file() else []
        return [call["sent"] for call in calls if call["command"] == "exec"]


@pytest.fixture()
def hooks(tmp_path: Path) -> Hooks:
    return Hooks(tmp_path)


# ---------------------------------------------------------------------------
# One process when there is nothing to do
# ---------------------------------------------------------------------------

NOTHING_TO_DO: list[Any] = [
    pytest.param(PROMPT_HOOK, {"prompt": "Add a test for the empty file case"}, id="prompt"),
    pytest.param(TOOL_HOOK, {"tool_name": "Bash", "tool_input": {"command": "git status --short"}}, id="bash"),
    pytest.param(TOOL_HOOK, {"tool_name": "Edit", "tool_input": {"file_path": "/proj/docs/notes.md"}}, id="edit"),
]


@pytest.mark.skipif(os.name != "nt", reason="processes are counted with a Windows job object")
@pytest.mark.parametrize(("hook", "payload"), NOTHING_TO_DO)
def test_a_hook_with_nothing_to_do_starts_one_node_process(hook: str, payload: dict[str, Any], hooks: Hooks) -> None:
    """Counted against a script that only starts an empty Node script, so the shell's own processes cancel out."""
    hooks.after_the_first_message()
    (hooks.folder / "empty.js").write_text("", encoding="utf-8")
    (hooks.folder / "empty.sh").write_text('#!/bin/sh\nexec node "${0%.sh}.js"\n', encoding="utf-8", newline="\n")
    body = json.dumps({"session_id": "s-42", "cwd": str(hooks.project)} | payload).encode("utf-8")
    options: dict[str, Any] = {"input": body, "cwd": hooks.project, "env": hooks.env}

    least, empty = count_processes(hooks.command("empty.sh"), **options)
    count, result = count_processes(hooks.command(hook), **options)

    assert empty.returncode == 0, empty.stderr
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    assert count == least


@pytest.mark.parametrize("hook", [PROMPT_HOOK, TOOL_HOOK])
def test_the_shell_entry_point_only_hands_over_to_node(hook: str) -> None:
    """Holds on every platform: each line but the hand-over is a comment or a shell builtin."""
    lines = [line for line in (HOOKS_DIR / hook).read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]

    assert lines[-1] == 'exec node "${0%.sh}.js"'
    assert all(line.startswith("unset ") for line in lines[:-1])
    assert (HOOKS_DIR / hook).with_suffix(".js").is_file()


@pytest.mark.skipif(os.name != "nt", reason="the Codex manifest passes a backslash path on Windows only")
def test_the_entry_point_works_from_the_path_the_codex_manifest_uses(hooks: Hooks) -> None:
    result = subprocess.run(
        [_bash_executable(), str(hooks.folder / TOOL_HOOK)],
        input=json.dumps({"session_id": "s-42", "cwd": str(hooks.project), "tool_name": "Bash", "tool_input": {"command": "docker compose up"}}).encode(),
        cwd=hooks.project, env=hooks.env, capture_output=True, check=False, timeout=90,
    )

    assert result.stdout.decode() == ANSWER, result.stderr


@pytest.mark.parametrize("setting", [{"MSYS_NO_PATHCONV": "1"}, {"MSYS2_ARG_CONV_EXCL": "*"}])
def test_the_entry_point_works_when_git_bash_does_not_convert_paths(setting: dict[str, str], hooks: Hooks) -> None:
    """Node cannot open /c/..., and with these settings Git Bash would hand it exactly that."""
    hooks.env.update(setting)

    assert hooks.use_tool("Bash", {"command": "docker compose up"}) == "container reached"


@pytest.mark.parametrize("hook", [PROMPT_HOOK, TOOL_HOOK])
@pytest.mark.parametrize("payload", [b"", b"not json", b"null", b"[]", b'"text"', b"{}"])
def test_a_payload_a_hook_cannot_use_is_ignored(hook: str, payload: bytes, hooks: Hooks) -> None:
    result = subprocess.run(
        hooks.command(hook), input=payload, cwd=hooks.project, env=hooks.env, capture_output=True, check=False, timeout=90
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")


# ---------------------------------------------------------------------------
# A payload of several lines is read whole (issue #41)
# ---------------------------------------------------------------------------


def test_a_correction_on_a_later_line_keeps_its_session_and_project(hooks: Hooks) -> None:
    hooks.after_the_first_message()
    elsewhere = hooks.project.parent / "elsewhere"
    elsewhere.mkdir()

    # The hook runs in another folder than the payload names: only the payload can give the right one.
    context = hooks.run(
        PROMPT_HOOK, {"prompt": "Thanks for the summary.\n\nActually that is the wrong importer."}, cwd=elsewhere
    )

    assert context == "container reached"
    [sent] = hooks.lookups()
    assert _is_dir(sent["NB_CWD"], hooks.project)
    assert sent["NB_QUERY"] == "Thanks for the summary.\n\nActually that is the wrong importer."
    state = json.loads(hooks.state("memory-discipline-s-42.json").read_text(encoding="utf-8"))
    assert state == {"correction_seen": True, "searches_at_correction": 0}


def test_a_new_correction_counts_searches_from_that_point(hooks: Hooks) -> None:
    hooks.after_the_first_message()
    hooks.state("memory-discipline-s-42.json").write_text(json.dumps({"edits": 2, "searches": 4}), encoding="utf-8")

    hooks.submit("Actually, that is wrong.")

    state = json.loads(hooks.state("memory-discipline-s-42.json").read_text(encoding="utf-8"))
    assert state == {"edits": 2, "searches": 4, "correction_seen": True, "searches_at_correction": 4}


def test_a_signal_split_over_two_lines_is_not_a_correction(hooks: Hooks) -> None:
    """Lines are matched one at a time, as grep matched them: 'no' closes one line, 'that' opens the next."""
    hooks.after_the_first_message()

    assert hooks.submit("The answer is no\nthat file stays") == ""
    assert hooks.lookups() == []


@pytest.mark.parametrize("prompt", [
    "<system-reminder>\nActually, that is wrong.\n</system-reminder>\nAdd a test for the empty file case",
    '<scheduled-task name="nightly">\nSay why it failed and what should have run.\n</scheduled-task>',
], ids=["client-context", "scheduled-task"])
def test_words_the_user_did_not_write_are_not_a_correction(prompt: str, hooks: Hooks) -> None:
    """Reading the whole prompt brings these into view. If they counted as a correction, the turn
    could not end without a search nobody asked for."""
    hooks.after_the_first_message()

    assert hooks.submit(prompt) == ""
    assert not hooks.state("memory-discipline-s-42.json").exists()


def test_the_text_searched_for_is_cut_between_characters(hooks: Hooks) -> None:
    hooks.after_the_first_message()

    hooks.submit("Actually, " + "語" * 200)

    [sent] = hooks.lookups()
    assert sent["NB_QUERY"] == "Actually, " + "語" * 96  # 10 + 96 * 3 = 298 of the 300 bytes


def test_a_first_message_is_searched_for_by_its_opening(hooks: Hooks) -> None:
    """At most 300 characters, counted as characters whatever they are, and never half a word."""
    hooks.submit("Port 🚀🚀 the " + "importer " * 40)

    [sent] = hooks.lookups()
    assert sent["NB_QUERY"] == "Port 🚀🚀 the " + " ".join(["importer"] * 32)
    assert len(sent["NB_QUERY"]) <= 300 < len(sent["NB_QUERY"] + " importer")


def test_a_command_of_several_lines_keeps_its_session_and_project(hooks: Hooks) -> None:
    elsewhere = hooks.project.parent / "elsewhere"
    elsewhere.mkdir()
    payload = {"tool_name": "Bash", "tool_input": {"command": "cd service\ndocker compose up -d"}}

    assert hooks.run(TOOL_HOOK, payload, cwd=elsewhere) == "container reached"

    [sent] = hooks.lookups()
    assert _is_dir(sent["NB_CWD"], hooks.project)
    assert sent["NB_KEY"] == "bash:docker"
    assert list(json.loads(hooks.state("memory-context-cache-s-42.json").read_text(encoding="utf-8"))) == ["bash:docker"]


def test_a_codex_patch_is_looked_up_by_the_file_it_changes(hooks: Hooks) -> None:
    """A patch always has several lines, and the file is never named on the first."""
    assert hooks.run(TOOL_HOOK, _fixture("codex-pre-tool-use.json") | {"cwd": str(hooks.project)}) == "container reached"

    [sent] = hooks.lookups()
    assert (sent["NB_QUERY"], sent["NB_KEY"]) == ("example apps", "edit:apps/example.ts")


# ---------------------------------------------------------------------------
# Tool triggers, shipped and local
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "tool_input", "query", "key"), [
    ("Edit", {"file_path": "Z:/proj/src/importer/parse-rows.ts"}, "parse-rows importer", "edit:Z:/proj/src/importer/parse-rows.ts"),
    ("Write", {"file_path": "Z:/proj/libs/Data.Access/Store.CS"}, "Store Data.Access", "edit:Z:/proj/libs/Data.Access/Store.CS"),
    ("apply_patch", {"command": "*** Update File: web/src/pages/home.tsx"}, "home pages", "edit:src/pages/home.tsx"),
    ("Bash", {"command": "cd x && git worktree add ../y"}, "git worktree naming convention setup", "bash:git-worktree"),
    ("Bash", {"command": "npm ci"}, "npm install peer-deps lockfile gotchas", "bash:npm-install"),
    ("Bash", {"command": "DOCKER compose up"}, "docker container lifecycle volume gotchas", "bash:docker"),
    # The first pattern that matches wins.
    ("Bash", {"command": "docker run x npm install"}, "npm install peer-deps lockfile gotchas", "bash:npm-install"),
])
def test_the_shipped_triggers(tool: str, tool_input: dict[str, str], query: str, key: str, hooks: Hooks) -> None:
    assert hooks.use_tool(tool, tool_input) == "container reached"

    [sent] = hooks.lookups()
    assert (sent["NB_QUERY"], sent["NB_KEY"]) == (query, key)


def test_a_trigger_is_looked_up_again_only_after_five_minutes(hooks: Hooks) -> None:
    command = {"command": "docker compose up"}
    assert hooks.use_tool("Bash", command) == "container reached"
    assert hooks.use_tool("Bash", command) == ""
    assert hooks.use_tool("Bash", command, session_id="another") == "container reached"

    cache = hooks.state("memory-context-cache-s-42.json")
    [looked_up_at] = json.loads(cache.read_text(encoding="utf-8")).values()
    week = 7 * 86400
    cache.write_text(json.dumps({"bash:docker": looked_up_at - 301, "old": looked_up_at - week - 60}), encoding="utf-8")

    assert hooks.use_tool("Bash", command) == "container reached"
    assert list(json.loads(cache.read_text(encoding="utf-8"))) == ["bash:docker"]  # entries over a week old are dropped


@pytest.mark.parametrize(("containers", "problem"), [
    ("", "canonical johnny-five container is not running"),
    ("johnny-five johnny_five_copy", "multiple Johnny-Five-like containers are running (johnny-five johnny_five_copy); refusing to attach"),
])
def test_an_unusable_container_is_reported_and_not_searched(containers: str, problem: str, hooks: Hooks) -> None:
    hooks.after_the_first_message()
    hooks.env["J5_TEST_CONTAINERS"] = containers

    assert hooks.use_tool("Bash", {"command": "docker compose up"}) == (
        f"memory-context-inject: {problem}; no automatic search was run. "
        "Restore SSE and start a fresh task to reload MCP tools."
    )
    assert hooks.submit("Actually, that is wrong.") == (
        f"correction-signal hook: {problem}; no automatic search was run. "
        "Restore the SSE service, then start a fresh task to reload MCP tools."
    )
    # Session start reports it already, so a first message does not.
    assert hooks.submit("Port the importer", session_id="new") == ""
    assert hooks.lookups() == []


def test_local_triggers_replace_the_shipped_ones_section_by_section(hooks: Hooks) -> None:
    (hooks.folder / LOCAL_TRIGGERS).write_text(json.dumps({
        "comment": "why these",
        "edit_tools": ["Edit", "MultiEdit"],
        "edit_paths": [r"/views/.*\.html$", r"[\\/]layouts[\\/].*\.json$"],
        "commands": [{"pattern": r"\bmake\s+deploy\b", "query": "deploy checklist", "key": "bash:deploy", "comment": "bit us once"}],
    }), encoding="utf-8")

    assert hooks.use_tool("MultiEdit", {"file_path": "/proj/views/home.html"}) == "container reached"
    assert hooks.use_tool("Edit", {"file_path": r"Z:\proj\layouts\main.json"}) == "container reached"
    assert hooks.use_tool("Bash", {"command": "make deploy"}) == "container reached"
    assert [(sent["NB_QUERY"], sent["NB_KEY"]) for sent in hooks.lookups()] == [
        ("home views", "edit:/proj/views/home.html"),
        ("main layouts", r"edit:Z:\proj\layouts\main.json"),
        ("deploy checklist", "bash:deploy"),
    ]

    assert hooks.use_tool("Write", {"file_path": "/proj/views/home2.html"}) == ""
    assert hooks.use_tool("Edit", {"file_path": "/proj/src/a.ts"}) == ""
    assert hooks.use_tool("Bash", {"command": "docker compose up"}) == ""
    # The section the file leaves out keeps the shipped patterns.
    assert hooks.use_tool("apply_patch", {"command": "*** Update File: src/a.ts"}) == "container reached"


@pytest.mark.parametrize(("text", "reason"), [
    ("{ not json", "not valid JSON"),
    ("[]", "not a JSON object"),
    ('{"command": []}', 'unknown section "command"'),
    ('{"edit_paths": "/src/"}', '"edit_paths" must be a list of texts'),
    ('{"edit_paths": ["("]}', 'not a usable pattern: "("'),
    ('{"edit_paths": ["[[:space:]]x"]}', 'not a usable pattern: "[[:space:]]x"'),
    ('{"commands": [{"pattern": "x", "query": "y"}]}', '"commands" entries need a "pattern", a "query" and a "key"'),
])
def test_a_local_file_that_cannot_be_used_is_reported_once_and_the_shipped_triggers_stay(
    text: str, reason: str, hooks: Hooks
) -> None:
    """Going quiet would hide that none of the owner's triggers work."""
    (hooks.folder / LOCAL_TRIGGERS).write_text(text, encoding="utf-8")

    # A hook prints one thing. A command with a lookup keeps it, and the next one without gets the notice.
    assert hooks.use_tool("Bash", {"command": "npm ci"}) == "container reached"
    notice = hooks.use_tool("Bash", {"command": "ls"})

    assert notice.startswith(f"memory-context-inject: {LOCAL_TRIGGERS} is not used: {reason}")
    assert "shipped example triggers" in notice
    assert hooks.use_tool("Bash", {"command": "ls"}) == ""
    assert hooks.use_tool("Bash", {"command": "docker compose up"}) == "container reached"


def test_a_local_file_saved_with_a_byte_order_mark_is_read(hooks: Hooks) -> None:
    """Windows editors add one."""
    (hooks.folder / LOCAL_TRIGGERS).write_text(
        json.dumps({"commands": [{"pattern": "deploy", "query": "deploy checklist", "key": "bash:deploy"}]}), encoding="utf-8-sig"
    )

    assert hooks.use_tool("Bash", {"command": "deploy"}) == "container reached"


def test_the_documented_local_file_is_one_the_hook_accepts(hooks: Hooks) -> None:
    guide = (ROOT / "docs" / "INTEGRATION.md").read_text(encoding="utf-8")
    [example] = [block for block in re.findall(r"```json\n(.*?)```", guide, re.DOTALL) if '"edit_paths"' in block]
    (hooks.folder / LOCAL_TRIGGERS).write_text(example, encoding="utf-8")
    documented = json.loads(example)

    assert hooks.use_tool("Bash", {"command": "ls"}) == ""  # no notice
    assert set(documented) == {"edit_tools", "edit_paths", "patch_paths", "commands"}


# ---------------------------------------------------------------------------
# Nothing in the project is loaded or run (issue #69)
# ---------------------------------------------------------------------------


def test_nothing_in_the_project_is_run(hooks: Hooks) -> None:
    """A hook runs inside the project. Nothing lying there may be loaded as a module or started as a program.

    Windows looks for a program in the current folder before PATH, so there a
    `docker.exe` or `git.exe` in the project is as good as a planted module.
    One variable turns that lookup off. Claude Code sets it for what it starts,
    and a client that does not must be as safe.
    """
    hooks.env = {name: value for name, value in hooks.env.items() if name.lower() != "nodefaultcurrentdirectoryinexepath"}
    ran = hooks.project.parent / "ran"
    planted_js = f"require('node:fs').writeFileSync({json.dumps(str(ran))}, __filename);\n"
    for name in ("fs", "path", "child_process", "j5-runtime", "planted"):
        (hooks.project / f"{name}.js").write_text(planted_js, encoding="utf-8")
        for folder in ("lib", "node_modules"):
            (hooks.project / folder).mkdir(exist_ok=True)
            (hooks.project / folder / f"{name}.js").write_text(planted_js, encoding="utf-8")
    (hooks.project / "json.py").write_text(f"open({str(ran)!r}, 'w').close()\n", encoding="utf-8")
    (hooks.project / "package.json").write_text('{"type": "module", "main": "./planted.js"}', encoding="utf-8")
    for name in ("docker", "git", "node", "python"):
        install_command(hooks.project, name, f"open({str(ran)!r}, 'w').write({name!r})")
    # A setting that makes Node load a file, named relative to the current folder.
    hooks.env["NODE_OPTIONS"] = "--require ./planted.js"
    hooks.after_the_first_message()

    contexts = [
        hooks.submit("Actually, that is wrong."),
        hooks.submit("Port the importer", session_id="new"),
        hooks.use_tool("Bash", {"command": "docker compose up"}),
        hooks.use_tool("Bash", {"command": "ls"}),
    ]

    assert not ran.exists(), ran.read_text(encoding="utf-8")
    assert contexts == ["container reached", "container reached", "container reached", ""]
    assert all(_is_dir(sent["NB_CWD"], hooks.project) for sent in hooks.lookups())
