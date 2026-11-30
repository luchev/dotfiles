---
name: delegate
description: Retired alias for /do — multi-model delegation (strong model plans, cheaper model implements in fresh subagents, gated by build/tests, cross-family review, ledger that survives compaction). Trigger when the user says "delegate this", "delegate this plan", "run the loop", "opus plans, sonnet codes", "plan and delegate", "run this with subagents", or when /execute would exhaust the context. Use /execute instead for small, tightly coupled changes the user did not ask to delegate.
---

# /delegate — retired, use /do

`/do` now owns planning, delegation, gating, review and the ledger.

- Load skill `do` with the same arguments.
- Given a plan file: `/do <slug> from 4 --plan <file>` (skips research, plan and plan review).
- Bare task description: `/do <task>`.

The old delegate text (ledger-resume rules, fix-loop adjudication) is recoverable with
`git -C ~/.dotfiles show HEAD:config/opencode/skills/delegate/SKILL.md`.
