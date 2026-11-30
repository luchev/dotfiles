#!/usr/bin/env python3
"""check-lint-evidence.py — refuse a head that has no lint evidence. Used before publishing (step 10).

  check-lint-evidence.py <lane>/verify.md [--head SHA] [--run-dir DIR --lane ID]

Passes (exit 0) when the LAST `lint:` line of verify.md reads `lint: 0 violations at <sha>` and <sha> prefix-matches the head
(default: `git rev-parse HEAD`; >= 7 characters either way). With --run-dir and --lane, a ledger waiver for that head
(`stream-ledger.py lane … --lint-waiver "<reason>"`, docs-only lanes) passes too. Exit 1 = refused (reason on stdout), 2 = usage.
The ledger runs the same check when a lane leaves step 7 (stream-ledger.py, read_lint_evidence).
"""
import argparse
import json
import os
import re
import subprocess
import sys

LINT_LINE = re.compile(r"^lint: (\d+) violations at ([0-9a-fA-F]{7,40})$", re.M)
MIN_HEAD = 7


def heads_match(first, second):
    first, second = (first or "").strip().lower(), (second or "").strip().lower()
    return len(first) >= MIN_HEAD and len(second) >= MIN_HEAD and (first.startswith(second) or second.startswith(first))


def waiver_for(run_dir, lane_id, head):
    try:
        with open(os.path.join(run_dir, "status.json"), encoding="utf-8") as handle:
            status = json.load(handle)
        lane = next(item for item in status["lanes"] if item["id"] == lane_id)
        record = lane.get("lint") or {}
        if record.get("waiver") and heads_match(record.get("head"), head):
            return record["waiver"]
    except (OSError, ValueError, StopIteration, KeyError, TypeError, AttributeError):
        pass
    return None


def problem(path, head, run_dir=None, lane_id=None):
    """None = ok; else the reason."""
    if run_dir and lane_id:
        waiver = waiver_for(run_dir, lane_id, head)
        if waiver:
            return None
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return f"{path} is missing"
    found = LINT_LINE.findall(text)
    if not found:
        return f"{path} has no `lint: 0 violations at <sha>` line (run `lint check-diff <base>` and write it)"
    count, sha = found[-1]
    if int(count) != 0:
        return f"{path} says lint found {count} violations"
    if not head:
        return "the head is unknown"
    if not heads_match(sha, head):
        return (f"lint evidence is for {sha[:7]} but the head is {head[:7]}: "
                "run `lint check-diff <base>` again at the head you publish")
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("verify")
    parser.add_argument("--head")
    parser.add_argument("--run-dir")
    parser.add_argument("--lane")
    arguments = parser.parse_args(argv)
    if bool(arguments.run_dir) != bool(arguments.lane):
        parser.error("--run-dir and --lane go together")
    head = arguments.head
    if head is None:
        result = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True)
        head = result.stdout.strip() if result.returncode == 0 else ""
    reason = problem(arguments.verify, head, arguments.run_dir, arguments.lane)
    if reason:
        print(f"LINT=REFUSED {reason}")
        return 1
    print(f"LINT=OK head {head[:7]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
