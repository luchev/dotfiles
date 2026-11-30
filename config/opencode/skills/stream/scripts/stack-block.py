#!/usr/bin/env python3
"""stack-block.py — keep the `## Stack` list of a stacked PR body when the body is rewritten.

PR tooling writes this block as the LAST section of every PR in a stack of two or more, bottom first, with
`@` marking the PR the body belongs to:

    ## Stack
    1. #101
    1. @ #102
    1. #103

Rewriting a body from a saved file drops it. This script moves the block between bodies and checks it.

Usage (a body argument is a file, or `-` for stdin):
  stack-block.py extract <body>                       print the block verbatim; exit 1 when the body has none
  stack-block.py strip <body>                         print the body without the block
  stack-block.py merge <saved-body> --from <body> [--pr N [--repo O/R] [--base main]]
                                                      print <saved-body> with the block of <body> as its last section
                                                      (replaces a block already in <saved-body>; --pr N picks the block
                                                      whose `@` entry is #N). <body> has none: with --repo the block is
                                                      built from GitHub as `chain` does, else <saved-body> is unchanged
  stack-block.py build --prs 101,102,103 --current 102
                                                      print the block for a stack (bottom first); nothing for one PR
  stack-block.py chain --pr N [--repo O/R] [--base main]
                                                      print the block from GitHub: follows each PR's base branch down to
                                                      the default branch and every open PR on a head branch up (`gh`)
  stack-block.py verify <body> --pr N [--repo O/R] [--base main] [--expect 101,102,103]
                                                      check the block: one block, last, `@ #N` once, and (with --repo or
                                                      --expect) the same PRs as the stack really has

Exit: 0 ok, 1 problem or no block (one line per problem on stdout), 2 usage error.
Re-running merge on its own output gives the same body.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

HEADING = re.compile(r"^[ \t]{0,3}##[ \t]+stack[ \t]*$", re.IGNORECASE)
ENTRY = re.compile(r"^[ \t]*(?:\d+[.)]|[-*+])[ \t]+(@[ \t]+)?#(\d+)[ \t]*$")
FOOTER = re.compile(r"^\s*<sub>")


class Block:
    def __init__(self, start: int, end: int, lines: list[str]):
        self.start, self.end = start, end   # [start, end) in the body's lines
        self.lines = lines                  # heading and entries, verbatim

    @property
    def entries(self) -> list[tuple[int, bool]]:
        return [(int(m.group(2)), bool(m.group(1))) for m in map(ENTRY.match, self.lines[1:])]

    @property
    def numbers(self) -> list[int]:
        return [number for number, _ in self.entries]

    @property
    def current(self) -> list[int]:
        return [number for number, here in self.entries if here]

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


def normalize(body: str) -> list[str]:
    return body.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def find_blocks(body: str) -> list[Block]:
    lines = normalize(body)
    blocks, index = [], 0
    while index < len(lines):
        if HEADING.match(lines[index]):
            probe = index + 1
            while probe < len(lines) and not lines[probe].strip():
                probe += 1
            end = probe
            while end < len(lines) and ENTRY.match(lines[end]):
                end += 1
            if end > probe:
                blocks.append(Block(index, end, [lines[index], *lines[probe:end]]))
                index = end
                continue
        index += 1
    return blocks


def pick(body: str, pr: int | None = None) -> Block | None:
    blocks = find_blocks(body)
    if pr is not None:
        blocks = [block for block in blocks if pr in block.current]
    return blocks[0] if blocks else None


def strip(body: str) -> str:
    lines = normalize(body)
    for block in reversed(find_blocks(body)):
        before = lines[:block.start]
        while before and not before[-1].strip():
            before.pop()
        after = lines[block.end:]
        while after and not after[0].strip():
            after.pop(0)
        lines = before + ([""] + after if before and after else after)
    return "\n".join(lines).rstrip("\n") + "\n" if "".join(lines).strip() else ""


def merge(saved: str, fetched: str, pr: int | None = None) -> str:
    block = pick(fetched, pr)
    base = strip(saved)
    if block is None:
        return base
    return base.rstrip("\n") + "\n\n" + block.text()


def build(numbers: list[int], current: int) -> str:
    if len(numbers) < 2:
        return ""
    return "## Stack\n" + "".join(f"1. {'@ ' if number == current else ''}#{number}\n" for number in numbers)


def shape_problems(body: str) -> list[str]:
    """What is wrong with the block itself, whichever PR it is in (none when the body has no block)."""
    blocks = find_blocks(body)
    problems = []
    if len(blocks) > 1:
        problems.append(f"{len(blocks)} Stack blocks, want one")
    if not blocks:
        return problems
    block = blocks[0]
    if len(block.entries) < 2:
        problems.append("lists fewer than two PRs")
    if len(block.current) != 1:
        problems.append(f"{len(block.current)} entries marked with @, want exactly one")
    if len(set(block.numbers)) != len(block.numbers):
        problems.append("lists a PR twice")
    tail = [line for line in normalize(body)[block.end:] if line.strip() and not FOOTER.match(line)]
    if tail:
        problems.append(f"not the last section: '{tail[0].strip()[:60]}' follows it")
    return problems


def verify(body: str, pr: int, expect: list[int] | None = None) -> list[str]:
    problems = [f"Stack block: {problem}" for problem in shape_problems(body)]
    blocks = find_blocks(body)
    if not blocks:
        if expect is not None and len(expect) >= 2:
            problems.append(f"no Stack block, but the stack is {', '.join(f'#{n}' for n in expect)}")
        return problems
    block = blocks[0]
    if expect is not None and len(expect) < 2:
        problems.append("Stack block on a PR that is not stacked")
    if block.current != [pr]:
        problems.append(f"Stack block marks {block.current or 'no PR'} with @, want #{pr}")
    if expect is not None and len(expect) >= 2 and block.numbers != expect:
        problems.append(f"Stack block is {block.numbers}, the stack is {expect}")
    return problems


def run_gh(arguments: list[str], repo: str | None):
    command = ["gh", *arguments, *(["--repo", repo] if repo else [])]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command)} failed: {result.stderr.strip()[:200]}")
    return json.loads(result.stdout or "null")


def chain(pr: int, repo: str | None, default_branch: str, runner=run_gh) -> list[int]:
    """The stack of a PR from GitHub: bases down to the default branch, open PRs on its head branch up."""
    fields = "number,headRefName,baseRefName,state"
    below, seen = [], {pr}
    current = runner(["pr", "view", str(pr), "--json", fields], repo)
    head, base = current["headRefName"], current["baseRefName"]
    while base != default_branch:
        parents = [entry for entry in runner(["pr", "list", "--head", base, "--state", "open", "--json", fields], repo)
                   if entry["headRefName"] == base]
        if not parents:
            break
        if len(parents) > 1:
            raise RuntimeError(f"branch {base} has {len(parents)} open PRs")
        parent = parents[0]
        if parent["number"] in seen:
            raise RuntimeError(f"stack loops at #{parent['number']}")
        seen.add(parent["number"])
        below.insert(0, parent["number"])
        base = parent["baseRefName"]
    above = []
    while True:
        children = [entry for entry in runner(["pr", "list", "--base", head, "--state", "open", "--json", fields], repo)
                    if entry["baseRefName"] == head]
        if not children:
            break
        if len(children) > 1:
            raise RuntimeError(f"branch {head} has {len(children)} open PRs on top: {sorted(c['number'] for c in children)}")
        child = children[0]
        if child["number"] in seen:
            raise RuntimeError(f"stack loops at #{child['number']}")
        seen.add(child["number"])
        above.append(child["number"])
        head = child["headRefName"]
    return [*below, pr, *above]


def read(path: str) -> str:
    return sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()


def numbers_argument(value: str) -> list[int]:
    return [int(part) for part in value.split(",") if part.strip()]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("extract", "strip"):
        sub.add_parser(name).add_argument("body")
    merger = sub.add_parser("merge")
    merger.add_argument("saved")
    merger.add_argument("--from", dest="fetched", required=True)
    merger.add_argument("--pr", type=int)
    merger.add_argument("--repo")
    merger.add_argument("--base", default="main")
    builder = sub.add_parser("build")
    builder.add_argument("--prs", required=True, type=numbers_argument)
    builder.add_argument("--current", required=True, type=int)
    for name in ("chain", "verify"):
        sp = sub.add_parser(name)
        sp.add_argument("--pr", type=int, required=True)
        sp.add_argument("--repo")
        sp.add_argument("--base", default="main")
        if name == "verify":
            sp.add_argument("body")
            sp.add_argument("--expect", type=numbers_argument)
    try:
        arguments = parser.parse_args(argv[1:])
    except SystemExit as exit_:
        return 2 if exit_.code else 0

    if arguments.command == "extract":
        block = pick(read(arguments.body))
        if block is None:
            return 1
        sys.stdout.write(block.text())
        return 0
    if arguments.command == "strip":
        sys.stdout.write(strip(read(arguments.body)))
        return 0
    if arguments.command == "merge":
        fetched = read(arguments.fetched)
        if pick(fetched, arguments.pr) is None:
            built = ""
            if arguments.repo and arguments.pr:
                try:
                    built = build(chain(arguments.pr, arguments.repo, arguments.base), arguments.pr)
                except RuntimeError as error:
                    print(f"stack-block: {error}", file=sys.stderr)
            print("stack-block: no Stack block in the fetched body; " +
                  ("built it from GitHub" if built else "saved body unchanged"), file=sys.stderr)
            fetched = built
        sys.stdout.write(merge(read(arguments.saved), fetched, arguments.pr))
        return 0
    if arguments.command == "build":
        sys.stdout.write(build(arguments.prs, arguments.current))
        return 0
    try:
        if arguments.command == "chain":
            numbers = chain(arguments.pr, arguments.repo, arguments.base)
            sys.stdout.write(build(numbers, arguments.pr))
            return 0
        expect = arguments.expect
        if expect is None and arguments.repo:
            expect = chain(arguments.pr, arguments.repo, arguments.base)
        problems = verify(read(arguments.body), arguments.pr, expect)
    except RuntimeError as error:
        print(f"FAIL {error}")
        return 1
    for problem in problems:
        print("FAIL", problem)
    if not problems:
        print("OK stack block")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
