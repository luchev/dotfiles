#!/usr/bin/env bash
# Tests for check-pr-size.sh in a throwaway repo. Run: bash test-check-pr-size.sh
set -u
D="$(cd "$(dirname "$0")" && pwd)"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
cd "$T" && git init -q -b main && git config user.email t@t && git config user.name t
mkdir -p pkg && echo base > pkg/a.go && git add -A && git commit -qm base
fails=0
gen() { seq 1 "$1" | sed 's/^/line /'; }
run() { # name want_state want_exit  [env...]  ; current branch vs main
  local name=$1 want=$2 wantrc=$3; shift 3
  local got; got=$(env "$@" bash "$D/check-pr-size.sh" main HEAD); local rc=$?
  if [[ "$got" == SIZE=$want* && $rc -eq $wantrc ]]; then echo "ok   $name"; else echo "FAIL $name: want $want/$wantrc got '$got'/$rc"; fails=$((fails+1)); fi
}
git checkout -q -b small; gen 40 > pkg/b.go; gen 100 > pkg/b_test.go; git add -A; git commit -qm small
run "small change is OK" OK 0 X=1
git checkout -q main; git checkout -q -b bigprod; gen 200 > pkg/c.go; git add -A; git commit -qm bigprod
run "200 prod lines is OVER (prod)" OVER 1 X=1
run "limit override lets it pass" OK 0 MAX_PROD=300
git checkout -q main; git checkout -q -b bigtest; gen 60 > pkg/d.go; gen 500 > pkg/d_test.go; git add -A; git commit -qm bigtest
run "500 test lines is OVER (total)" OVER 1 X=1
git checkout -q main; git checkout -q -b skipped; gen 900 > pkg/BUILD.bazel; gen 900 > go.sum; gen 900 > notes.md; gen 10 > pkg/e.go; git add -A; git commit -qm skipped
run "BUILD/lock/docs lines are not counted" OK 0 X=1
git checkout -q main; git checkout -q -b manyfiles; for i in $(seq 1 13); do echo x > pkg/f$i.go; done; git add -A; git commit -qm manyfiles
run "13 files is OVER (files)" OVER 1 X=1
got=$(bash "$D/check-pr-size.sh" nosuchbranch HEAD); rc=$?
[[ "$got" == SIZE=ERROR* && $rc -eq 2 ]] && echo "ok   bad base is an error" || { echo "FAIL bad base: '$got'/$rc"; fails=$((fails+1)); }
[ $fails -eq 0 ] && echo "ALL PASSED" || { echo "$fails FAILED"; exit 1; }
