"""Contract tests for the cross-runtime Johnny-Five hook integration."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

import pytest

from tests.fake_commands import path_with_fake_docker


ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = ROOT / "setup" / "hooks"
CODEX_DIR = ROOT / "setup" / "codex"
FIXTURES_DIR = Path(__file__).parent / "fixtures" / "hooks"

HOOK_FILES = (
    "session-start-recall.sh",
    "memory-context-inject.sh",
    "user-prompt-correction.sh",
    "precompact-enforce.sh",
    "tool-failure-tracker.js",
    "memory-discipline-track.js",
    "memory-discipline-enforce.js",
)

RUNTIME_FILES = HOOK_FILES + (
    "memory-context-inject.js",
    "user-prompt-correction.js",
    "lib/j5-runtime.sh",
    "lib/j5-runtime.js",
    "lib/j5-server-tool.py",
)

FIXTURE_REQUIRED_FIELDS: dict[str, set[str]] = {
    "codex-session-start.json": {"session_id", "cwd", "hook_event_name", "source"},
    "codex-user-prompt-submit.json": {
        "session_id",
        "cwd",
        "hook_event_name",
        "prompt",
    },
    "codex-pre-tool-use.json": {
        "session_id",
        "cwd",
        "hook_event_name",
        "tool_name",
        "tool_input",
    },
    "codex-post-tool-use.json": {
        "session_id",
        "cwd",
        "hook_event_name",
        "tool_name",
        "tool_input",
        "tool_response",
    },
    "codex-pre-compact.json": {"session_id", "cwd", "hook_event_name", "trigger"},
    "codex-stop.json": {
        "session_id",
        "cwd",
        "hook_event_name",
        "stop_hook_active",
    },
}

FORBIDDEN_RUNTIME_TEXT = (
    "CLAUDE_PROJECT_DIR",
    "~/.claude/hooks/state",
    "johnny-five-johnny-five-1",
    "MultiEdit",
    "NotebookEdit",
)

DOCUMENTATION_FILES = (
    ROOT / "README.md",
    ROOT / "docs" / "INTEGRATION.md",
    ROOT / "docs" / "AGENT_NOTES.md",
    ROOT / "docs" / "BACKUP_AND_RESTORE.md",
    ROOT / "docs" / "BEST_PRACTICES.md",
    ROOT / "docs" / "CLAUDE_MD_SNIPPETS.md",
    ROOT / "docs" / "AGENTS_MD_SNIPPETS.md",
    ROOT / "setup" / "CLAUDE.md.snippet",
    ROOT / "setup" / "codex" / "AGENTS.md.snippet",
    ROOT / ".claude" / "commands" / "integrate.md",
)

FORBIDDEN_DOCUMENTATION_TEXT = (
    "johnny-five-johnny-five-1",
    "docker attach",
    "--transport stdio",
    "CLAUDE_PROJECT_DIR",
)


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _node_executable() -> str:
    node = shutil.which("node")
    if node is None and os.name == "nt":
        node = str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe")
    assert node is not None
    return node


def _run_node_hook(
    hook_name: str,
    payload: dict[str, Any],
    temp_home: Path,
) -> subprocess.CompletedProcess[str]:
    deployed_hooks = temp_home / "hooks"
    deployed_hooks.mkdir(parents=True, exist_ok=True)
    shutil.copy2(HOOKS_DIR / hook_name, deployed_hooks / hook_name)
    runtime_lib = HOOKS_DIR / "lib"
    if runtime_lib.exists():
        shutil.copytree(runtime_lib, deployed_hooks / "lib", dirs_exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(temp_home)
    env["USERPROFILE"] = str(temp_home)
    return subprocess.run(
        [_node_executable(), str(deployed_hooks / hook_name)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=10,
    )


def _git_bash_path(path: Path) -> str:
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    tail = resolved.as_posix()[len(resolved.drive) :].lstrip("/")
    return f"/{drive}/{tail}"


def _bash_executable() -> str:
    # On Windows, PATH's bash may be WSL's, which cannot run these hooks.
    bash = shutil.which("bash")
    if os.name == "nt":
        git_bash = (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Git"
            / "bin"
            / "bash.exe"
        )
        if git_bash.is_file():
            bash = str(git_bash)
    assert bash is not None
    return bash


def _run_correction_hook(
    payload: dict[str, Any],
    temp_home: Path,
) -> subprocess.CompletedProcess[str]:
    deployed_hooks = temp_home / "hooks"
    shutil.copytree(HOOKS_DIR, deployed_hooks)
    answer = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "synthetic correction search"}}
    return subprocess.run(
        [_bash_executable(), "-c", _git_bash_path(deployed_hooks / "user-prompt-correction.sh")],
        input=json.dumps(payload),
        env=_clean_env({"PATH": path_with_fake_docker(temp_home / "bin"), "J5_TEST_ANSWER": json.dumps(answer)}),
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )


@pytest.mark.parametrize("fixture_name", FIXTURE_REQUIRED_FIELDS)
def test_codex_fixture_uses_official_common_fields(fixture_name: str) -> None:
    payload = _fixture(fixture_name)

    assert FIXTURE_REQUIRED_FIELDS[fixture_name] <= payload.keys()
    assert payload["cwd"] == r"Z:\Personal\w31rd.com"
    assert payload["session_id"]


def test_pre_tool_fixture_uses_codex_apply_patch_shape() -> None:
    payload = _fixture("codex-pre-tool-use.json")

    assert payload["tool_name"] == "apply_patch"
    assert isinstance(payload["tool_input"]["command"], str)


def test_stop_fixture_exercises_first_stop_attempt() -> None:
    payload = _fixture("codex-stop.json")

    assert payload["stop_hook_active"] is False


@pytest.mark.parametrize("runtime_file", RUNTIME_FILES)
def test_runtime_hook_source_is_platform_neutral(runtime_file: str) -> None:
    source = (HOOKS_DIR / runtime_file).read_text(encoding="utf-8")

    found = [value for value in FORBIDDEN_RUNTIME_TEXT if value in source]
    assert found == []


def test_codex_manifest_is_command_only_and_uses_supported_matchers() -> None:
    manifest_path = CODEX_DIR / "hooks.json.enforced.snippet"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    serialized = json.dumps(manifest)

    assert '"type": "prompt"' not in serialized
    hooks = manifest["hooks"]
    assert hooks["SessionStart"][0]["matcher"] == "startup|resume|clear|compact"
    assert hooks["PreToolUse"][0]["matcher"] == "Bash|apply_patch"
    assert hooks["PreCompact"][0]["matcher"] == "manual|auto"
    assert "matcher" not in hooks["PostToolUse"][0]
    assert "matcher" not in hooks["UserPromptSubmit"][0]
    assert "matcher" not in hooks["Stop"][0]

    for event_entries in hooks.values():
        for entry in event_entries:
            for handler in entry["hooks"]:
                assert handler["type"] == "command"
                commands = [handler.get("command", ""), handler.get("commandWindows", "")]
                command_text = " ".join(commands)
                match = re.search(
                    r"(session-start-recall\.sh|memory-context-inject\.sh|"
                    r"user-prompt-correction\.sh|precompact-enforce\.sh|"
                    r"tool-failure-tracker\.js|memory-discipline-track\.js|"
                    r"memory-discipline-enforce\.js)",
                    command_text,
                )
                assert match is not None
                assert (HOOKS_DIR / match.group(1)).is_file()


def test_codex_config_snippet_preserves_proven_transport() -> None:
    snippet = (CODEX_DIR / "config.toml.snippet").read_text(encoding="utf-8")

    assert "command = 'C:\\Program Files\\nodejs\\node.exe'" in snippet
    assert "supergateway@3.4.3" in snippet
    assert "http://127.0.0.1:8787/sse/" in snippet
    assert "enabled = true" in snippet
    assert "required = true" in snippet


@pytest.mark.parametrize("document", DOCUMENTATION_FILES, ids=lambda path: path.name)
def test_integration_documentation_rejects_unsafe_or_stale_guidance(document: Path) -> None:
    text = document.read_text(encoding="utf-8")

    found = [value for value in FORBIDDEN_DOCUMENTATION_TEXT if value in text]
    assert found == []
    for line in text.splitlines():
        assert not ("Codex" in line and ".mcp.json" in line)


@pytest.mark.parametrize("document", DOCUMENTATION_FILES, ids=lambda path: path.name)
def test_integration_documentation_local_links_resolve(document: Path) -> None:
    text = document.read_text(encoding="utf-8")
    links = re.findall(r"!?\[[^\]]*\]\(([^)]+)\)", text)

    for link in links:
        target = link.split("#", 1)[0].strip().strip("<>")
        if not target or "://" in target or target.startswith("mailto:"):
            continue
        assert (document.parent / target).resolve().exists(), f"broken link in {document}: {link}"


# A hook copied without the runtime library it loads exits 0 and prints nothing,
# so an install that follows such steps fails silently (issue #62).

_HOOK_COPY = re.compile(
    r"^\s*cp\s+(?P<sources>setup/hooks/\S+(?:\s+setup/hooks/\S+)*)\s+(?P<dest>~/\.claude/hooks\S*)\s*$",
    re.MULTILINE,
)


def _files_a_document_installs(text: str) -> set[str]:
    """Paths under the hooks directory that the document's `cp` lines create."""
    installed: set[str] = set()
    for match in _HOOK_COPY.finditer(text):
        folder = match["dest"].removeprefix("~/.claude/hooks").strip("/")
        for source in match["sources"].split():
            installed.add("/".join(part for part in (folder, Path(source).name) if part))
    return installed


def _files_a_hook_loads(hook: Path) -> set[str]:
    """The files a hook loads from the folder it is installed in, and what those load in turn."""
    text = hook.read_text(encoding="utf-8")
    loaded = set(re.findall(r'source "\$SCRIPT_DIR/(lib/[\w.-]+)"', text))
    loaded |= {f"{name}.js" for name in re.findall(r"require\('\./(lib/[\w-]+)'\)", text)}
    if 'exec node "${0%.sh}.js"' in text:
        script = hook.with_suffix(".js")
        loaded |= {script.name} | _files_a_hook_loads(script)
    for library in [name for name in loaded if name.startswith("lib/")]:
        if "j5-server-tool.py" in (HOOKS_DIR / library).read_text(encoding="utf-8"):
            loaded.add("lib/j5-server-tool.py")
    return loaded


@pytest.mark.parametrize("hook_name", HOOK_FILES)
def test_every_hook_loads_a_runtime_library_that_exists(hook_name: str) -> None:
    loaded = _files_a_hook_loads(HOOKS_DIR / hook_name)

    assert loaded
    for name in loaded:
        assert (HOOKS_DIR / name).is_file()


def test_the_manual_install_steps_are_read_as_installing_hooks() -> None:
    installed = _files_a_document_installs((ROOT / "docs" / "INTEGRATION.md").read_text(encoding="utf-8"))

    assert set(HOOK_FILES) <= installed


@pytest.mark.parametrize("document", DOCUMENTATION_FILES, ids=lambda path: path.name)
def test_documented_hook_install_copies_what_the_hooks_load(document: Path) -> None:
    installed = _files_a_document_installs(document.read_text(encoding="utf-8"))

    for hook_name in sorted(installed & set(HOOK_FILES)):
        missing = _files_a_hook_loads(HOOKS_DIR / hook_name) - installed
        assert not missing, f"{document.name} installs {hook_name} without {sorted(missing)}"


def test_stop_hook_emits_valid_block_json(tmp_path: Path) -> None:
    payload = _fixture("codex-stop.json")
    state_dir = tmp_path / "hooks" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "memory-discipline-codex-session-001.json").write_text(
        json.dumps({"edits": 3, "stores": 0, "searches": 0}),
        encoding="utf-8",
    )

    result = _run_node_hook("memory-discipline-enforce.js", payload, tmp_path)

    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["decision"] == "block"
    assert output["reason"]


@pytest.mark.parametrize(
    ("memory_tool", "blocks"),
    [
        ("mcp__johnny-five__memory_store", False),
        ("mcp__johnny_five__memory_store", False),
        ("mcp__johnny-five__memory_update", False),
        ("mcp__johnny_five__memory_update", False),
        ("mcp__johnny-five__memory_search", True),
    ],
)
def test_memory_write_after_three_edits_lets_the_turn_end(
    tmp_path: Path, memory_tool: str, blocks: bool
) -> None:
    """Issue #54: updating an existing lesson is a memory write, like storing one.

    The guidance is "search before storing; update instead of duplicating", so
    a turn that ends with memory_update must not be blocked. A search alone is
    not a write and still leaves the block in place.
    """
    edit_payload = _fixture("codex-post-tool-use.json")
    for _ in range(3):
        result = _run_node_hook("memory-discipline-track.js", edit_payload, tmp_path)
        assert result.returncode == 0

    memory_payload = edit_payload | {
        "tool_name": memory_tool,
        "tool_input": {"memory_id": "01EXAMPLE", "content": "lesson text"},
    }
    result = _run_node_hook("memory-discipline-track.js", memory_payload, tmp_path)
    assert result.returncode == 0

    result = _run_node_hook("memory-discipline-enforce.js", _fixture("codex-stop.json"), tmp_path)

    assert result.returncode == 0
    if blocks:
        assert json.loads(result.stdout)["decision"] == "block"
    else:
        assert result.stdout == ""


def test_stop_hook_active_does_not_create_continuation_loop(tmp_path: Path) -> None:
    payload = _fixture("codex-stop.json") | {"stop_hook_active": True}

    result = _run_node_hook("memory-discipline-enforce.js", payload, tmp_path)

    assert result.returncode == 0
    assert result.stdout == ""


def _discipline_state_file(temp_home: Path) -> Path:
    return temp_home / "hooks" / "state" / "memory-discipline-codex-session-001.json"


def _stop(temp_home: Path, *, reentry: bool = False) -> subprocess.CompletedProcess[str]:
    payload = _fixture("codex-stop.json") | {"stop_hook_active": reentry}
    result = _run_node_hook("memory-discipline-enforce.js", payload, temp_home)
    assert result.returncode == 0
    return result


@pytest.mark.parametrize("reentry", [False, True], ids=["bypass-on-first-stop", "bypass-after-block"])
def test_allowed_stop_starts_the_next_turn_from_zero(tmp_path: Path, reentry: bool) -> None:
    """Issue #58: a stop the hook allows ends the turn, so the next turn starts from zero.

    The one-shot bypass used to clear only its flag, and the stop that answers a
    block (stop_hook_active) left the state untouched, so the flag was consumed a
    turn late. Either way the heavy turn's edit count and its correction carried
    on, and later turns that edited nothing were blocked again.
    """
    state_file = _discipline_state_file(tmp_path)
    state_file.parent.mkdir(parents=True)
    # The turn opened on a correction (as user-prompt-correction.sh records one), then edited heavily.
    state_file.write_text(
        json.dumps({"correction_seen": True, "searches_at_correction": 0}), encoding="utf-8"
    )
    for _ in range(3):
        result = _run_node_hook("memory-discipline-track.js", _fixture("codex-post-tool-use.json"), tmp_path)
        assert result.returncode == 0

    if reentry:
        assert json.loads(_stop(tmp_path).stdout)["decision"] == "block"

    state = json.loads(state_file.read_text(encoding="utf-8"))
    state_file.write_text(json.dumps(state | {"stop_overrides": True}), encoding="utf-8")

    assert _stop(tmp_path, reentry=reentry).stdout == ""

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert set(state) == {"edits", "stores", "searches", "turnStart"}
    assert (state["edits"], state["stores"], state["searches"]) == (0, 0, 0)

    # Two later turns that edit nothing. The second is the one a flag consumed a
    # turn late used to block, because the consumption reset nothing.
    for _ in range(2):
        assert _stop(tmp_path).stdout == ""


def test_stop_answering_a_block_keeps_the_session_disable(tmp_path: Path) -> None:
    state_file = _discipline_state_file(tmp_path)
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps({"disabled": True, "edits": 5, "stores": 0}), encoding="utf-8")

    assert _stop(tmp_path, reentry=True).stdout == ""

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["disabled"] is True
    assert state["edits"] == 0


def test_correction_hook_matches_codex_correction_prompt(tmp_path: Path) -> None:
    payload = _fixture("codex-user-prompt-submit.json") | {
        "prompt": "Actually, use the canonical Johnny-Five container."
    }

    result = _run_correction_hook(payload, tmp_path)

    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["hookSpecificOutput"] == {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": "synthetic correction search",
    }
    state = json.loads(
        (
            tmp_path
            / "hooks"
            / "state"
            / "memory-discipline-codex-session-001.json"
        ).read_text(encoding="utf-8")
    )
    assert state["correction_seen"] is True


# ---------------------------------------------------------------------------
# First-message lookup (issue #65). The prompt hook looks up memories with the
# text of a session's first message, once. Here the whole hook runs, with the
# Python it pipes to `docker exec`, which a stand-in runs on the host against a
# stand-in for the engine that records each search.
# ---------------------------------------------------------------------------

_FAKE_ENGINE = '''
import json, os

async def tool_memory_search(**kwargs):
    with open(os.environ["J5_TEST_SEARCHES"], "a", encoding="utf-8") as log:
        log.write(json.dumps({"kwargs": kwargs}) + "\\n")
    return {"results": json.loads(os.environ["J5_TEST_ROWS"])}
'''

_FIRST_MESSAGE_ROWS: list[dict[str, Any]] = [
    {"id": "m1", "type": "lesson", "tags": [], "content": "MATCHINGLESSON",
     "semantic_score": 0.7, "lexical_score": 0.5, "score": 0.4, "created_at": "2026-12-01T00:00:00+00:00"},
]


class _PromptHook:
    """The prompt hook deployed into a temporary home, with every search it makes recorded."""

    def __init__(self, tmp_path: Path) -> None:
        self.hooks = tmp_path / "hooks"
        shutil.copytree(HOOKS_DIR, self.hooks)
        self.path = path_with_fake_docker(tmp_path / "bin")
        self.engine = tmp_path / "engine"
        (self.engine / "claude_memory" / "mcp").mkdir(parents=True)
        (self.engine / "claude_memory" / "__init__.py").write_text("", encoding="utf-8")
        (self.engine / "claude_memory" / "mcp" / "__init__.py").write_text("", encoding="utf-8")
        (self.engine / "claude_memory" / "mcp" / "tools.py").write_text(_FAKE_ENGINE, encoding="utf-8")
        self.log = tmp_path / "searches.jsonl"
        self.cwd = tmp_path / "project"
        self.cwd.mkdir()

    def submit(self, prompt: str, session_id: str | None = "session-65") -> str:
        """Run the hook on one message; return the context it adds, or '' when it adds none."""
        payload: dict[str, Any] = {"cwd": str(self.cwd), "hook_event_name": "UserPromptSubmit", "prompt": prompt}
        if session_id is not None:
            payload["session_id"] = session_id
        result = subprocess.run(
            [_bash_executable(), "-c", _git_bash_path(self.hooks / "user-prompt-correction.sh")],
            input=json.dumps(payload),
            cwd=self.cwd,
            env=_clean_env(
                {
                    "PATH": self.path,
                    "J5_TEST_ENGINE": str(self.engine),
                    "J5_TEST_SEARCHES": str(self.log),
                    "J5_TEST_ROWS": json.dumps(_FIRST_MESSAGE_ROWS),
                    # The stand-in project is not a repository; without the
                    # ceiling git would find the one this test suite lives in.
                    "GIT_CEILING_DIRECTORIES": str(self.cwd.parent),
                }
            ),
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr
        if not result.stdout:
            return ""
        return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

    def searches(self) -> list[dict[str, Any]]:
        if not self.log.is_file():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


_FIRST_MESSAGE_HEADER = "# Memories matching this session's first message"


def test_first_message_is_looked_up_with_the_users_own_words(tmp_path: Path) -> None:
    hook = _PromptHook(tmp_path)

    # Several lines, behind a block of context the client put in front of them.
    context = hook.submit(
        "<system-reminder>\nINJECTED CONTEXT, not the user's words\n</system-reminder>\n"
        "Port the importer\nto the <b>new</b> schema"
    )

    assert context.startswith(f"{_FIRST_MESSAGE_HEADER}\n- [lesson, 2026-12-01] MATCHINGLESSON\n")
    [search] = hook.searches()
    assert search["kwargs"]["query"] == "Port the importer to the new schema"
    assert Path(search["kwargs"]["project_dir"]).resolve() == hook.cwd.resolve()


def test_later_messages_are_not_looked_up(tmp_path: Path) -> None:
    hook = _PromptHook(tmp_path)
    assert hook.submit("Port the importer to the new schema").startswith(_FIRST_MESSAGE_HEADER)

    assert hook.submit("Now add a test for the empty file case") == ""
    assert len(hook.searches()) == 1

    # A correction later in the session still gets the correction search, as before.
    assert hook.submit("Actually, that is the wrong importer.").startswith("# Correction-signal auto-search")
    assert len(hook.searches()) == 2


def test_a_message_without_words_is_not_the_first_message(tmp_path: Path) -> None:
    hook = _PromptHook(tmp_path)

    assert hook.submit("") == ""
    assert hook.submit("  \n\t ") == ""
    assert hook.searches() == []

    assert hook.submit("Port the importer to the new schema").startswith(_FIRST_MESSAGE_HEADER)


def test_without_a_session_id_there_is_no_first_message(tmp_path: Path) -> None:
    """Nothing tells one message of an unnamed session from the next, so none is looked up."""
    hook = _PromptHook(tmp_path)

    assert hook.submit("Port the importer to the new schema", session_id=None) == ""
    assert hook.searches() == []


def test_a_scheduled_task_prompt_is_not_looked_up(tmp_path: Path) -> None:
    """A routine's standing prompt is the same on every run: the lookup would add ten
    seconds to each run to return the same rows, and count them as read each time."""
    hook = _PromptHook(tmp_path)

    assert hook.submit(
        "<system-reminder>\nINJECTED CONTEXT\n</system-reminder>\n"
        '<scheduled-task name="nightly-triage">\nTriage the open issues and label them.\n</scheduled-task>'
    ) == ""
    # Nor does anything that follows in that session count as its first message.
    assert hook.submit("Triage the open issues and label them.") == ""
    assert hook.searches() == []


def test_a_first_message_that_reads_like_a_correction_gets_one_lookup(tmp_path: Path) -> None:
    hook = _PromptHook(tmp_path)

    context = hook.submit("Actually, port the importer to the new schema.")

    assert context.startswith(_FIRST_MESSAGE_HEADER)
    assert len(hook.searches()) == 1
    state = json.loads((hook.hooks / "state" / "memory-discipline-session-65.json").read_text(encoding="utf-8"))
    assert state["correction_seen"] is True


# ---------------------------------------------------------------------------
# Project scope resolution (issue #38). The server matches project_dir by exact
# path, so every checkout of a repository must resolve to its main checkout.
# The shell hooks and the Node hooks each have the rule in their own language,
# and both are held to the same cases.
# ---------------------------------------------------------------------------


_SCOPE_OVERRIDES = ("J5_PROJECT_DIR", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The test process environment minus anything that would override scope."""
    env = {key: value for key, value in os.environ.items() if key not in _SCOPE_OVERRIDES}
    return env | (extra or {})


def _git(repo: Path, *args: str, env: dict[str, str]) -> None:
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def _isolated_git_env(tmp_path: Path) -> dict[str, str]:
    """A git environment cut off from the machine's config (signing, hooksPath)."""
    empty_config = tmp_path / "gitconfig"
    empty_config.write_text("", encoding="utf-8")
    return _clean_env({"GIT_CONFIG_GLOBAL": str(empty_config), "GIT_CONFIG_NOSYSTEM": "1"})


def _git_as_test_user(repo: Path, *args: str, env: dict[str, str]) -> None:
    _git(repo, "-c", "user.name=j5-test", "-c", "user.email=j5-test@example.invalid", *args, env=env)


def _commit(repo: Path, subject: str, env: dict[str, str]) -> None:
    _git_as_test_user(repo, "commit", "-q", "--allow-empty", "-m", subject, env=env)


@pytest.fixture()
def repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A main checkout plus a linked worktree on branch ``topic``."""
    env = _isolated_git_env(tmp_path)

    main = tmp_path / "main"
    (main / "sub").mkdir(parents=True)
    _git(main, "init", "-q", "-b", "main", env=env)
    _commit(main, "init", env)
    worktree = tmp_path / "worktrees" / "brave-turing-1a2b3c"
    _git(main, "worktree", "add", "-q", "-b", "topic", str(worktree), env=env)
    return main, worktree


def _is_dir(reported: str, expected: Path) -> bool:
    return bool(reported) and Path(reported).resolve() == expected.resolve()


def _run_runtime(
    script: str,
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Source the shared runtime and run a snippet against it."""
    lib = _git_bash_path(HOOKS_DIR / "lib" / "j5-runtime.sh")
    return subprocess.run(
        [_bash_executable(), "-c", f'source "{lib}"\n{script}', "j5-test", *args],
        cwd=cwd,
        env=_clean_env(env),
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def _run_node_runtime(
    script: str,
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Load the Node runtime as `j5` and run a snippet against it; `args` holds the arguments."""
    lib = json.dumps((HOOKS_DIR / "lib" / "j5-runtime.js").as_posix())
    return subprocess.run(
        [_node_executable(), "-e", f"const j5 = require({lib}); const args = process.argv.slice(1);\n{script}", *args],
        cwd=cwd,
        env=_clean_env(env),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )


def _resolve_project(
    payload_cwd: str,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> str:
    """The project both runtimes resolve to, after checking that it is the same one."""
    shell = _run_runtime('j5_project_cwd "$1"', payload_cwd, cwd=cwd, env=env)
    node = _run_node_runtime("process.stdout.write(j5.projectDir(args[0]));", payload_cwd, cwd=cwd, env=env)
    assert (shell.returncode, node.returncode) == (0, 0), shell.stderr + node.stderr
    assert node.stdout == shell.stdout
    return node.stdout


def test_project_dir_of_main_checkout_is_unchanged(repo_with_worktree: tuple[Path, Path]) -> None:
    main, _ = repo_with_worktree

    assert _is_dir(_resolve_project(str(main), cwd=main), main)


def test_project_dir_of_worktree_is_its_main_checkout(repo_with_worktree: tuple[Path, Path]) -> None:
    main, worktree = repo_with_worktree

    assert _is_dir(_resolve_project(str(worktree), cwd=worktree), main)


def test_project_dir_of_subdirectory_is_its_main_checkout(repo_with_worktree: tuple[Path, Path]) -> None:
    main, _ = repo_with_worktree

    assert _is_dir(_resolve_project(str(main / "sub"), cwd=main), main)


def test_project_dir_override_wins(repo_with_worktree: tuple[Path, Path]) -> None:
    _, worktree = repo_with_worktree

    reported = _resolve_project(
        str(worktree), cwd=worktree, env={"J5_PROJECT_DIR": "Z:/Personal/override"}
    )

    assert reported == "Z:/Personal/override"


def test_project_dir_outside_git_falls_back_to_the_directory(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    # The ceiling stops git from finding a repository above the temp dir.
    reported = _resolve_project(
        str(plain), cwd=plain, env={"GIT_CEILING_DIRECTORIES": str(tmp_path)}
    )

    assert reported == str(plain)


def test_missing_payload_cwd_falls_back_to_the_hook_directory(
    repo_with_worktree: tuple[Path, Path],
) -> None:
    main, worktree = repo_with_worktree

    for payload_cwd in ("", str(worktree / "deleted-since")):
        assert _is_dir(_resolve_project(payload_cwd, cwd=worktree), main)


def test_project_dir_ignores_an_inherited_git_dir(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    main, worktree = repo_with_worktree
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], env=_clean_env(), check=True, capture_output=True)

    reported = _resolve_project(
        str(worktree), cwd=worktree, env={"GIT_DIR": str(other / ".git")}
    )

    assert _is_dir(reported, main)


# ---------------------------------------------------------------------------
# Hooks end to end with the Codex payload shape. A stub `docker` reports the
# running containers and echoes the scope the hook would send to Johnny-Five:
# only what `docker exec -e` forwards, since nothing else reaches the container.
# ---------------------------------------------------------------------------

_SCOPE_KEYS = (
    "NB_CWD",
    "NB_SESSION_CWD",
    "NB_SESSION_ROOT",
    "NB_BRANCH",
    "NB_SID",
    "NB_BRANCH_CONTEXT",
)

_DOCKER_SCOPE_STUB = r'''
docker() {
    if [ "$1" = "ps" ]; then
        printf '%s\n' $J5_TEST_CONTAINERS
        return 0
    fi
    if [ "$1" = "exec" ]; then
        cat >/dev/null
        local forwarded=""
        while [ $# -gt 0 ]; do
            if [ "$1" = "-e" ]; then
                forwarded="$forwarded $2"
                shift
            fi
            shift
        done
        python -c '
import json, os, sys
forwarded = sys.argv[2].split()
scope = {key: os.environ.get(key, "") if key in forwarded else "" for key in sys.argv[3:]}
print(json.dumps({"hookSpecificOutput": {"hookEventName": sys.argv[1], "additionalContext": json.dumps(scope)}}), end="")
' "$J5_TEST_EVENT" "$forwarded" NB_CWD NB_SESSION_CWD NB_SESSION_ROOT NB_BRANCH NB_SID NB_BRANCH_CONTEXT
        return 0
    fi
    return 1
}
export -f docker
"$1"
'''


def _run_hook_for_scope(
    hook_name: str,
    fixture_name: str,
    session_cwd: Path,
    tmp_path: Path,
    env: dict[str, str] | None = None,
) -> dict[str, str]:
    deployed_hooks = tmp_path / "home" / "hooks"
    deployed_hooks.mkdir(parents=True, exist_ok=True)
    shutil.copy2(HOOKS_DIR / hook_name, deployed_hooks)
    shutil.copytree(HOOKS_DIR / "lib", deployed_hooks / "lib", dirs_exist_ok=True)
    payload = _fixture(fixture_name) | {"cwd": str(session_cwd)}

    result = subprocess.run(
        [_bash_executable(), "-c", _DOCKER_SCOPE_STUB, "j5-test", _git_bash_path(deployed_hooks / hook_name)],
        input=json.dumps(payload),
        cwd=session_cwd,
        env=_clean_env(
            {
                "J5_TEST_CONTAINERS": "johnny-five johnny-five-dashboard",
                "J5_TEST_EVENT": payload["hook_event_name"],
            }
            | (env or {})
        ),
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    scope: dict[str, str] = json.loads(output["hookSpecificOutput"]["additionalContext"])
    assert set(scope) == set(_SCOPE_KEYS)
    return scope


def test_session_start_in_worktree_recalls_main_checkout_scope(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    main, worktree = repo_with_worktree

    scope = _run_hook_for_scope(
        "session-start-recall.sh", "codex-session-start.json", worktree, tmp_path
    )

    assert _is_dir(scope["NB_CWD"], main)
    assert _is_dir(scope["NB_SESSION_ROOT"], worktree)


def test_session_start_in_main_checkout_names_no_other_checkout(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    main, _ = repo_with_worktree

    scope = _run_hook_for_scope(
        "session-start-recall.sh", "codex-session-start.json", main, tmp_path
    )

    assert _is_dir(scope["NB_CWD"], main)
    assert scope["NB_SESSION_ROOT"] == ""


def test_session_start_does_not_call_an_overridden_clone_a_worktree(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    # A separate clone is its own main checkout; the override points it at a
    # shared scope, but that does not make it a worktree.
    main, _ = repo_with_worktree

    scope = _run_hook_for_scope(
        "session-start-recall.sh",
        "codex-session-start.json",
        main,
        tmp_path,
        env={"J5_PROJECT_DIR": "Z:/Personal/override"},
    )

    assert scope["NB_CWD"] == "Z:/Personal/override"
    assert scope["NB_SESSION_ROOT"] == ""


# Recall query fallback (issue #60). With no session-state to go on, the hook
# describes the work from the checkout's topic branch: its name and the subjects
# of its last few commits. The default branch and a detached HEAD say nothing
# about the work, so they send no text.


def _topic_branch_context(checkout: Path, env: dict[str, str] | None = None) -> str:
    result = _run_runtime('j5_topic_branch_context "$1"', str(checkout), cwd=checkout, env=env)
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_session_start_on_a_topic_branch_sends_branch_and_commit_subjects(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    _, worktree = repo_with_worktree
    env = _isolated_git_env(tmp_path)
    for subject in ("first change", "second change", "third change"):
        _commit(worktree, subject, env)

    scope = _run_hook_for_scope(
        "session-start-recall.sh", "codex-session-start.json", worktree, tmp_path
    )

    # Newest first, three at most: the fourth-newest subject, "init", is left out.
    assert scope["NB_BRANCH_CONTEXT"] == "topic third change second change first change"


def test_session_start_on_the_default_branch_sends_no_branch_context(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    main, _ = repo_with_worktree

    scope = _run_hook_for_scope(
        "session-start-recall.sh", "codex-session-start.json", main, tmp_path
    )

    assert scope["NB_BRANCH_CONTEXT"] == ""


def test_topic_branch_without_commits_of_its_own_still_names_the_branch(
    repo_with_worktree: tuple[Path, Path],
) -> None:
    _, worktree = repo_with_worktree

    assert _topic_branch_context(worktree) == "topic init"


def test_topic_branch_context_leaves_out_merge_commits(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    main, worktree = repo_with_worktree
    env = _isolated_git_env(tmp_path)
    _commit(worktree, "topic work", env)
    _commit(main, "mainline work", env)
    _git_as_test_user(
        worktree, "merge", "-q", "--no-ff", "-m", "Merge branch main into topic", "main", env=env
    )

    context = _topic_branch_context(worktree)

    assert "Merge branch" not in context
    assert "topic work" in context
    assert "mainline work" in context


def test_detached_head_has_no_topic_branch_context(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    _, worktree = repo_with_worktree
    _git(worktree, "checkout", "-q", "--detach", env=_isolated_git_env(tmp_path))

    assert _topic_branch_context(worktree) == ""


def test_default_branch_under_another_name_is_read_from_origin_head(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    main, _ = repo_with_worktree
    env = _isolated_git_env(tmp_path)
    _git(main, "branch", "-m", "trunk", env=env)

    # Nothing says "trunk" is the default branch, so it reads as a topic branch.
    assert _topic_branch_context(main) == "trunk init"

    _git(main, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk", env=env)

    assert _topic_branch_context(main) == ""


def test_outside_a_repository_there_is_no_topic_branch_context(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    assert _topic_branch_context(plain, env={"GIT_CEILING_DIRECTORIES": str(tmp_path)}) == ""


def test_precompact_scopes_to_main_checkout_but_records_the_worktree(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    main, worktree = repo_with_worktree

    scope = _run_hook_for_scope(
        "precompact-enforce.sh", "codex-pre-compact.json", worktree, tmp_path
    )

    assert _is_dir(scope["NB_CWD"], main)
    assert _is_dir(scope["NB_SESSION_CWD"], worktree)
    assert scope["NB_BRANCH"] == "topic"
    assert scope["NB_SID"] == _fixture("codex-pre-compact.json")["session_id"]


def test_hooks_honor_the_project_override(
    repo_with_worktree: tuple[Path, Path], tmp_path: Path
) -> None:
    _, worktree = repo_with_worktree

    scope = _run_hook_for_scope(
        "precompact-enforce.sh",
        "codex-pre-compact.json",
        worktree,
        tmp_path,
        env={"J5_PROJECT_DIR": "Z:/Personal/override"},
    )

    assert scope["NB_CWD"] == "Z:/Personal/override"
    assert scope["NB_BRANCH"] == "topic"


# ---------------------------------------------------------------------------
# Canonical-container check (issue #35). A second memory server is the hazard;
# the dashboard sibling from docker-compose.yml is not.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("containers", "expected"),
    [
        ("johnny-five", "ATTACH"),
        ("johnny-five johnny-five-dashboard", "ATTACH"),
        ("redis johnny-five ravendb", "ATTACH"),
        (
            "johnny-five johnny-five-johnny-five-1",
            "REFUSE:multiple Johnny-Five-like containers are running "
            "(johnny-five johnny-five-johnny-five-1); refusing to attach",
        ),
        (
            "johnny-five johnny-five-dashboard johnny_five_orphan",
            "REFUSE:multiple Johnny-Five-like containers are running "
            "(johnny-five johnny_five_orphan); refusing to attach",
        ),
        (
            "johnny-five-johnny-five-1",
            "REFUSE:a non-canonical Johnny-Five-like container is running "
            "(johnny-five-johnny-five-1); refusing to attach",
        ),
        ("johnny-five-dashboard", "REFUSE:canonical johnny-five container is not running"),
        ("", "REFUSE:canonical johnny-five container is not running"),
    ],
)
def test_canonical_container_check(containers: str, expected: str, tmp_path: Path) -> None:
    script = (
        "docker() { printf '%s\\n' $J5_TEST_CONTAINERS; }\n"
        "if j5_require_canonical_container; then printf ATTACH; "
        'else printf "REFUSE:%s" "$J5_CONTAINER_DIAGNOSTIC"; fi'
    )

    result = _run_runtime(script, cwd=tmp_path, env={"J5_TEST_CONTAINERS": containers})
    node = _run_node_runtime(
        "const problem = j5.containerProblem(); process.stdout.write(problem ? `REFUSE:${problem}` : 'ATTACH');",
        cwd=tmp_path,
        env={"J5_TEST_CONTAINERS": containers, "PATH": path_with_fake_docker(tmp_path / "bin")},
    )

    assert result.stdout == expected
    assert node.stdout == expected


def test_known_siblings_match_the_compose_services() -> None:
    from tests.test_install_codex import _load_installer_module

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    services = set(re.findall(r"^\s*container_name:\s*(\S+)\s*$", compose, re.MULTILINE))
    runtime = (HOOKS_DIR / "lib" / "j5-runtime.sh").read_text(encoding="utf-8")
    runtime_match = re.search(r'^J5_KNOWN_SIBLINGS="([^"]*)"$', runtime, re.MULTILINE)
    assert runtime_match is not None
    runtime_siblings = set(runtime_match.group(1).split("|"))
    node_runtime = (HOOKS_DIR / "lib" / "j5-runtime.js").read_text(encoding="utf-8")
    node_match = re.search(r"^const KNOWN_SIBLINGS = \[([^\]]*)\];$", node_runtime, re.MULTILINE)
    assert node_match is not None
    node_siblings = set(re.findall(r"'([^']+)'", node_match.group(1)))
    installer_siblings = set(_load_installer_module().J5_KNOWN_SIBLINGS)

    assert "johnny-five" in services
    assert services - {"johnny-five"} == runtime_siblings == node_siblings == installer_siblings


# ---------------------------------------------------------------------------
# Helper isolation (issue #69). The shell hooks call small Python helpers, and
# they run inside the session's project. `python -c` puts the current folder
# first on the import path, so a file there named like a standard module would
# be imported in place of the real one, and run.
# ---------------------------------------------------------------------------

_STAND_IN_MODULE = "open(__file__ + '.ran', 'w').close()\nraise ImportError('planted module')\n"

_CONTAINER_REACHED = '{"hookSpecificOutput":{"hookEventName":"Stub","additionalContext":"container reached"}}'


class _HooksInAPlantedProject:
    """The hooks deployed to a temporary home, run inside a project that plants `json.py`.

    What a project could plant against the Node hooks is in test_hot_path_hooks.py.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.hooks = tmp_path / "home" / "hooks"
        shutil.copytree(HOOKS_DIR, self.hooks)
        self.path = path_with_fake_docker(tmp_path / "bin")
        self.project = tmp_path / "project"
        self.project.mkdir()
        (self.project / "json.py").write_text(_STAND_IN_MODULE, encoding="utf-8")

    def planted_module_ran(self) -> bool:
        return (self.project / "json.py.ran").exists()

    def run(self, hook_name: str, payload: dict[str, Any], containers: str = "johnny-five") -> str:
        result = subprocess.run(
            [_bash_executable(), "-c", _git_bash_path(self.hooks / hook_name)],
            input=json.dumps(payload | {"cwd": str(self.project)}),
            cwd=self.project,
            env=_clean_env({
                "PATH": self.path,
                "J5_TEST_CONTAINERS": containers,
                "J5_TEST_ANSWER": _CONTAINER_REACHED,
                "GIT_CEILING_DIRECTORIES": str(self.project.parent),
            }),
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout


def _context(stdout: str) -> str:
    return json.loads(stdout)["hookSpecificOutput"]["additionalContext"]


def test_session_start_does_not_import_modules_from_the_project(tmp_path: Path) -> None:
    hooks = _HooksInAPlantedProject(tmp_path)

    stdout = hooks.run("session-start-recall.sh", {"session_id": "s-69", "hook_event_name": "SessionStart", "source": "startup"})

    assert not hooks.planted_module_ran()
    assert _context(stdout) == "container reached"


def test_a_hook_reporting_a_missing_container_does_not_import_modules_from_the_project(tmp_path: Path) -> None:
    hooks = _HooksInAPlantedProject(tmp_path)

    stdout = hooks.run(
        "session-start-recall.sh",
        {"session_id": "s-69", "hook_event_name": "SessionStart", "source": "startup"},
        containers="",
    )

    assert not hooks.planted_module_ran()
    assert "canonical johnny-five container is not running" in _context(stdout)


def test_the_correction_hook_does_not_import_modules_from_the_project(tmp_path: Path) -> None:
    hooks = _HooksInAPlantedProject(tmp_path)

    stdout = hooks.run(
        "user-prompt-correction.sh",
        {"session_id": "s-69", "hook_event_name": "UserPromptSubmit", "prompt": "Actually, that is wrong."},
    )

    assert not hooks.planted_module_ran()
    assert _context(stdout) == "container reached"
    state = json.loads((hooks.hooks / "state" / "memory-discipline-s-69.json").read_text(encoding="utf-8"))
    assert state["correction_seen"] is True


def test_the_pre_tool_hook_does_not_import_modules_from_the_project(tmp_path: Path) -> None:
    hooks = _HooksInAPlantedProject(tmp_path)
    payload = {
        "session_id": "s-69",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "docker compose up -d"},
    }

    first = hooks.run("memory-context-inject.sh", payload)
    # The same trigger again within its cache window is skipped. That only
    # happens when the helper that reads the cache worked.
    second = hooks.run("memory-context-inject.sh", payload)

    assert not hooks.planted_module_ran()
    assert _context(first) == "container reached"
    assert second == ""


def test_precompact_does_not_import_modules_from_the_project(tmp_path: Path) -> None:
    hooks = _HooksInAPlantedProject(tmp_path)

    stdout = hooks.run("precompact-enforce.sh", {"session_id": "s-69", "hook_event_name": "PreCompact", "trigger": "manual"})

    assert not hooks.planted_module_ran()
    assert _context(stdout) == "container reached"


@pytest.mark.parametrize(
    "python_settings",
    [
        {},
        {"PYTHONUTF8": "1"},
        {"PYTHONUTF8": "0", "PYTHONIOENCODING": "latin-1"},
        {"PYTHONIOENCODING": "ascii"},
    ],
    ids=["neither-set", "utf8-mode", "utf8-mode-off-latin-1", "ascii"],
)
def test_payload_fields_keep_non_ascii_text_whatever_the_python_settings(
    tmp_path: Path, python_settings: dict[str, str]
) -> None:
    """The helper ignores the PYTHON* variables now, so it must not depend on them to read UTF-8."""
    prompt = "Ça marche “déjà” — 日本語 ✓"
    folder = "/proyectos/señal-東京"
    # Start from an environment with neither variable, so "neither-set" means
    # that even when the machine running the tests has one of them.
    env = {key: value for key, value in _clean_env().items() if key not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    result = subprocess.run(
        [
            _bash_executable(),
            "-c",
            f'source "{_git_bash_path(HOOKS_DIR / "lib" / "j5-runtime.sh")}"\nj5_load_payload\nj5_payload_fields prompt cwd session_id',
        ],
        input=json.dumps({"prompt": prompt, "cwd": folder, "session_id": "s-69"}, ensure_ascii=False).encode("utf-8"),
        cwd=tmp_path,
        env=env | python_settings,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert result.stdout.decode("utf-8").rstrip("\r\n") == f"{prompt}\x1f{folder}\x1fs-69"


@pytest.mark.parametrize("script", sorted(HOOKS_DIR.rglob("*.sh")), ids=lambda path: path.name)
def test_every_host_side_python_helper_runs_isolated(script: Path) -> None:
    """A helper added later must not bring the exposure back."""
    for number, line in enumerate(script.read_text(encoding="utf-8").splitlines(), start=1):
        if "docker exec" in line or line.lstrip().startswith("#"):
            continue  # runs in the container's own folder, or is not code
        for call in re.finditer(r"\bpython3?\b([^|;&]*?)\s-c\b", line):
            assert "-I" in call.group(1).split(), f"{script.name}:{number} starts python -c without -I"


# ---------------------------------------------------------------------------
# Hooks ask the running memory server (issue #68). End to end: the hook sends
# the shared prelude and its own script to `docker exec`, which a stand-in runs
# on the host against a stand-in engine. A stand-in server answers on loopback.
# ---------------------------------------------------------------------------

_SLOW_ENGINE = '''
import json, os

async def tool_memory_search(**kwargs):
    with open(os.environ["J5_TEST_IN_PROCESS_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(kwargs) + "\\n")
    return {"results": [{"id": "e1", "type": "lesson", "tags": [], "content": "FROM THE IN-PROCESS TOOL", "score": 0.9, "lexical_score": 0.5}]}
'''

def _run_correction_lookup(
    tmp_path: Path, server_url: str, *, first_message: bool = False, server_tool: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """Run the prompt hook end to end; return what it printed and the in-process tool calls.

    The message reads like a correction. As a session's first message it gets
    the first-message lookup; as a later one, the correction lookup.
    """
    hooks = tmp_path / "home" / "hooks"
    shutil.copytree(HOOKS_DIR, hooks)
    if not first_message:
        # The session already had its first message.
        (hooks / "state").mkdir(exist_ok=True)
        (hooks / "state" / "first-message-s-68").write_text("", encoding="utf-8")
    if not server_tool:
        (hooks / "lib" / "j5-server-tool.py").unlink()
    engine = tmp_path / "engine"
    (engine / "claude_memory" / "mcp").mkdir(parents=True)
    (engine / "claude_memory" / "__init__.py").write_text("", encoding="utf-8")
    (engine / "claude_memory" / "mcp" / "__init__.py").write_text("", encoding="utf-8")
    (engine / "claude_memory" / "mcp" / "tools.py").write_text(_SLOW_ENGINE, encoding="utf-8")
    log = tmp_path / "in-process.jsonl"
    project = tmp_path / "project"
    project.mkdir()

    result = subprocess.run(
        [_bash_executable(), "-c", _git_bash_path(hooks / "user-prompt-correction.sh")],
        input=json.dumps({"session_id": "s-68", "cwd": str(project), "hook_event_name": "UserPromptSubmit", "prompt": "Actually, that is wrong."}),
        cwd=project,
        env=_clean_env({
            "PATH": path_with_fake_docker(tmp_path / "bin"),
            "J5_TEST_ENGINE": str(engine),
            "J5_TEST_IN_PROCESS_LOG": str(log),
            "J5_SERVER_URL": server_url,
            "GIT_CEILING_DIRECTORIES": str(tmp_path),
        }),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []
    return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"], calls


_FIRST_MESSAGE_HEADING = "# Memories matching this session's first message"
_BOTH_LOOKUPS = pytest.mark.parametrize("first_message", [False, True], ids=["correction", "first-message"])


@_BOTH_LOOKUPS
def test_a_hook_lookup_reaches_the_running_server_end_to_end(first_message: bool, tmp_path: Path) -> None:
    from tests.hook_python import StubMemoryServer

    with StubMemoryServer() as server:
        server.results["memory_search"] = {"results": [
            {"id": "s1", "type": "lesson", "tags": [], "content": "FROM THE RUNNING SERVER", "score": 0.9, "lexical_score": 0.5},
        ]}
        context, in_process_calls = _run_correction_lookup(tmp_path, server.url, first_message=first_message)

    assert "FROM THE RUNNING SERVER" in context
    assert context.startswith(_FIRST_MESSAGE_HEADING) == first_message
    assert [call["name"] for call in server.calls] == ["memory_search"]
    assert in_process_calls == []


@_BOTH_LOOKUPS
def test_a_hook_falls_back_to_the_in_process_tool_end_to_end(first_message: bool, tmp_path: Path) -> None:
    from tests.hook_python import StubMemoryServer

    with StubMemoryServer() as server:
        server.mode = "http-500"
        context, in_process_calls = _run_correction_lookup(tmp_path, server.url, first_message=first_message)

    assert "FROM THE IN-PROCESS TOOL" in context
    assert context.startswith(_FIRST_MESSAGE_HEADING) == first_message
    assert len(in_process_calls) == 1


@_BOTH_LOOKUPS
def test_a_hook_installed_without_the_server_tool_still_looks_up(first_message: bool, tmp_path: Path) -> None:
    """Installed copies fall behind; a hook beside an incomplete library must not break."""
    from tests.hook_python import StubMemoryServer

    with StubMemoryServer() as server:
        context, in_process_calls = _run_correction_lookup(
            tmp_path, server.url, first_message=first_message, server_tool=False,
        )

    assert "FROM THE IN-PROCESS TOOL" in context
    assert context.startswith(_FIRST_MESSAGE_HEADING) == first_message
    assert len(in_process_calls) == 1
    assert server.calls == []


@pytest.mark.parametrize("installed", [True, False], ids=["installed", "missing"])
def test_the_shell_runtime_reads_the_server_tool_from_its_file(installed: bool, tmp_path: Path) -> None:
    """The shell hooks send the same file. Left empty, it makes them call the tool in their own process."""
    lib = tmp_path / "hooks" / "lib"
    shutil.copytree(HOOKS_DIR / "lib", lib)
    if not installed:
        (lib / "j5-server-tool.py").unlink()

    result = subprocess.run(
        [_bash_executable(), "-c", f'source "{_git_bash_path(lib / "j5-runtime.sh")}"\nprintf "%s" "$J5_SERVER_TOOL_PY"'],
        cwd=tmp_path, env=_clean_env(), capture_output=True, check=False, timeout=30,
    )

    assert result.stdout == ((HOOKS_DIR / "lib" / "j5-server-tool.py").read_bytes() if installed else b"")
    assert result.stderr == b""
