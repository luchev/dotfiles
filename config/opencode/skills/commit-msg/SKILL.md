---
name: commit-msg
description: Generate a git commit message from branch changes and git history. The body doubles as a PR description (works directly with `gh pr create`). Amends the latest commit or creates an empty placeholder. Does not push or publish.
allowed-tools: Bash(git:*), Bash(gh api:*), Bash(awk:*), Read
---

# /commit-msg — Generate Commit Message

Generates a commit message whose body also works as the PR description (e.g. `gh pr create --fill` reads the commit body). **Never pushes.**

## Argument Parsing

- (empty) — auto-detect issue context from `TICKET.md` if present
- `<ISSUE-ID>` — reference this issue in the body
- `--amend` — force amend mode
- `--empty` — force empty-commit placeholder

`ISSUE=[A-Z]+-[0-9]+` (or any tracker id), `FORCE_AMEND`, `FORCE_EMPTY`.

## Step 1: Analyze changes

```bash
git diff @{u}...HEAD  # fallback: git diff origin/main...HEAD
```

Identify changed files, packages, scope, and overall impact.

## Step 2: Learn from git history

```bash
git log -n 20 --no-merges \
  --pretty=format:"COMMIT_START|%h|%as|%s%n%b" \
  -- "$(git diff @{u}...HEAD --name-only 2>/dev/null | head -1 | awk -F/ 'NF>2{OFS="/"; NF-=2; print}' || echo '.')" \
  | awk -v RS='COMMIT_START' 'length() > 200'
```

Match the tone, verbosity, and technical detail of recent commits.

## Step 3: Load issue context (optional)

```bash
test -f TICKET.md && cat TICKET.md
```

If an issue ID is found (argument or `TICKET.md` first line), use it for the "why" and reference it in the body. No external fetch — work from the local file and the diff.

## Step 4: Write the commit message

**Golden rule: the reader is a busy reviewer who will also read the diff. Write only what the diff cannot tell them — mainly *why*.**

**Hard budget — a message over this is a bug in the output:**
- Body: **≤ 12 lines total**, including blank lines and headings.
- Opening: **1–3 sentences**, no heading above it.
- Bullets: **≤ 5**, one line each, ≤ 120 chars.
- Total body ≤ ~120 words.

**Subject:** ≤72 chars, imperative, no period, no issue prefix.

**Body — this shape, nothing else:**
```
Why this change is needed, and what it does. 1-3 sentences.

- Non-obvious decision or gotcha (only if the diff doesn't show it)
- Verified: <command that was run>

<ISSUE-ID>
```
Drop the bullet list entirely when there is nothing non-obvious. Drop the issue
line when there is no issue. Headings (`## Intent`, `## Changes`, `## Test Plan`)
are **not** used — the shape above is already scannable.

**Never include:**
- Evidence dumps: backtest tables, per-zone/per-host numbers, log excerpts, metric peaks. State the conclusion ("thresholds don't hold outside the OCI zones") and let the reviewer ask. `/publish` attaches test output to the PR in a collapsed `<details>` block; long evidence a reviewer needs goes there too, never in the commit.
- Historical narrative: what a previous PR/diff did, how the code got here, quotes from old descriptions. One clause max if it's the actual reason.
- Follow-up work not in this change. That belongs in a ticket or the PR comments.
- Justification of choices nobody disputed, or restatement of what a bullet already said.
- Padding phrases ("This PR introduces…", "In order to…", "As part of…"), and the issue title verbatim.

**Include:** the reason the change exists, and any decision a reviewer could
reasonably get wrong on their own. Everything else is in the diff.

**Lead with the defect, not the mechanism.** For a bug fix the first clause says what
goes wrong for a user or an operator ("reports a converged rollout as failed"); the
mechanism follows. A body that opens on internals reads as a refactor, and a reviewer
skimming the list cannot tell it is a fix at all.

> Step 2's "match the tone of recent commits" applies to vocabulary and
> formatting only. Never inherit another commit's verbosity — this budget wins.

### Step 4b: If the repo's publish tooling parses field labels

Some publish tooling builds the PR description by parsing the commit message for **field
labels** rather than taking the body verbatim. Under that tooling an unlabelled prose body
is silently discarded and the PR ships with only its subject line. Keep everything above —
the budget, the why-first opening, the bullets — but wrap it in the labels:

```
<subject>

Summary:
<the 1-3 sentence opening, then the bullets>

Test Plan:
<what was run to verify; omit the "- Verified:" bullet above when using this>

Issues: <TRACKER-KEY>
```

Use the tracker's fully-qualified key, not a bare id — the field is usually what makes the
reference render as a link. Do not write literal `##` headings; this tooling adds them.

Detect this case from the repo's own publish workflow and conventions; the exact label
names are per-tool. Elsewhere, use the unlabelled shape above.

### Step 4c: When the change is about ordering, draw it

A race, a stale read, two counters sampled at different instants — prose makes the reader
rebuild the interleaving in their head, and they will rebuild it wrong. Draw the lanes
instead. This is the one place a fenced block beats sentences, and it **replaces** the
prose it would have taken, so the budget above still holds.

Two lanes and one event row. Each lane is "counted / true" (`█`) until it stops, then
"not" (`╌`). Mark where each value is sampled. The gap between the lane ends is the bug:

```
            t0     t1     t2     t3     t4     t5
                   walk   ack    read   check  decr
 patch on   ██████████████┐
 client                   └╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌  no outstanding patch
 counted    ███████████████████████████████████┐
 in Pending                                    └╌╌  decremented
                          ├─────── skew ───────┤
                                 ▲      ▲
                                 │      └ recheck → ExcludedPending = 0
                                 └ read ──────────→ Pending         = 2
```

Pair it with a before/after row when the consequence is arithmetic — the diagram says why
the numbers disagree, the table says why that mattered:

```
             Count  Pending  ExclCount  ExclPending │ tracked  │ buckets
  observed     4       2         3           0      │  1 /  2  │ v1:0  pending:2  failed:1
  with cap     4       2         3           0      │  1 /  1  │ v1:0  pending:1
```

Rules: fixed tick spacing, every marker on a tick column — verify with
`awk '{printf "%3d  %s\n", length, $0}'` before committing, because a diagram that is one
column off is worse than no diagram. It will not reflow on a phone.

**Label lanes with the state, not a paraphrase.** `outstandingPatches (map on coordinator)`
beats "patch on client" — the reader can go find it. Tag each lane with the function that
consults it. Two failure modes to avoid, both hit in review: packing differently-named
numbers behind a slash (`1 / 2`), and drawing arrows at two ticks when the disagreement is
between the *lanes*, not between the *times*.

### Step 4d: Linking identifiers inside the diagram

Markdown is inert inside a ```` ``` ```` fence, so the names cannot be links there. An HTML
`<pre>` keeps the monospace layout **and** parses `<a>`; the host's sanitiser allows both
(it only adds `rel="nofollow"`). Anchor tags render at zero width, so alignment is
unaffected.

```html
<pre>
 <a href="...stream_coordinator.go?L164">outstandingPatches</a>   ██████████████┐
</pre>
```

Pin every link to an immutable revision the code host has actually indexed, and re-read each
cited line **at that revision** — not at HEAD — since your own change may add lines above it.
Then render-check the whole body before pushing:

```bash
gh api --method POST /markdown -f mode=gfm -f text="$(cat body.md)"
```

Confirm the anchor count and that the columns survived. Reading the body back after pushing
(`gh pr view <n> --json body`) is the second check.

## Step 5: Determine mode

```bash
git log @{u}..HEAD --oneline 2>/dev/null | wc -l
```

- Count 0 or `FORCE_EMPTY` → empty-commit
- Count ≥1 or `FORCE_AMEND` → amend

## Step 6: Apply

```bash
git commit --amend -m "<message>"        # amend mode
git commit --allow-empty -m "<message>"  # empty-commit mode
```

Print: `Applied in <mode>. Commit: abc1234  <subject line>`
