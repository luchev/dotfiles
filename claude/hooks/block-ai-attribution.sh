#!/usr/bin/env bash
# PreToolUse hook: refuse commits and PR bodies that carry AI attribution
# lines. instructions.md bans them, but the harness keeps injecting them, so
# the ban is enforced here instead of trusted to prose.
#
# Exit 0 = allow, exit 2 = block with the stderr text shown to Claude.
# Any internal failure allows the command.
set -uo pipefail

command -v jq >/dev/null 2>&1 || exit 0

cmd=$(jq -r 'select(.tool_name == "Bash") | .tool_input.command // empty' 2>/dev/null) || exit 0
[ -n "$cmd" ] || exit 0

printf '%s' "$cmd" | grep -Eq '\bgit\b[^;&|]*\bcommit\b|\bgh +pr +(create|edit)\b|\barh\b' || exit 0

if printf '%s' "$cmd" | grep -Eiq 'co-authored-by: *(claude|.*anthropic)|generated with \[?claude|🤖 generated'; then
  printf '%s\n' 'Blocked by block-ai-attribution hook.' '' \
    'Commit messages and PR descriptions carry no AI attribution (instructions.md, User Preferences). Drop the Co-Authored-By / "Generated with" lines and rerun.' >&2
  exit 2
fi

exit 0
