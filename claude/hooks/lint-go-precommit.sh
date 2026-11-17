#!/usr/bin/env bash
# PreToolUse hook: before a `git commit`, check the staged Go changes against
# the mechanical subset of the lint-go conventions and refuse with the fix.
# The rest of lint-go needs judgement and stays in the skill.
#
# Only added lines are scanned, so pre-existing code never blocks a commit.
# Exit 0 = allow, exit 2 = block with the stderr text shown to Claude.
# Any internal failure allows the command.
set -uo pipefail

command -v jq >/dev/null 2>&1 || exit 0

input=$(cat) || exit 0
cmd=$(printf '%s' "$input" | jq -r 'select(.tool_name == "Bash") | .tool_input.command // empty' 2>/dev/null) || exit 0
printf '%s' "$cmd" | grep -Eq '\bgit\b[^;&|]*\bcommit\b' || exit 0

dir=$(printf '%s' "$input" | jq -r '.cwd // empty')
# Honour a leading `cd X &&` / `git -C X`, the common ways a commit targets
# another tree.
cd_to=$(printf '%s' "$cmd" | sed -nE 's/^ *cd +([^ ;&|]+).*/\1/p' | head -1)
c_to=$(printf '%s' "$cmd" | sed -nE 's/.*\bgit +-C +([^ ;&|]+).*/\1/p' | head -1)
dir=${c_to:-${cd_to:-$dir}}
dir=${dir/#\~/$HOME}
cd "${dir:-.}" 2>/dev/null || exit 0
git rev-parse --git-dir >/dev/null 2>&1 || exit 0

# `commit -a` stages tracked changes at commit time; include them.
range=(--cached)
printf '%s' "$cmd" | grep -Eq '\bcommit\b[^;&|]*(^| )(-a|--all|-[a-zA-Z]*a[a-zA-Z]*)( |$)' && range=(HEAD)

mapfile -t files < <(git diff "${range[@]}" --name-only --diff-filter=ACMR -- '*.go' 2>/dev/null)
[ "${#files[@]}" -gt 0 ] || exit 0

problems=()

fmt=gofmt
command -v goimports >/dev/null 2>&1 && fmt=goimports
if command -v "$fmt" >/dev/null 2>&1; then
  bad=$("$fmt" -l "${files[@]}" 2>/dev/null)
  [ -n "$bad" ] && problems+=("O11: run \`$fmt -w\` on: $(printf '%s' "$bad" | tr '\n' ' ')")
fi

added=$(git diff "${range[@]}" -U0 -- "${files[@]}" 2>/dev/null | grep -E '^\+[^+]')

grep -Eq 'Errorf\("[Ff]ailed to ' <<<"$added" \
  && problems+=('E7: error context must not start with "failed to" — use "open store: %w".')
grep -Eq 'Errorf\([^)]*%v[^)]*\berr\)' <<<"$added" \
  && problems+=('E2: wrap errors with %w, not %v.')
grep -Eq '(require|assert)\.Error\(t, [a-zA-Z_.]+\)' <<<"$added" \
  && problems+=('T7: bare require.Error/assert.Error — use ErrorIs or ErrorContains.')
grep -Eq '^\+[[:space:]]+(\*?sync\.(RW)?Mutex)[[:space:]]*$' <<<"$added" \
  && problems+=('C2: never embed sync.Mutex — use a named field `mu sync.Mutex`.')
mapfile -t prod < <(printf '%s\n' "${files[@]}" | grep -v '_test\.go$')
if [ "${#prod[@]}" -gt 0 ]; then
  git diff "${range[@]}" -U0 -- "${prod[@]}" 2>/dev/null | grep -E '^\+[^+]' | grep -Eq '\bpanic\(' \
    && problems+=('E8: no panic in production code — return an error.')
fi

[ "${#problems[@]}" -gt 0 ] || exit 0

{
  echo 'Blocked by lint-go-precommit hook (staged Go changes break lint-go conventions):'
  echo
  printf -- '- %s\n' "${problems[@]}"
  echo
  echo 'Fix and re-stage. If a hit is a false positive, say why and let the user commit.'
} >&2
exit 2
