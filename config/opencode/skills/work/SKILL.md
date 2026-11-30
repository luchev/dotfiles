---
name: work
description: Retired alias for /do — start or continue feature work on a task or GitHub issue (worktree, task context, research → plan → implement). Use when the user says "/work <task>", "work on <task>", or "continue work on <task>".
---

# /work — retired, use /do

`/do` now owns worktree setup, research, plan, implement, PR and CI.

- Load skill `do` with the same arguments (`/work 123` → `/do 123`).
- Old phase jumps map to `/do <task> from <step>`: plan → 2, implement → 5, lint → 7,
  commit/publish → 10, monitor → 11.
- Given a plan file: `/do <slug> from 4 --plan <file>`.

The old text is recoverable with
`git -C ~/.dotfiles show HEAD:config/opencode/skills/work/SKILL.md`.
