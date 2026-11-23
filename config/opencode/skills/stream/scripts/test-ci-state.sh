#!/usr/bin/env bash
# Tests for ci-state.sh using a fake gh. Run: bash test-ci-state.sh
set -u
D="$(cd "$(dirname "$0")" && pwd)"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
fails=0
t() { # name expected_state expected_exit  <<< "gh output (tabs as \t)" ; gh_rc via GH_RC
  local name=$1 want=$2 wantrc=$3 body; body=$(cat)
  printf '#!/usr/bin/env bash\nprintf "%%b" %q\nexit ${GH_RC:-0}\n' "$body" > "$T/gh"; chmod +x "$T/gh"
  local got; got=$(GH="$T/gh" bash "$D/ci-state.sh" 1); local rc=$?
  if [[ "$got" == STATE=$want* && $rc -eq $wantrc ]]; then echo "ok   $name"; else echo "FAIL $name: want $want/$wantrc got '$got'/$rc"; fails=$((fails+1)); fi
}
GH_RC=1 t "empty output (nonexistent PR)"        UNKNOWN 2 <<< ""
GH_RC=0 t "empty output, rc 0"                    UNKNOWN 2 <<< ""
GH_RC=0 t "only review gates, no CI rows"         UNKNOWN 2 <<< 'Mergeable\tpending\t0\t\tx\nRequired Approvers\tpending\t0\t\tx'
GH_RC=0 t "all pass"                              GREEN   0 <<< 'build\tpass\t5m\t\nlint\tpass\t1m\t\n'
GH_RC=8 t "all pass + gates pending = still GREEN" GREEN  0 <<< 'build\tpass\t5m\t\nMergeable\tpending\t0\t\nRequired Approvers\tpending\t0\t\n'
GH_RC=8 t "one pending"                           PENDING 8 <<< 'build\tpass\t5m\t\nlint\tpending\t0\t\n'
GH_RC=1 t "one fail wins over pending"            RED     1 <<< 'build\tfail\t5m\t\nlint\tpending\t0\t\n'
GH_RC=0 t "unknown state word is not green, and not running" UNKNOWN 2 <<< 'build\tweird\t5m\t\n'
GH_RC=0 t "unknown word next to a pass is not green"  UNKNOWN 2 <<< 'build\tpass\t5m\t\nlint\tweird\t1m\t\n'
GH_RC=8 t "unknown word next to a pending check: PENDING" PENDING 8 <<< 'build\tweird\t5m\t\nlint\tpending\t0\t\n'
GH_RC=1 t "unknown word next to a fail: RED"          RED     1 <<< 'build\tweird\t5m\t\nlint\tfail\t1m\t\n'
GH_RC=1 t "gh's cancel is a failure, not running"     RED     1 <<< 'build\tpass\t5m\t\nlint\tcancel\t1m\t\n'
GH_RC=8 t "queued and in_progress are running"        PENDING 8 <<< 'build\tqueued\t0\t\nlint\tin_progress\t1m\t\n'
GH_RC=0 t "skipping counts as pass"               GREEN   0 <<< 'build\tpass\t5m\t\nopt\tskipping\t0\t\n'
GH_RC=1 t "gh error text without tabs"            UNKNOWN 2 <<< 'GraphQL: Could not resolve to a PullRequest'
[ $fails -eq 0 ] && echo "ALL PASSED" || { echo "$fails FAILED"; exit 1; }
