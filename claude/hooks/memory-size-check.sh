#!/usr/bin/env bash
# SessionStart hook: warn when this project's MEMORY.md is near the load cap
# (Claude Code reads only the first 200 lines / 25KB; the rest is invisible).
# Silent when under the threshold. Any internal failure stays silent.
set -uo pipefail

command -v jq >/dev/null 2>&1 || exit 0

cwd=$(jq -r '.cwd // empty' 2>/dev/null)
[ -n "$cwd" ] || exit 0

# Project dir name: the path with every non-alphanumeric character as "-".
f="$HOME/.claude/projects/$(printf '%s' "$cwd" | sed 's/[^A-Za-z0-9]/-/g')/memory/MEMORY.md"
[ -f "$f" ] || exit 0

read -r lines bytes < <(wc -lc < "$f") || exit 0
[ "$lines" -gt 150 ] || [ "$bytes" -gt 20480 ] || exit 0

jq -n --arg m "MEMORY.md for this project is $lines lines / $((bytes / 1024))KB; Claude Code loads only the first 200 lines / 25KB. Tell the user once, at the start of your first reply, to run /distill to consolidate it." \
  '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $m}}'
