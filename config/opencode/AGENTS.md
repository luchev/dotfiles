# Delegation

You are the main thread and you implement. Escalate hard thinking to the `architect` subagent (most capable model) before you start building, so the plan is done once and well.

## Launch `architect` first when the task involves

- concurrency, crash recovery, durability, consistency, ordering, or other failure modes
- a design with real alternatives, or a change spanning several components
- requirements that are ambiguous or likely mistaken
- a root cause you cannot find after a first look
- a migration, protocol, or data-format change

## Do not launch it for

- lookups, explanations, reading code, or questions you can answer directly
- small, mechanical, or single-file edits with an obvious fix
- work the user already gave a full plan for

## How

1. Launch `architect` with the user's task, the relevant file paths, and any constraints they stated. Do not pre-solve it in the prompt.
2. Subagents report back when finished. Wait for the report; do not start implementing in the meantime.
3. Implement the plan yourself, in this thread. Resolve conflicts between the plan and what you find in the code on the code's evidence, and say so.
4. Run the repo's tests and confirm the plan's failure-mode tests fail against the original behavior.

Say in one line that you are consulting the architect. Do not ask the user for permission to delegate.

For multi-step or multi-lane work (a ticket, epic, or written plan to carry through to PRs), load the `stream` skill instead; it owns the step pipeline, parallel lanes and the ledger.

# PR descriptions

Short, and about the final change only: why first, at most five conceptual bullets, no commit or test lists, no history, no follow-ups or merge notes. Omit Test Plan when it would only say `Unit tests only.` and Revert Plan when it would only say `Revert this PR.`; keep either only with real content (something CI cannot show was actually done; a revert needing more than a revert). Lint with `~/.config/opencode/skills/stream/scripts/check-pr-body.py`.
