#!/usr/bin/env bash
# check-pr-size.sh — fail a change that is too big for one PR.
#
# Usage: check-pr-size.sh [BASE] [HEAD]      (defaults: BASE=upstream or main, HEAD=HEAD)
# Env:   MAX_PROD=150 MAX_TOTAL=400 MAX_FILES=12
#        TEST_RX='_test\.go$|\.test\.[jt]sx?$|_test\.py$|/tests?/|/testdata/'
#        SKIP_RX='(^|/)BUILD(\.bazel)?$|\.lock$|go\.sum$|/mock[^/]*\.go$|\.pb\.go$|\.md$'
# Prints:  SIZE=OK|OVER prod=N tests=N total=N files=N (limits ...)
# Exit:    0 within budget, 1 over budget, 2 usage/git error.
#
# Counts ADDED + DELETED lines. "prod" = non-test, non-skipped files. Skipped files (BUILD files,
# lockfiles, mocks, generated code, docs) count toward nothing.
set -u
BASE="${1:-}"; HEAD="${2:-HEAD}"
MAX_PROD="${MAX_PROD:-150}"; MAX_TOTAL="${MAX_TOTAL:-400}"; MAX_FILES="${MAX_FILES:-12}"
TEST_RX="${TEST_RX:-_test\.go\$|\.test\.[jt]sx?\$|_test\.py\$|/tests?/|/testdata/}"
SKIP_RX="${SKIP_RX:-(^|/)BUILD(\.bazel)?\$|\.lock\$|go\.sum\$|/mock[^/]*\.go\$|\.pb\.go\$|\.md\$}"

if [ -z "$BASE" ]; then
  BASE=$(git rev-parse --abbrev-ref '@{u}' 2>/dev/null || echo main)
fi
mb=$(git merge-base "$BASE" "$HEAD" 2>/dev/null) || { echo "SIZE=ERROR cannot find merge-base of $BASE and $HEAD"; exit 2; }

prod=0; tests=0; files=0
while IFS=$'\t' read -r a d path; do
  [ -z "$path" ] && continue
  [ "$a" = "-" ] && continue                       # binary
  echo "$path" | grep -qE "$SKIP_RX" && continue
  n=$((a+d)); files=$((files+1))
  if echo "$path" | grep -qE "$TEST_RX"; then tests=$((tests+n)); else prod=$((prod+n)); fi
done < <(git diff --numstat "$mb" "$HEAD")

total=$((prod+tests)); st=OK; code=0
reasons=""
[ "$prod" -gt "$MAX_PROD" ]   && { st=OVER; code=1; reasons="$reasons prod>$MAX_PROD"; }
[ "$total" -gt "$MAX_TOTAL" ] && { st=OVER; code=1; reasons="$reasons total>$MAX_TOTAL"; }
[ "$files" -gt "$MAX_FILES" ] && { st=OVER; code=1; reasons="$reasons files>$MAX_FILES"; }
echo "SIZE=$st prod=$prod tests=$tests total=$total files=$files (limits prod<=$MAX_PROD total<=$MAX_TOTAL files<=$MAX_FILES)${reasons:+ over:$reasons}"
exit $code
