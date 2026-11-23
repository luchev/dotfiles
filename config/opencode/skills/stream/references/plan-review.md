# Plan review (/stream step 3)

Question: will a capable implementer following `plan.md` build the right thing without getting stuck?

Check only:
1. References: every file, symbol and command the plan names exists and does what it claims (open them).
2. Approach: wrong layer, a missed failure mode (concurrency, partial write, ordering), or a simpler design
   that removes a component. State the failure, not the preference.
3. Tests: each `tests:` entry can fail on the bug and names the entry point it drives; none restates the change.
4. Budget: `prs:` fit the PR Size Budget and each slice builds alone.

Not defects: style, naming, "could be clearer", edge cases the ticket excludes, extra tests or abstractions
without a concrete failure scenario.

Output `<lane>/plan-review.md`: first line `APPROVED` or `REJECTED`. REJECTED lists at most 3 numbered defects,
most severe first, each: plan section, what breaks, the change needed. When in doubt, APPROVED.
Round 3 (prompt says so): write the corrected `plan.md` yourself instead of defects, then `APPROVED`.
Ruling (prompt says `ruling-<n>.md`): the decision, why, and the next dispatch, ≤ 15 lines.
