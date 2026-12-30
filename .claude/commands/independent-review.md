---
description: Have a second model (Codex) review a commit in a sandbox, including its own run of the test suite.
---

# /independent-review

Review one commit with a model that did not write it. The reviewer works in a sandbox: another
account, no network, no Docker. What it must do there is in [`AGENTS.md`](../../AGENTS.md), which
Codex reads by itself. This page is the author's side.

## 1. Run the suite yourself

```bash
python tests/run_suite.py
```

Keep its `Suite:` line. This run also stores the one file the tests would otherwise download, so
the reviewer's run works without a network. If the script finds no Python with the dev
dependencies, create `.venv` in the **main checkout**. The sandbox can read it there. It cannot
read packages installed with `pip install --user`, or a Python that lives in your user profile.

## 2. Check out the commit

```bash
git worktree add --detach <review folder> <full commit id>
```

Put the folder outside this repository. The commit must contain `AGENTS.md` and
`tests/run_suite.py`; if the branch is older than those, merge `main` into it first.

## 3. Write the prompt

In a file outside the review folder. Give the requirements and where the change is, never your own
reasoning or the pull request's text, so that the reviewer judges the change and not your account of it:

```text
Review the change in `git diff origin/main...HEAD` in this repository. Follow AGENTS.md.

What it must do:
<the requirements, for example the issue's acceptance criteria>

Report each problem with a severity, file:line and the evidence. Say what you could not verify.
Do not run gh, any credential helper or any network command, and do not read environment
variables or .env files. Do not change or delete files in this checkout.

End with one line: CONVERGED if nothing needs fixing, or FINDINGS.
```

## 4. Start the review

```bash
codex exec --ignore-user-config --ephemeral --disable apps --disable hooks --disable plugins \
  -c 'approval_policy="never"' --sandbox workspace-write -C <review folder> \
  -m <model> -c model_reasoning_effort=high -o <answer file> - < <prompt file>
```

On Windows add `-c 'windows.sandbox="elevated"'`, and set `TEMP`, `TMP` and `TMPDIR` for this command to
a new, empty folder outside the repository. Codex first gives the sandbox access to every file in the
temp folder; with the normal one that can take longer than its limit, and then no command in the
review returns any output.

The first line keeps your MCP servers, connected
apps, hooks and plugins out of the review: with them the reviewer can act in your accounts and
read notes the author left. A launcher of your own works too, if it does the same.

Run one review at a time and nothing heavy beside it. The hook tests have time limits, and a busy
machine makes them fail.

## 5. Read the answer

- The `Suite:` line above the verdict must carry the same commit and counts as yours. Two differences
  are fine: a test it names as skipped, with the reason, and a hook test that timed out and passed
  when the reviewer ran it again by itself.
- No such line, or `NOT RUN` or `NOT COMPLETE`: the tests were not checked, whatever the verdict
  says. Fix the cause and review again, or say so where you report the result.

Then remove the review folder: `git worktree remove <review folder>`.
