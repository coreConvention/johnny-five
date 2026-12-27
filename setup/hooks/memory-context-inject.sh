#!/bin/sh
# PreToolUse hook. What it does is in memory-context-inject.js, beside this
# file; this is the name the client's settings register. Your own triggers go
# in memory-context-triggers.local.json (see docs/INTEGRATION.md).
#
# It runs before every tool call and the client waits for it. Starting a process
# takes 30 ms to over a second on Windows, so this file starts Node in its own
# place and nothing else: no `dirname`, no pipe, no $(...) (issue #42).
#
# NODE_OPTIONS can make Node load a file named relative to the current folder,
# and a hook runs inside the project (issue #69).
unset NODE_OPTIONS
# With either of these set, Git Bash gives Node this file's path as /c/..., which
# Node cannot open.
unset MSYS_NO_PATHCONV MSYS2_ARG_CONV_EXCL
exec node "${0%.sh}.js"
