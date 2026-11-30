---
name: rebase
description: Rebase branch(es). No args or a branch name rebases the current branch against its upstream with AI conflict resolution. Pass "all" to rebase all worktrees in dependency order (topological sort, parents before children, cascades failures).
---

# /rebase — Rebase Branch(es)

- (empty) → rebase current branch against its upstream
- `all` → rebase all worktrees in topological order

---

## Single Branch

### Step 1: Determine branch and upstream

```bash
git branch --show-current
git rev-parse --abbrev-ref @{u} 2>/dev/null  # fallback: origin/main
```

Print: `Rebasing <branch> against <upstream> …`

### Step 2: Fetch + rebase

```bash
git fetch origin
git rebase <upstream>
```

If exit 0 → done. If non-zero → apply **[Conflict Resolution]** below.

### Step 3: Report

```
Rebase complete.
  <branch>  rebased against <upstream>  [N conflicts auto-resolved]
```

---

## All Worktrees

### A1: List worktrees

```bash
git worktree list --porcelain
```

Parse `(worktree_path, branch)` per stanza. Record `REPO_ROOT` (first stanza), `MAIN_WT_PATH`. Skip bare / detached-HEAD / primary worktree from loop.

### A2: Collect upstreams

```bash
git for-each-ref --format='%(refname:short) %(upstream:short)' refs/heads \
  | grep -v '^main ' | grep -v '^master '
```

Build `UPSTREAM[branch]`. Branches with no upstream: skip with `WARNING: <branch> has no upstream — skipping.`

> **Note**: Use `grep -E` or `awk` for filtering — never `rg -E` (that flag sets encoding, not a regex pattern).

### A3: Topological sort

Normalize each branch's upstream to local parent:
- `origin/main`, `main`, or empty → **main** (root)
- `origin/<X>` where `<X>` is in worktree set → `<X>`
- Local `<X>` in worktree set → `<X>`
- Local `<X>` that **exists as a ref but has no worktree** → `<X>` anyway; it is a stack
  parent, see below. Never substitute main for it.
- Upstream ref does not exist at all → **main**

> **Falling back to main for an existing parent silently flattens the stack.** Stack
> parents usually have *no* worktree — the author works in the tip and leaves the parents
> as bare refs. Rebasing the tip onto main drops its ancestors from its own history and
> turns a stacked PR into a flat one. The damage is invisible locally and only surfaces at
> the next publish as an unexplained force-push. Verify afterwards with
> `git rev-list --count main..<branch>`: a 4-deep stack's tip must be 4 ahead, not 1.

BFS level-order from main. Process all of level N before N+1.

### A4: Fetch + update main

```bash
git -C <REPO_ROOT> fetch origin main
git -C <MAIN_WT_PATH> rebase origin/main
```

If this fails: abort with FATAL — all subsequent rebases depend on main.

### A5: Rebase each in order

Maintain `failed_set`. For each `(branch, path)` in BFS order (skip main):

1. If parent in `failed_set`: mark `branch` as skipped, continue
2. Determine target: if `UPSTREAM[branch]` starts with `origin/` use it; else use `normalized_parent(branch)`
3. `git -C <path> rebase <target>` — on failure: apply **[Conflict Resolution]**. If still fails: add to `failed_set`.

**Rebasing a parent that has no worktree:** borrow the stack tip's worktree and cycle
branches through it. Record the original branch first and restore it at the end, so a
failure mid-chain does not strand the worktree on someone else's branch:

```bash
W=.worktrees/<tip>; ORIG=$(git -C $W branch --show-current); PARENT=main
for b in <root> <...> <tip>; do          # strict parent→child order
  git -C $W checkout -q "$b" || break
  git -C $W rebase "$PARENT" || { git -C $W rebase --abort; echo "ABORTED at $b"; break; }
  PARENT=$b
done
git -C $W checkout -q "$ORIG"
```

Rebase leaves `branch.<name>.merge` untouched, so upstream tracking — and therefore the
stack topology — survives. Do not re-point anything afterwards.

**A worktree is not the unit of work; a branch is.** Two worktrees can end up on the same
branch. Rebasing in one silently moves the other's `HEAD` out from under its working
tree, and every file that differs between the two commits shows up as a spurious
modification there (observed: a dirty count going from 20,340 to 21,183). Rebase each
*branch* once, and report any worktree sharing a branch with another instead of visiting
it twice.

### A6: Report

```
Rebase complete.

Successfully rebased (N):
  - feature/foo    rebased against origin/main
  - feature/bar    rebased against feature/foo  [1 conflict auto-resolved]

Failed / Skipped (M):
  - feature/baz    unresolvable conflict in src/foo/bar.go
  - feature/qux    skipped — parent feature/baz failed
```

---

## Conflict Resolution Procedure

`$DIR` = worktree path (`.` for single, specific path for `all`).

**CR1:** Find conflicts:
```bash
git -C $DIR diff --name-only --diff-filter=U
```

**CR2:** For each conflicting file:
1. Read the file (`<<<<<<<`/`=======`/`>>>>>>>` markers present)
2. **Resolvable**: logically independent changes (different functions, struct fields, imports, purely additive) → edit to remove markers, then `git -C $DIR add <file>`
3. **Not resolvable**: overlapping/contradictory changes or intent unclear → `git -C $DIR rebase --abort`. Record: `"unresolvable conflict in <file>"`. Return to caller.

**CR3:** After staging all resolved files:
```bash
git -C $DIR rebase --continue
```

If another conflict round: repeat CR1–CR3. If `rebase --continue` fails: `git -C $DIR rebase --abort`, record failure.

## Called by /do

Step 9 (sync main and restack children). Rules below apply to every rebase here.

- Inputs: worktree, lane branch, base or parent ref, and for children the old parent SHA (from the ledger). No artifact; the new head SHA is in the return line.
- Preflight, before any rebase: if `$(git rev-parse --git-path rebase-merge)` (or `rebase-apply`) exists, check no git process is running (`pgrep -x git`; if one runs, wait and re-check). Only then remove `index.lock` and run `git rebase --abort`; if abort reports no rebase in progress but the dir remains, remove that dir.
- NEVER `git stash` (the stash is shared across worktrees). A dirty tree is committed as a new WIP commit first. Run rebase as `git -c rerere.enabled=false rebase …`.
- Sync with base: rebase the lane onto `origin/<base>`, resolve conflicts per the procedure above. If a resolution edits logic beyond removing markers, say `semantic` in the return line (`/do` then re-runs from step 7).
- Restack a child whose parent head changed (only when `git merge-base --is-ancestor <parent-head> <child>` fails): `git rebase --onto <parent> <old-parent-sha> <child>` then `git branch --set-upstream-to=<parent> <child>`. Never use a tool's restack command that replays the parent's commits (it conflicts once the parent was rebased). After a parent lands: `--onto main`.
- Sibling check for each other open lane: `git merge-tree --write-tree <this> <sibling>`; non-zero exit = conflict, report the files.
- Exit: lane clean on base/parent, no sibling conflict.
- Return only: status DONE|NEEDS_CONTEXT, new head SHA, one-line summary.
