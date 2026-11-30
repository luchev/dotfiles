#!/usr/bin/env python3
"""Wait on every run's ledger and exit at the first event.

  stream-watch.py inbox     [--root DIR] [--timeout SECONDS]
  stream-watch.py stalled   [--root DIR] [--timeout SECONDS]
  stream-watch.py approvals [--root DIR] [--timeout SECONDS]
  stream-watch.py comments  [--root DIR] [--timeout SECONDS] [--interval SECONDS] [--dry-run]

Run it as a background shell: its exit wakes the orchestrator. Prints the child's
output (`comments`: one JSON line per new human review comment), then `WAKE <kind> rc=<code>`.
Exit 0 = event, 2 = no runs, 3 = timeout. `comments` looks every 120 s by default (the others every 10 s).
"""
import argparse
import pathlib
import subprocess
import sys
import time

LEDGER = pathlib.Path(__file__).with_name("stream-ledger.py")
DEFAULT_INTERVAL = 10
COMMENTS_INTERVAL = 120


def run_directories(root):
    return sorted(p.parent for p in pathlib.Path(root).glob(".stream/*/status.json"))


def child_command(kind, run_dir, timeout, interval, dry_run=False):
    base = [sys.executable, str(LEDGER)]
    if kind == "comments":
        return base + ["comments", str(run_dir), "--wait", "--interval", str(interval), "--max", str(timeout)] \
            + (["--dry-run"] if dry_run else [])
    if kind == "inbox":
        return base + ["inbox", "wait", str(run_dir), "--timeout", str(timeout), "--interval", str(interval)]
    if kind == "stalled":
        return base + ["stalled", str(run_dir), "--wait", "--interval", str(interval), "--max", str(timeout)]
    return base + ["approvals", str(run_dir), "--wait", "--interval", str(interval), "--max", str(timeout)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["inbox", "stalled", "approvals", "comments"])
    parser.add_argument("--root", default=".")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--interval", type=int)
    parser.add_argument("--dry-run", action="store_true", help="comments: read only, write nothing to the ledger")
    args = parser.parse_args()
    if args.interval is None:
        args.interval = COMMENTS_INTERVAL if args.kind == "comments" else DEFAULT_INTERVAL

    directories = run_directories(args.root)
    if not directories:
        print(f"WAKE {args.kind} rc=2 no runs under {args.root}/.stream")
        return 2

    children = [
        subprocess.Popen(
            child_command(args.kind, directory, args.timeout, args.interval, args.dry_run),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for directory in directories
    ]
    deadline = time.monotonic() + args.timeout + 30
    finished = None
    while finished is None and time.monotonic() < deadline:
        for child in children:
            if child.poll() is not None and child.returncode == 0:
                finished = child
                break
        if finished is None and all(child.poll() is not None for child in children):
            break
        time.sleep(1)

    output = ""
    if finished is not None:
        output = finished.stdout.read()
    for child in children:
        if child.poll() is None:
            child.terminate()
    for child in children:
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()

    code = 0 if finished is not None else 3
    print(output.strip())
    print(f"WAKE {args.kind} rc={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
