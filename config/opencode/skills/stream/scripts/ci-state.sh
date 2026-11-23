#!/usr/bin/env bash
# ci-state.sh — classify a PR's CI from `gh pr checks`, never trusting empty output.
#
# Usage: ci-state.sh <PR> [--repo OWNER/REPO]
# Env:   GH=gh (override the gh binary, used by tests)
#        GATES='Mergeable|Required Approvers'  (review gates: reported, never counted as CI)
#
# Prints one line:  STATE=<GREEN|RED|PENDING|UNKNOWN> pass=N fail=N pending=N other=N gates=<names>
# Exit:   0 GREEN, 1 RED, 8 PENDING, 2 UNKNOWN (checks could not be read, no CI rows at all, or a state word this script does not know
#         and nothing that decides RED or PENDING). PENDING means a check really is running: an unfamiliar word is never counted as running.
#
# Parses the tab-separated text rows (name, state, duration, link, description) because
# `--json` is ignored on some hosts. A row counts only if it has >= 2 tab fields.
set -u
PR="${1:?usage: ci-state.sh <PR> [--repo OWNER/REPO]}"; shift
GH="${GH:-gh}"
GATES="${GATES:-Mergeable|Required Approvers}"

out=$("$GH" pr checks "$PR" "$@" 2>/dev/null); rc=$?
rows=$(printf '%s\n' "$out" | awk -F'\t' 'NF>=2 && $2!=""')

pass=0; fail=0; pend=0; other=0; gates=""
while IFS=$'\t' read -r name state _rest; do
  [ -z "${name:-}" ] && continue
  if printf '%s' "$name" | grep -qxE "$GATES"; then
    gates="${gates}${name}=${state};"; continue
  fi
  case "$state" in
    pass|skipping) pass=$((pass+1)) ;;
    fail|failure|error|cancel|cancelled|timed_out) fail=$((fail+1)) ;;
    pending|queued|in_progress) pend=$((pend+1)) ;;
    *) other=$((other+1)) ;;   # a state word we do not know: neither green nor running
  esac
done <<EOF
$rows
EOF

total=$((pass+fail+pend+other))
if [ "$total" -eq 0 ]; then st=UNKNOWN; code=2
elif [ "$fail" -gt 0 ]; then st=RED; code=1
elif [ "$pend" -gt 0 ]; then st=PENDING; code=8
elif [ "$other" -gt 0 ]; then st=UNKNOWN; code=2
else st=GREEN; code=0; fi
echo "STATE=$st pass=$pass fail=$fail pending=$pend other=$other gates=${gates:-none} (gh rc=$rc)"
exit $code
