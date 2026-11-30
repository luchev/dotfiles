---
name: do
description: Universal work orchestrator — runs a task, ticket, issue or epic through 16 gated steps (research → plan → plan review → refactor → failing test → implement → verify → AI review → sync → PR → CI → findings → CI green → your review → team review → land) with fresh subagents on pinned models, loop-backs on every failure, parallel lanes for epics, and a ledger that survives compaction. Use whenever the user says "do N", "go N", "let's go on N", "work on <ticket/issue/epic>", "implement X", "next task", or "/do status", "/do resume", "/do reviewed", "/do land", "/do post-replies", or hands you anything to build, even if they don't say "skill". Also replaces /delegate and /work. Works in any repo; loads a matching `do-<name>` repo profile skill if one exists. Commit+PR always; merges only on "/do land".
allowed-tools: Bash(git:*), Bash(gh:*), Bash(python3:*), Bash(kill:*), Bash(mkdir:*), Read, Write, Edit, Glob, Grep, Agent, Skill
---

# /do — Work Orchestrator

`do` (main thread) is the only dispatcher. It runs each step through one fresh
subagent, gates it, and records every dispatch and state change in the ledger.
Subagents cannot spawn subagents; they load the step's skill and write files.
You coordinate; you never implement or fix findings yourself.
The main thread stays free for the user: every change, however small (a review request, a one-line
tweak), goes to a subagent and loops back to its owning step with a ledger row; never edit in the
main thread. Never relay a finding or recommendation as a bare line: always name the lane, PR, file
and who raised it (reviewer, bot, agent), so the user can place it.

## Arguments

| `$ARGUMENTS` | Action |
|---|---|
| `<task\|ticket\|issue\|epic>` | New run (or resume if a ledger for it exists) from step 1 |
| `<run\|lane> from <k> [--plan <file>]` | Re-enter at step k. `--plan`: copy file to `<lane>/plan.md`, mark 1–3 `skip` |
| `status` | Print the status table |
| `resume` | Re-read the ledger, continue every non-`done` lane |
| `reviewed <PR\|all>` | Lanes at step 14 (your review): mark 14 `done`, move to 15 (team review); the PR then waits on YOU to post it to the team's review channel (the agent never posts; it may draft the message). |
| `land <PR>` | Ask the merge method, then run step 16 for that lane (requires step 15 done) |
| `post-replies` | Dispatch do-coder + `review-reply` to post every drafted reply in `findings.md` with `reply-posted n` (human and bot threads), then set `y` |

`RUN` = ticket/epic key, issue number, or a slug of the task.

## Standing Rules

1. Every completed piece of work is committed and PR'd. Never merge without `/do land`.
2. TDD: the failing test is written and committed before the fix.
3. Simplest thing that works; match existing style; surgical changes; no speculative code;
   no type-safety escapes; no empty catch; bugfixes are minimal (never refactor while fixing).
4. Never `git add -A`; stage explicit paths. No AI attribution in commits, PRs or replies.
5. Run every test the change adds or touches before every push to GitHub, on the exact head being
   pushed, including tests CI skips or cannot run (integration, e2e, manual-flag tests): run them
   locally and record the command and result in the lane report. A push after any later commit
   (lint, rename, restack, review fix) reruns them on the new head. If a test cannot run locally,
   say why and what ran instead; never present a skipped test as verified.
5. Never `git stash` (shared across worktrees; use a WIP commit). Never `pkill -f` (kills your own shell).
6. Never amend, `rebase -i`, squash, fixup or force-rewrite existing commits. Rebasing a lane
   onto base or its parent in step 9 is allowed.
7. Commit order: failing test → fix → one commit per further major change.
8. A test you ship has been run. A test CI skips (integration/NIT, needs a flag or an environment)
   must be run locally before the PR or the PR says it was not run; before adding a test, check what
   already covers the behaviour (`test-audit`) and drop it if the unit tests do.
9. No evidence = not complete. Exit codes, test counts and artifacts in files are evidence;
   a subagent's "done" is not.
10. Never blocked, parked or deferred: every finding is FIXED (commit) or DISPROVED (evidence).

## Step 0 — Setup

1. Profile: a repo profile is a skill named `do-<name>` whose description names the repos it
   applies to (e.g. a remote URL pattern). If one matches `git remote get-url origin`, load it and
   apply its per-step overrides on top of this file. None matches → generic profile.
2. Task: generic → `gh issue view <N> --json title,body,labels,state` for a number, else the
   text. Profile → its step 0. Epic → one lane per child ticket (or per PR in plan.md's split).
3. Tracker status: when work on a ticket starts (new lane, not resume) set it In Progress; when its PR lands (step 16) set it Closed/Done. Status changes only, never comments. The profile supplies how; none → skip (GitHub issues close via the PR).
4. Ledger: create (see Ledger) or resume. A ledger naming a different run is not yours.
5. Generic discovery, once per repo, recorded in the ledger header as `gate:`:

| Signal | Gate |
|---|---|
| `AGENTS.md` / `CLAUDE.md` / `CONTRIBUTING.md` name commands | Those, verbatim |
| `Makefile` with test/lint targets | `make lint test` |
| `package.json` scripts | `typecheck`, `lint`, `test`, `build`, then `e2e` |
| `go.mod` | `go build ./... && go test ./<touched>/...` |
| `Cargo.toml` | `cargo check && cargo test` |
| `pyproject.toml` | configured linter, type checker, `pytest` |

   Also record `gate-focused:` (build + tests of the touched packages only) for steps 4–6; step 7 runs
   `gate:`. Without it, `gate:` applies everywhere.
   Also note CI jobs (`.github/workflows/`), commit style (`git log --oneline -10`).
6. Worktree per lane: `git pull --ff-only` on base first, then `wt-new <lane-branch>`
   (generic) or the profile's step 0. `git status --short` and `git log <base>..HEAD` are the live
   baseline: existing work is verified, not rebuilt.

## Steps

| # | Name | Agent + skill | Exit criterion | On failure → |
|---|---|---|---|---|
| 1 | research | do-coder + `research-codebase` | `research.md` exists | 1 |
| 2 | plan | do-planner + `plan` | `plan.md` with `refactor_needed:`, `tests:`, `commits:` and a `prs:` split that fits the PR Size Budget | 2 |
| 3 | plan review | architect (fresh) | `plan-review.md` says APPROVED | 2 (round 3: architect writes the corrected plan) |
| 4 | refactor | do-coder + `improve` (only if `refactor_needed: yes`, else `skip`) | gate green, refactor commit | 4 |
| 5 | failing test | do-coder + `tdd` `mode: red` | test fails for the stated reason; commit | 5 |
| 6 | implement | FRESH do-coder + `tdd` `mode: green` | test passes; test file unchanged since red SHA | 6 (rounds 4–5: do-coder-plus) |
| 7 | verify | do-coder + `verify` (+ `lint check-diff <base>`, zero violations) | full gate green, lint clean, `verify.md` | 6 code, 5 missing case, 2 plan wrong |
| 8 | AI review | do-reviewer + `review` (+ `lint check-diff`, + profile reviewers) | every finding fixed or disproved | 5 logic bug/test quality, 6 other |
| 9 | sync | do-coder + `rebase` | clean on base; no sibling conflict | 9 conflict, 7 if resolution changed semantics |
| 10 | PR | do-planner writes `pr-body.md`; do-coder publishes it verbatim (profile PR skill; generic: `publish`) | PR exists; body == `pr-body.md`, `scripts/check-pr-body.py` and `scripts/check-pr-size.sh` both exit 0 | 10 publish tooling problem, 6 real failure |
| 11 | CI | no LLM: background watcher started by `do` | watcher exit 0 with a non-empty pass list → 13 | → 12 |
| 12 | findings | do-planner + `review-reply` (do mode) triages | every item fixed or disproved | infra → 11 (no loop count); code → 6; missing test/coverage → 5 |
| 13 | CI green | `do` checks | CI exit 0 AND 0 unresolved threads | 12 |
| 14 | your review | the user (always before the team) | user issued `/do reviewed` | comments → step-12 routing |
| 15 | team review | you post it for review (Slack/channel), then team reviewers | required approvals present, no unresolved comments | comments → step-12 routing |
| 16 | land | do-coder + profile; `clean` | merged, children onto base, worktree removed, ticket Closed; user issued `/do land` | 16 |

Step notes:
- 3: architect gets `research.md` + `plan.md`; dispatch line 2 is `Read <abs>/skills/do/references/plan-review.md`
  (no skill). Same reference for rulings.
- 5/6: step 6 must be a new session, never the step-5 one. If `git diff <red-sha>..HEAD`
  touches the lane's test file, step 6 failed.
- 8: build the review package from the recorded last-reviewed head (`git diff <head>..HEAD`),
  never `HEAD~1`. First pass flags each bug class at every site; re-reviews cover only the
  diff since the last reviewed head and never repeat an addressed finding. Never pre-judge
  in the prompt ("don't flag X", "at most minor"). All findings of one review go to ONE fix dispatch.
- 11 generic: from the worktree (`gh` resolves the host from the cwd), in background, loop
  `~/.config/opencode/skills/do/scripts/ci-state.sh <PR> [--repo O/R]` every 60 s, writing each result to
  `<lane>/ci-<n>.md`, with the loop's PID in `<lane>/watch.pid`. It prints `STATE=GREEN|RED|PENDING|UNKNOWN`
  (exit 0/1/8/2): leave the loop on GREEN or RED; UNKNOWN (empty or unreadable output, no CI rows) = keep
  waiting and re-run, never green. Do not rely on `gh pr checks --json` (ignored on some hosts).
  Stop a watcher only with `kill $(cat <lane>/watch.pid)`. Profile: its step 11.
- 12: do-planner writes one `findings.md` row per CI failure, bot/review-tool thread or comment;
  `do` routes each by the table, then the flow re-runs forward. Infra vs real: a failure that reproduces locally or names changed code is real;
  otherwise re-run once as infra. Use `investigate-ci` for the failing job's logs.
- 13: unresolved threads = `gh api graphql` `reviewThreads { nodes { isResolved } }` count of `false`.
- 14/15: the user reviews first (14), only then the team (15); never skip 14. Comments from either are triaged like step 12;
  replies are DRAFTED into `findings.md`, the lane keeps moving. A loop-back from 14 or 15 replays forward through 14 again
  (the user re-reviews the new commits; `/do reviewed` clears it).
- 10 generic: user-visible change → boot the app, drive it to the feature state with the repo's
  selector convention, screenshot meaningful states, attach to the PR body, kill the dev server.
  Body: `Closes #N` one per line, then follow PR Description Rules below.
- 16: ask which merge method (never choose); generic `gh pr merge <PR> --<method> --delete-branch`;
  children restacked `--onto` base; `clean`; tracker updated.

## PR Size Budget

Small PRs, one concern each. A lane is one PR; a ticket that does not fit becomes several lanes, stacked.
- Budget per PR (added+deleted lines, BUILD files/locks/mocks/generated/docs not counted): production ≤ 150,
  total including tests ≤ 400, files ≤ 12. Overridable per repo with `MAX_PROD`/`MAX_TOTAL`/`MAX_FILES`.
- Step 2 splits the work into `prs:` before any code: each PR is one concern with its own tests, builds and
  passes alone, and is ordered so each depends only on earlier ones (stack parent = previous PR). Independent
  fixes (e.g. a bug fix in shared code that is not behind the new flag) are separate PRs against base, not
  stacked. A failing-test commit never lands alone: the red commit and its fix are in the same PR, red first.
- The plan reviewer (step 3) rejects a plan whose `prs:` exceed the budget or whose slices cannot build alone.
- Step 10 refuses to publish when `~/.config/opencode/skills/do/scripts/check-pr-size.sh <parent-or-base> HEAD`
  exits non-zero: go back to step 2 and split. If one test file is genuinely inseparable, the plan says so and
  the architect writes a ruling; otherwise no exceptions.
- Stacks: one worktree per stack, one branch per PR (parent = previous branch). Lanes record `parent`.

## PR Description Rules

The body describes the FINAL change, never the history. Short beats complete.
- Summary: 2–4 lines on why: the defect or need first, then what changes. No history, no "this PR introduces".
- Changes: ≤ 5 conceptual bullets (what the change is, not which lines or commits). No commit hashes or per-commit lists.
- Test Plan: omit the section when it would only say `Unit tests only.`. Include it only when something CI
  cannot show was actually done (manual run, a large flake-run, a captured request/response): then say exactly
  that, ≤ 3 lines. Never name tests, assertions, mutation checks, commands or pass counts; CI shows them.
- Revert Plan: omit the section when it would only say `Revert this PR.`. Include it only when something beyond
  a revert is needed.
- Sections in order: Summary, Intent, Changes, [Test Plan], [Revert Plan], Issue Links. The lint fails a body that
  carries `## Test Plan` with exactly `Unit tests only.` or `## Revert Plan` with exactly `Revert this PR.`.
- Issue Links: the bare ticket link, one per line, no `ref ` prefix.
- No sections or text on follow-ups, known gaps, merge order, tooling status or review history. Those go
  in a ticket, an epic note or a PR comment.
- Written once by do-planner into `<lane>/pr-body.md` from research/plan/diff, then linted
  (`~/.config/opencode/skills/do/scripts/check-pr-body.py <lane>/pr-body.md`; fix until exit 0). The publishing
  agent publishes the file verbatim and may not reword it. Later fix commits do NOT edit the body unless the
  final behaviour description changed. After any tool rewrites the body, restore `pr-body.md` and re-lint.
- Profiles may add required wording; the lint still applies. A profile may not re-add a trivial Test Plan or Revert Plan.

## Loop-back Rules

- No step starts while an earlier step has an open failure.
- Re-entering step k replays every step from k up to the lane's furthest step; step 8 then
  reviews only the change since the head it last reviewed.
- Every backward transition increments `loop` (infra re-runs of 11 do not).
- A finding is FIXED (commit) or DISPROVED (evidence file:line or command output → `findings.md`
  and a drafted reply). Never wait on a person for a finding.
- Every failed gate or verdict gets a signature in the Event line: failing check + first error line, with
  paths, SHAs, timestamps, durations and ids stripped. The same signature twice in a row, or 3 rounds
  without a passing gate = no progress → change something: more context, up a tier, split, or an
  architect ruling. Never re-ask the same model the same prompt.
- From loop 5 every re-entry needs a written architect ruling in `<lane>/ruling-<n>.md`.
- When a parent PR's head changes at step 10, each child goes back to 9 only if
  `git merge-base --is-ancestor <parent-head> <child>` fails.

## Auto-advance

No lane waits on the orchestrator. Only two steps wait, and only for a person: 14 (your review) and
15 (team review). Everything else moves on its own, in this order, every time anything wakes you
(agent return, CI result, timer):
1. For every lane whose current step's exit criterion is met, dispatch the next step now.
2. For every lane with a CI or bot finding (review bot, lint, red check), dispatch the fix now: fixed
   or disproved, never queued behind another agent. Restack children after.
3. Lanes on the same branch stack are serialized, and that is the only reason one may wait: it
   waits on its parent's agent, not on you. Say nothing about it.
Never end a turn with a lane that could advance and has no agent running or CI pending.

## Questions and Continuous Execution

Do not check in between steps; no "should I continue?", no progress recaps. Stop only for:
- ONE batched pre-flight question at step 2, scope ambiguity only (other lanes keep running);
- the merge-method question on `/do land`;
- completion — print the status table and report.

## Escalation Tiers

| Situation | Dispatch |
|---|---|
| Rounds 1–3 of a step | resume the same subagent session (sessionID from the ledger event) with the findings verbatim |
| Rounds 4–5, or no progress after 3 | fresh do-coder-plus: "a prior implementer attempted this N times; read `<lane>/` for what was tried" |
| NEEDS_CONTEXT | supply the missing input, same agent |
| Too large | split into separate commits/lanes via a plan update (back to 2) |
| Loop ≥5 | architect ruling first, then dispatch per ruling |

## Models

Agent files pin the model; always dispatch by agent name, never inherit the session model.

| Role | Agent | Model |
|---|---|---|
| Implementer (steps 1, 4–7, 9, 10, 16) | `do-coder` | anthropic/claude-sonnet-5-5 |
| Escalation implementer | `do-coder-plus` | anthropic/claude-opus-5-5 |
| Planner, findings triage (2, 12) | `do-planner` | anthropic/claude-opus-5-5 (edits only `.do/`) |
| Reviewer (8) | `do-reviewer` | openai/gpt-6.1-sol (cross-family; edits only `.do/`) |
| Plan gate, rulings (3) | `architect` | anthropic/claude-opus-5-5 (read-only) |

Turn count beats token price: the cheapest model often takes 2–3× the turns and costs more,
so mid-tier (do-coder) is the floor for all coding. Design judgment or a stuck loop →
do-coder-plus. Keep implementer and reviewer in different model families. Model ids go stale:
if a dispatch fails on an unknown model, look up the current id (`models` tool) and fix the agent
file. User override ("use gpt for the coder") → dispatch the agent pinning that model.

## Parallelism

- One lane: `do` dispatches it directly.
- More than one lane (epic, several PRs): load skill `orchestrate-agents` as a rulebook.
  Each lane has its own worktree; ≤1 subagent per lane at a time; ≤4 coder subagents at once
  across lanes. `do` is the only writer of `ledger.md`; lanes write only in their lane dir.
- Stacked lanes record `parent`; restacks happen in step 9 only.
- Background agents die on a machine/server restart and cannot be observed. Every dispatch prompt
  names a liveness log (`<run dir>/progress/<group>.log`) the agent appends `date +%T <milestone>`
  to after each milestone. To check "is work proceeding": read the logs, `git log`/worktree mtimes
  and `ps`; no new line for 10+ minutes and no process = dead, re-dispatch from a clean state.
  Agents that run at the same time never share a worktree.

## Dispatch Prompt Template

The prompt contains ONLY these lines. Diffs and logs never enter your context; artifacts are files.

```
1. <lane> step <k> <name> — run <RUN>, loop <n>.
2. Load skill `<id>` (skill tool; fallback read <abs path>/SKILL.md).
3. Worktree: <abs worktree path>
4. Inputs: <abs .do/<RUN>/<lane>/...> (and red SHA / last-reviewed head where relevant)
5. Output: <abs .do/<RUN>/<lane>/<artifact>>
6. Gate: <`gate-focused:` for steps 4–6, `gate:` for 7, from the ledger header / profile>
7. Return only: status DONE|NEEDS_CONTEXT, commit SHAs, one-line test summary.
```

Skill fallback paths: personal `~/.config/opencode/skills/<id>/SKILL.md`; other
skill locations the profile names.

After every return: check the exit criterion against the artifact and `git log` yourself,
then write the ledger. DONE without evidence in the artifact = failure of that step.

## Ledger

Root: `$(git rev-parse --path-format=absolute --git-common-dir)/../.do/<RUN>/`.
Add `.do/` to `.git/info/exclude` (`grep -qxF '.do/' … || echo '.do/' >> …`), never `.gitignore`.

`ledger.md`:

```
# do ledger — run: PROJ-123 — profile: <name|generic> — base: main
gate: <commands>
gate-focused: <commands>
| lane | ticket | PR | parent | branch | worktree | step | status | loop | head | pubhead | note |
|---|---|---|---|---|---|---|---|---|---|---|---|
| L1 | PROJ-124 | 212345 | - | user/PROJ-124 | .worktrees/PROJ-124 | 11 | wait | 2 | a1b2c3d | a1b2c3d | 3 pending |
## Events
2026-11-18T10:02Z L1 11→6 loop 2: go-coverage failed pkg/x [sig: coverage pkg/x below threshold] (L1/ci-2.md)
```

- `status` ∈ `run` | `wait` | `fix` | `done` | `skip`; steps 14 and 15 stay `wait` until their exit criterion holds.
- `head` = lane HEAD after the last step; `pubhead` = HEAD last published to the PR
  (refuse to publish when HEAD == pubhead).
- Per-lane dir `<lane>/`: `research.md plan.md plan-review.md verify.md review-<n>.md
  findings.md pr-body.md ci-<n>.md watch.pid` (+ `ruling-<n>.md`).
- `findings.md` rows: `id | source | FIXED/DISPROVED | commit-or-evidence | reply-posted y/n`.

Write the ledger:
- before each dispatch: row `step`/`status run`, Event `<lane> <k> dispatch <agent> <sessionID>`;
- after each return: `head`, `status` (`done` → next step `run`; failure → `fix`), Event with SHAs;
- on every loop-back: `step` = target, `loop`+1, Event `<lane> <from>→<to> loop <n>: <reason> (<artifact>)`;
- on waits (11, 14, 15): `status wait`;
- on publish: `PR`, `pubhead`.

Resume (`/do resume`, after compaction, or a new run whose ledger exists): trust the ledger and
`git log` over recollection. Before dispatching a row's step, if its output artifact exists and its
recorded commit is in `git log`, mark it `done` and advance instead of re-running. Running
watchers: `kill -0 $(cat watch.pid)` alive → keep waiting, dead → re-run step 11.

## Status Table

Status lives on the Work Board, not in chat. Do not print the table (or any per-lane progress)
into the conversation unless the user asks for it in that message. Chat gets only what needs the
user: a decision, a question, a step-14/15 gate, or a failure the agents cannot resolve; one or two
lines. The ledger writer pushes every change to the board. Until the board shows streams, say
nothing and do not substitute chat updates; only tell the user once if the board is behind.
Never print the table in chat, not even when asked "status": answer in one line (what needs the
user, if anything) and point to the board. `/do status` and `/do status you` do the same.

First line (roll-up): `**Epic <RUN> · <n> lanes: <count> in <step name>, ...**`, grouped by step name,
in step order, omitting zero counts, using the step names below, e.g. `1 in team review · 2 in your review`.

| Ticket | Title | State | Assignee | Details |
|---|---|---|---|---|

- **Ticket**: key linked to the tracker (profile supplies the URL). One row per lane, sorted by ticket.
- **Title**: the PR title (or the task title before step 10).
- **State**: `<step>/16 <name>`, nothing else: no status word, no loop count, no progress bar.
  Names: 1 research, 2 plan, 3 plan review, 4 refactor, 5 failing test, 6 implement, 7 verify,
  8 AI review, 9 sync, 10 PR, 11 CI, 12 findings, 13 CI green, 14 your review, 15 team review, 16 land.
  Example: `14/16 your review`, `15/16 team review`.
- **Assignee**: who holds the next move; never blank: an agent with its model (`do-coder (Sonnet)`),
  `CI`, **you** (step 14), `team reviewers` (step 15), or `waiting on #<parent PR>` (stack parent).
- **Details**: always starts with the full PR link `[#N](url)` (stacked: also `stacked on [#M](url)`);
  then the CI state (green / red with count / pending / unknown, never unknown shown as green),
  the next action in one clause (`/do reviewed <PR>`, `/do land` once approved, ...), and any caveat.

The ledger keeps `loop` (escalation tiers and architect rulings use it) but it is never displayed.
Loop-backs print once as an event line under the table: `<ticket> <from>→<to>: <reason>`.

## Completion

Lane `done` after step 16. Run done when every lane is `done` or `skip`: print the status table,
report merged PRs and anything disproved with its evidence. Delete `.do/<RUN>/` only after the
user confirms; git history is the record.
