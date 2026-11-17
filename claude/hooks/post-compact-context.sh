#!/usr/bin/env bash
# SessionStart(compact) hook: after auto-compaction, re-inject the working
# state a summary tends to lose — branch, dirty files, recent commits, and any
# task ledger. Cheap facts from disk beat a model's recollection of them.
# Silent outside a git repo. Any internal failure stays silent.
set -uo pipefail

command -v jq >/dev/null 2>&1 || exit 0

cwd=$(jq -r '.cwd // empty' 2>/dev/null)
cd "${cwd:-.}" 2>/dev/null || exit 0
git rev-parse --git-dir >/dev/null 2>&1 || exit 0

ctx="Post-compaction state, read from disk (trust this over the summary where they disagree):
branch: $(git branch --show-current 2>/dev/null)
upstream: $(git rev-parse --abbrev-ref '@{u}' 2>/dev/null || echo none)

dirty files:
$(git status --short 2>/dev/null | head -25)

last 5 commits:
$(git log --oneline -5 2>/dev/null)"

# Task ledgers written by /delegate and /work survive compaction on disk.
for f in .delegate/*/progress.md TICKET.md; do
  [ -f "$f" ] || continue
  ctx="$ctx

$f (tail):
$(tail -n 15 "$f")"
done

jq -n --arg c "$ctx" '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $c}}'
