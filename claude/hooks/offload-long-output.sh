#!/usr/bin/env bash
# PostToolUse(Bash) hook: when a command prints more than ~15KB, save the full
# output to a file and show Claude only the head, the tail, and the path. The
# middle of a 2,000-line log is rarely what matters, and it would otherwise sit
# in context for the rest of the session. Claude can grep or sed the file.
#
# Only stdout is trimmed; stderr is left whole so errors are never hidden.
# Any internal failure leaves the output untouched.
set -uo pipefail

command -v jq >/dev/null 2>&1 || exit 0

input=$(cat) || exit 0
limit=15000
keep=60

stdout=$(printf '%s' "$input" | jq -r '.tool_response.stdout // empty' 2>/dev/null) || exit 0
[ "${#stdout}" -gt "$limit" ] || exit 0

dir="${TMPDIR:-/tmp}/claude-tool-out"
mkdir -p "$dir" || exit 0
file="$dir/$(date +%Y%m%d-%H%M%S)-$$.log"
printf '%s\n' "$stdout" > "$file" || exit 0

total=$(wc -l < "$file")
[ "$total" -gt $((keep * 2)) ] || exit 0

trimmed="$(head -n "$keep" "$file")

[... $((total - keep * 2)) of $total lines omitted — full output: $file (grep/sed it, don't cat it) ...]

$(tail -n "$keep" "$file")"

printf '%s' "$input" | jq --arg out "$trimmed" '{hookSpecificOutput: {
  hookEventName: "PostToolUse",
  updatedToolOutput: (.tool_response + {stdout: $out})
}}'
