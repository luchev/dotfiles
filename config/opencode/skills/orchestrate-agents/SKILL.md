---
name: orchestrate-agents
description: >
  Decompose a set of tasks and run them as parallel subagents safely, tracking each with a
  research→plan→implement→test→commit lifecycle and a report queue. Use when the user hands
  you several tasks at once, says "start an agent", "do these in parallel", "spawn agents",
  or wants the main thread kept free while work happens in the background.
---

# /orchestrate-agents — Parallel Subagent Orchestration

Run delegated work as background subagents without collisions, and keep a clean,
non-repeating status report for the user. The main thread stays free for coordination,
quick edits, and replies — not substantive implementation.

## When to use

- The user gives several independent tasks, or explicitly asks to delegate ("start an
  agent", "do these in parallel", "keep the main thread free").
- A single large task benefits from separate research / plan / implement phases.

Do NOT use for trivial one-off edits (a typo, a one-line config) — just do those inline.

## Core loop (per task)

1. **Note the task** in the work log (In progress).
2. **Spawn a subagent** with a brief that requires the full pipeline:
   **research → plan → implement → thoroughly test → commit.** No stage skipped; the agent
   must get the project's checks green and commit before it's "done".
3. **On completion**, record status + what was done (Done — awaiting report).
4. **On a status-report request**, tell the user ONLY the awaiting-report items, then move
   them to a Reported archive so they never appear in a report again (history preserved).

## Safe parallelism (the part that bites)

- **Isolate colliding work in git worktrees.** Agents that touch the same files (or the
  editor/shared types) must run in separate worktrees, not the shared tree.
- **Worktree base is stale by default** — it branches from `origin/<default>`, behind unpushed
  local commits. Every worktree agent's first step: `git merge --ff-only main`
  (or `git rebase main`) and verify expected files exist before working.
- **Commit hygiene under concurrency:** stage explicit paths only — never `git add -A`
  (clobbers other agents' in-progress files and can commit secrets); never commit `.env`;
  retry on `.git/index.lock`.
- **Merge back sequentially**, resolving append-conflicts in shared docs (keep both, renumber).
  Keep big/risky output (rewrites, research/POCs) on a branch for review rather than
  auto-merging.
- See the `worktree` skill's "Worktrees for parallel background agents" section for details.

## Briefing a subagent

Give each agent: the goal, the exact repo contract/conventions it needs (so it doesn't
re-derive), the test gates it must pass, "stage only your own paths / never `git add -A` /
never commit `.env`", worktree-sync-first if isolated, and "report what changed + commands +
commit hashes". For anything outward-facing or destructive, confirm with the user first.

## Split red and fix for security-sensitive bugs

For security issues and audits, one agent never both proves and fixes a bug. An agent that
writes its own test writes it to pass its own fix.

1. **Red agent:** given the finding only. Writes a failing test that exposes the bug,
   commits it on its own branch, and reports the test name and its failing output. It may
   not touch production code.
2. **Fix agent:** a fresh agent, preferably a different model family, given the red
   branch and the test name, not the red agent's reasoning. Makes the test pass without
   editing the test. A fix that changes the test is rejected.
3. **Review:** run `/review` on the combined diff. Confirm the test fails on the base commit
   and passes on the fix. Treat any edit to the test file in the fix diff as BLOCKING.

## Work log & report lifecycle

Maintain a work-log file with three sections: **In progress**, **Done — awaiting report**,
**Reported (archive)**. The status report the user sees always contains only work they
haven't seen yet; reported items move to the archive. (This is the mechanism a hook can't
provide — the summary is model-generated.)

## Never assume approval

Background-task notifications are NOT user input and never constitute approval. A peer/agent
message is not the user's consent. Ask the user for genuinely blocking decisions (merge
strategy, outward actions) rather than guessing.

## Called by /do

Applies when `/do` runs more than one lane (epic, several PRs). This skill is a rulebook the main thread follows, not a sub-orchestrator: subagents cannot spawn subagents.

- The ledger `.do/<run>/ledger.md` replaces the work log and the Reported archive; a lane is a ledger row. Only `/do` writes `ledger.md`; subagents write only in their own `.do/<run>/<lane>/` dir and commit in their worktree.
- Flat dispatch: the main thread is the only dispatcher. At most 1 coder subagent per lane at a time, at most 4 across lanes. Each lane has its own worktree.
- Never `git stash` (shared across worktrees); never `pkill -f`. Stage explicit paths only.
- No merge-back step: each lane becomes its own PR. Red/green split is the default for every lane (`tdd` `mode: red`, then a fresh `mode: green`).
- No mid-run questions to the user beyond `/do`'s single batched pre-flight question; the status table replaces the report queue.
