---
name: clean
description: Clean up worktrees and branches. Without args, cleans only the current worktree/branch. With "all", fetches main, rebases all active worktrees, removes the merged ones, then sweeps every local branch that has no worktree. With "branches", runs only that branch sweep.
---

# /clean — Clean Up Worktrees and Branches

## Argument Parsing

- (empty) — single mode: current worktree/branch
- `branch-name` — single mode: target a specific branch
- `all` — full mode (worktrees) **followed by branch mode (every other local branch)**
- `branches` — branch mode only: sweep local branches that have no worktree

## Ownership Rule

Only remove worktrees this setup created — those whose path is under
`.worktrees/` or `worktrees/`. Anything else in `git worktree list` belongs to
the host environment (an IDE, a sandbox, a session harness) and is left alone
even when its branch is merged. Report it instead:
`"<path> is merged but externally managed — leaving in place."`

---

## Single Mode

### S1: Identify target

```bash
# No args: use current worktree/branch
git rev-parse --show-toplevel  # → WT_PATH
git branch --show-current      # → BRANCH
```

Stop if `BRANCH` is `main`/`master`. Verify worktree path exists.

### S2: Check merged / abandoned

```bash
git fetch origin main
git log HEAD ^origin/main --oneline  # empty = merged — but NOT for squash merges, see below
gh pr view --head "$BRANCH" --json state,mergedAt \
  --jq '"state=\(.state) merged=\(.mergedAt // "null")"' 2>/dev/null
```

- **Merged**: log is empty
- **Abandoned**: PR state=CLOSED, mergedAt=null
- **Neither**: print status and stop

**Where the forge squash-merges, both of those signals lie.** A squash-merge creates a
brand-new commit on main, so the branch's own commits are never ancestors of it:
`git log HEAD ^origin/main` stays non-empty forever, and the PR reports
`state=CLOSED, mergedAt=null` — identical to an abandoned PR. Judging by those alone
marks every landed branch "abandoned" and every branch "unmerged" at the same time.

Prove it from main's history instead, by the PR number the squash commit carries:

```bash
PR=$(gh pr list --head "$BRANCH" --state all --json number --jq '.[0].number')
git log origin/main --oneline --grep="(#$PR)" | head -1   # non-empty = landed
```

Non-empty → landed. Empty **and** PR CLOSED → genuinely abandoned. Empty and PR OPEN →
still in flight, leave it alone.

**The PR number is the only authority — never the commit subject.** Matching the branch
tip's subject against main's subjects looks equivalent and is much cheaper, but a
subject edited during review (a renamed ticket, a reworded summary, a squash message
rewritten in the forge UI) lands under a different subject. In one sweep of 43 branches,
3 of the 23 landed branches were invisible to subject matching and would have been
reported as unmerged. Subject matching is a prefilter at best; resolve every candidate
by `(#PR)`.

### S3: Check uncommitted changes

```bash
git -C "$WT_PATH" status --short
```

Ignore git-internal files: `AUTO_MERGE`, `COMMIT_EDITMSG`, `FETCH_HEAD`, `HEAD`, `MERGE_RR`, `ORIG_HEAD`, `commondir`, `gitdir`, `index`, `index.lock`, `logs/`. If real changes remain, show the diff and stop — do not remove. Removal of a dirty worktree is a data-loss action: it happens only after the user, having seen the diff, asks for it in so many words.

### S4: Re-point stacked children

```bash
git for-each-ref --format='%(refname:short) %(upstream:short)' refs/heads \
  | awk -v b="$BRANCH" '$2 == b {print $1}'
# Find grandparent (fallback: main):
git branch --format='%(upstream:short)' --list "$BRANCH"
# Re-point each child before deletion:
git branch --set-upstream-to=main <child>
```

### S5: Remove

```bash
REPO_ROOT=$(git -C "$WT_PATH" rev-parse --show-superproject-working-tree 2>/dev/null \
            || git -C "$WT_PATH" rev-parse --show-toplevel)
cd "$REPO_ROOT"
git worktree remove "$WT_PATH"
git worktree prune
git branch -d "$BRANCH"          # see below when this refuses
```

---

## Full Mode (`/clean all`)

### A1: List worktrees

```bash
git worktree list --porcelain
```

Skip the main/primary worktree (branch=main/master). Record `(path, branch)` for each remaining.

A **detached-HEAD worktree under `.worktrees/`** has no branch, so it falls out of every
branch-keyed check below — it is ours, but it is invisible. Do not drop it silently:
list it in the A5 report as `detached — cannot prove merged, review manually` and leave
it in place.

### A2: Rebase all

Invoke `/rebase all`. Wait for completion.

### A3: Check merge / abandoned status

For each worktree, use the S2 method — the PR number grepped out of main's history.
The ancestry check and `mergedAt` are both wrong under squash-merge:

```bash
PR=$(gh pr list --head "<branch>" --state all --json number --jq '.[0].number')
git log origin/main --oneline --grep="(#$PR)" | head -1   # non-empty = landed
gh pr view "$PR" --json state --jq .state                 # CLOSED + not on main = abandoned
```

This is one `gh` call per worktree against a remote API — with a dozen worktrees it runs
for minutes. Start it in the background and keep working; do not report any worktree's
status until the whole sweep has returned.

**Never run `git log origin/main --grep` once per branch on a monorepo.** Each
invocation walks the entire history: measured at ~30 s per branch against a 3.9M-commit
main, so 43 branches is ~20 minutes. Dump main's subjects once and match locally —
45 s total for the same answer:

```bash
git log origin/main --format='%s' > /tmp/main_subjects.txt   # once per sweep
grep -m1 -F "(#$PR)" /tmp/main_subjects.txt                  # per branch, instant
```

### A4: Check uncommitted changes

Same ignore list as S3. Treat worktree as clean if only git-internal files appear.

### A5: Report

| Worktree Path | Branch | Rebased? | Merged? | Abandoned? | Clean? |
|---|---|---|---|---|---|

If no merged/abandoned worktrees: "Nothing to clean up." and stop.

### A6: Confirm

```
Found N worktree(s) ready to remove:
  - /path (branch: name) — merged
  - /path (branch: name) — abandoned (PR closed, not merged)

Remove all of them? (yes / select / skip)
```

For dirty merged/abandoned worktrees: show diff and ask separately. Do NOT remove active (unmerged) worktrees.

### A7: Remove

```bash
git worktree remove <path>   # if this fails, report why - never force
git worktree prune
```

**One command per worktree, clean ones first.** Guard rails reject the whole shell
invocation, not the offending clause: batching a `--force` removal (or any discard) in
with the clean ones means the hook kills the clean removals too, and you re-issue
everything. Run the removals that are certain to be allowed first, each on its own, then
handle anything needing a discard separately.

If a discard is blocked after the user has already approved it — the hook refuses
`--force`, the permission layer refuses `git checkout -- <file>` — **stop and hand the
user the commands.** Do not go looking for a third path to the same effect (editing the
file back by hand, `git restore`, deleting the directory). Two guards firing on one
action is the signal to ask, not to route around.

### A8: Delete branches + re-point children

Same re-pointing logic as S4 for each branch, then:
```bash
git branch -d <branch>   # do NOT delete remote branches
```

**`-d` refuses a squash-merged branch, and `-D` is banned.** Git only counts a branch as
merged when its commits are ancestors of main, which a squash-merge never makes them, so
`-d` reports "not fully merged" on exactly the branches you just proved landed. `-D` is
blocked by the dangerous-git hook and by the standing no-`--force` rule.

Remove the worktree, leave the local branch, and tell the user — a stale local branch is
inert. Print the one command they can run themselves, and let them decide:

```
Worktrees removed. These local branches remain (squash-merged, `-d` refuses them):
  git branch -D <branch> <branch> ...
```

### A9: Summary

```
Cleaned up N worktree(s):
  - /path (branch: name) — worktree removed, local branch deleted
  - /path (branch: name) — ... re-pointed child → grandparent
```

---

## Branch Mode (`/clean branches`, and automatically after `/clean all`)

Full mode only ever sees branches that still have a worktree. Branches whose worktree
was already removed, and branches that never had one — review checkouts of other
people's PRs, scratch stack parents, squash-landed stack members — are unreachable by
it. Worse, **A8 manufactures them**: it removes the worktree, leaves the squash-merged
branch behind because `-d` refuses it, and prints a `git branch -D` line that nobody
runs. Branch mode is the sweep that collects them.

### B1: Enumerate branches with no worktree

```bash
git worktree list --porcelain \
  | awk '/^branch /{sub("refs/heads/","",$2); print $2}' > /tmp/wt_branches.txt
git for-each-ref --format='%(refname:short)' refs/heads \
  | grep -vxFf /tmp/wt_branches.txt | grep -vx main > /tmp/orphan_branches.txt
```

### B2: Classify each one

Dump main's subjects once (see A3), then per branch:

```bash
PR=$(gh pr list --head "$b" --state all --json number --jq '.[0].number')
grep -m1 -F "(#$PR)" /tmp/main_subjects.txt      # non-empty = LANDED
gh pr view "$PR" --json state --jq .state        # CLOSED + not on main = ABANDONED
```

| Outcome | Verdict |
|---|---|
| `(#PR)` on main | **LANDED** — dead, safe to delete |
| PR CLOSED, not on main | **ABANDONED** — dead, safe to delete |
| PR OPEN | **ALIVE** — leave alone, no exceptions |
| No PR at all | **UNKNOWN** — see B3 |

### B3: Branches with no PR

Two different things look identical here, and only one is dead:

- **A review/scratch checkout of someone else's PR** (`pr-NNNNNN-review`, `prNNNNNN`,
  `pr-NNNNNN-tmp`). The number in the *branch name* is the PR; grep main for `(#NNNNNN)`.
  Landed → the checkout is dead.
- **Your own unpublished work** — a wip branch, a stack parent you never pushed. There is
  no PR because it was never published. This is unpushed work and it is **never**
  auto-deleted. List it and let the user decide.

### B4: Report and delete

Report LANDED / ABANDONED / ALIVE / UNPUBLISHED as four separate groups with the proof
for each dead one (the squash commit, or the closed PR number). Ask before deleting.

`git branch -d` refuses squash-merged branches and `-D` is banned by the standing
no-`--force` rule, so **print the command and let the user run it** — exactly as A8 does:

```
These branches are provably dead (landed or abandoned). `-d` refuses squash-merges:
  git branch -D <branch> <branch> ...
```

---

## Common Rationalizations

| Excuse | Reality |
|---|---|
| "The PR is up, so the worktree is clutter" | Review feedback gets fixed in that worktree. It stays until the work lands. |
| "This other worktree looks stale, clean it too" | Only `.worktrees/`/`worktrees/` paths are ours. The rest belong to the host. |
| "`git log HEAD ^origin/main` is empty, obviously merged" | It is also empty for a branch that never had commits. Check the PR state too. |
| "`git log HEAD ^origin/main` is non-empty, so it is unmerged" | Under squash-merge it is non-empty for landed branches too. Grep main for `(#PR)`. |
| "PR says CLOSED with mergedAt null, so it was abandoned" | That is also exactly what a squash-merge looks like. Grep main for `(#PR)`. |
| "The sweep has printed most rows, I can report now" | A partial scan is not a result. Wait for every row before saying anything. |
| "`-d` refused, so use `-D`" | `-D` is banned. Leave the branch, print the command, let the user run it. |
| "The uncommitted changes are probably junk" | Show the diff and stop. You do not know what is in it. |
| "`git worktree remove` failed, so force it" | A failing remove means state you have not accounted for. Diagnose it. |
| "Delete the remote branch too, it is merged" | Never. Remote branch deletion is the forge's job or the user's. |
| "The child branch will find its own parent" | It will not. Re-point children before deleting the parent, or the stack breaks. |
| "`/clean all` covered everything" | It covered worktrees. Branches without one are the bigger pile, and A8 keeps adding to it. Run branch mode. |
| "The subject isn't on main, so it never landed" | Subjects get reworded during review. Resolve by `(#PR)`, not by subject. |
| "No PR, so it's scratch — delete it" | No PR can also mean never published. Unpushed work is never auto-deleted. |
| "`git log origin/main --grep` per branch is fine" | On a monorepo that is ~30 s each. Dump subjects once, match locally. |
