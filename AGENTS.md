# Instructions for coding agents

## Reviewing a change

Run the test suite yourself, on the commit under review, before you give a verdict:

```bash
python tests/run_suite.py
```

It takes one to five minutes and needs no network and no Docker. It finds the Python that has the
dev dependencies by itself, so `python -m pytest` answering "No module named pytest" is not a
reason to skip it. Let it finish: only its last line, which starts with `Suite:`, counts.
It writes only to a temporary folder of its own and removes that folder itself, so a rule against
changing or deleting files is no reason to leave tests out either.

Directly above your verdict, write:

1. That `Suite:` line, copied exactly.
2. Every failed test, and whether this change causes the failure. One that it causes is a finding.
3. Every skipped test, with the reason the script printed.

The hook tests start real shells and have time limits, so a busy machine can make one time out. Run
a test that timed out again by itself, `python tests/run_suite.py <file>::<test>`, and give both results.

If the line says `NOT RUN` or `NOT COMPLETE`, or you could not start the script, write that and the
reason in the same place, and do not give a verdict that calls the change clean. Reading the diff
does not replace the run: most of the hook behaviour here only shows when a hook actually runs.
