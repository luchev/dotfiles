#!/usr/bin/env python3
"""check-pr-body.py — fail a PR description that is long, historical or padded.

Usage: check-pr-body.py <body-file | ->        (reads stdin for "-")
Exit:  0 clean, 1 violations (one per line on stdout), 2 usage error.

The body must be these sections, in order, and describe the FINAL change:
  ## Summary  ## Intent  ## Changes  [## Test Plan]  [## Revert Plan]  ## Issue Links
Test Plan and Revert Plan are OMITTED when trivial (`Unit tests only.` / `Revert this PR.`);
a body that carries them with exactly that text fails. Real content stays. A trailing `<sub>...</sub>` footer is ignored.
A `## Stack` list written by the PR tooling (`1. #101` / `1. @ #102`, see stack-block.py) is an allowed last block:
it is set aside before every rule below, so it is not a section and does not count toward any size limit. It must
be one block, last, with `@` on exactly one entry; a `## Stack` heading over anything else is still an unknown section.

A repo profile may add forbidden patterns: STREAM_PR_BODY_FORBIDDEN=<file>, one `regex => reason` per line
(`#` comments and blank lines ignored; the regex is case-insensitive).
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys


def _load_stack_block():
    spec = importlib.util.spec_from_file_location(
        "stack_block", os.path.join(os.path.dirname(os.path.abspath(__file__)), "stack-block.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stack_block = _load_stack_block()

SECTIONS = ["Summary", "Intent", "Changes", "Test Plan", "Revert Plan", "Issue Links"]
OPTIONAL = {"Test Plan": "Unit tests only.", "Revert Plan": "Revert this PR."}
MAX_TOTAL, MAX_SUMMARY, MAX_INTENT, MAX_CHANGE_BULLETS = 35, 6, 6, 5
MAX_TEST_PLAN, MAX_REVERT = 3, 2

HASH = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")
TEST_PLAN_BAD = [
    (re.compile(r"\bTest[A-Z_]\w+|\bTest_\w+"), "names test functions"),
    (re.compile(r"\b(bazel|go) test\b", re.I), "lists test commands"),
    (re.compile(r"\bmutation", re.I), "mentions mutation checks"),
    (re.compile(r"\bpass(ed|es|ing)?\b", re.I), "says tests passed (CI shows that)"),
    (re.compile(r"\bassertion", re.I), "lists assertions"),
    (re.compile(r"\bruns?_per_test|--runs", re.I), "lists run flags"),
]
FORBIDDEN = [
    (re.compile(r"known gaps?", re.I), "follow-ups/known gaps belong in a ticket or comment"),
    (re.compile(r"merge order|landing order|land after|land before", re.I), "merge order belongs in an epic note"),
    (re.compile(r"not verified", re.I), "'not verified' lists belong in the Test Plan only if a real manual check failed"),
    (re.compile(r"review fix|fixed in review", re.I), "the body describes the final state, not the review history"),
    (re.compile(r"(?m)^ref\s+https?://"), "Issue Links: write the bare link, no 'ref' prefix"),
]


def split(body: str):
    body = re.split(r"\n\s*<sub>", body, maxsplit=1)[0]
    parts, cur = {}, None
    order = []
    for line in body.splitlines():
        m = re.match(r"^## (.*?)\s*$", line)
        if m:
            cur = m.group(1)
            order.append(cur)
            parts[cur] = []
        elif cur is not None:
            parts[cur].append(line)
    return order, {k: [l for l in v if l.strip()] for k, v in parts.items()}


def load_extra_forbidden(path: str) -> list[tuple[re.Pattern, str]]:
    extra = []
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            pattern, _, reason = line.partition(" => ")
            extra.append((re.compile(pattern.strip(), re.I), reason.strip() or "forbidden by the repo profile"))
    return extra


def check(body: str, extra_forbidden: list[tuple[re.Pattern, str]] = ()) -> list[str]:
    errs: list[str] = []
    blocks = stack_block.find_blocks(body)
    if blocks:
        errs += [f"Stack block {problem}" for problem in stack_block.shape_problems(body)]
        body = stack_block.strip(body)
    order, sec = split(body)
    expected = [h for h in SECTIONS if h not in OPTIONAL or h in order]
    if order != expected:
        errs.append(f"headings must be Summary, Intent, Changes, [Test Plan], [Revert Plan], Issue Links in order, got {order}")
    for name, trivial in OPTIONAL.items():
        if [l.strip() for l in sec.get(name, [])] == [trivial]:
            errs.append(f"omit ## {name}: it is exactly '{trivial}'")
    total = sum(len(v) for v in sec.values())
    if total > MAX_TOTAL:
        errs.append(f"body is {total} non-blank lines, max {MAX_TOTAL}")

    def cap(name: str, limit: int, what: str = "lines") -> None:
        n = len(sec.get(name, []))
        if n > limit:
            errs.append(f"## {name} is {n} {what}, max {limit}")

    cap("Summary", MAX_SUMMARY)
    cap("Intent", MAX_INTENT)
    cap("Test Plan", MAX_TEST_PLAN)
    cap("Revert Plan", MAX_REVERT)
    bullets = [l for l in sec.get("Changes", []) if re.match(r"\s*(-|\*|\d+\.)\s", l)]
    if len(bullets) > MAX_CHANGE_BULLETS:
        errs.append(f"## Changes has {len(bullets)} bullets, max {MAX_CHANGE_BULLETS}")
    for name in ("Test Plan", "Revert Plan", "Summary"):
        if name in sec and not sec[name]:
            errs.append(f"## {name} is empty (the sync bot rejects that)")

    for name in ("Summary", "Intent", "Changes"):
        for l in sec.get(name, []):
            if HASH.search(l):
                errs.append(f"## {name} contains a commit hash: {l.strip()[:70]}")
    for l in sec.get("Test Plan", []):
        for rx, why in TEST_PLAN_BAD:
            if rx.search(l):
                errs.append(f"## Test Plan {why}: {l.strip()[:70]}")
    text = "\n".join(l for v in sec.values() for l in v)
    for rx, why in [*FORBIDDEN, *extra_forbidden]:
        m = rx.search(text)
        if m:
            errs.append(f"forbidden text '{m.group(0)}': {why}")
    return errs


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    body = sys.stdin.read() if argv[1] == "-" else open(argv[1]).read()
    extra_path = os.environ.get("STREAM_PR_BODY_FORBIDDEN")
    errs = check(body, load_extra_forbidden(extra_path) if extra_path else [])
    for e in errs:
        print("FAIL", e)
    if not errs:
        print("OK pr body")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
