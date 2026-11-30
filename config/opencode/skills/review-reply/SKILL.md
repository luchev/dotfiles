---
name: review-reply
description: Receive and act on code review feedback — verify each item against the codebase before implementing, push back with technical reasoning when a suggestion is wrong, and draft in-thread replies for the user to approve before anything is posted. Use when review comments land on a PR or diff, when the user says "address the review", "respond to the reviewer", "the reviewer says X", or pastes review feedback. The counterpart to /review, which produces feedback.
---

# /review-reply — Act on Review Feedback

Review is a technical exchange. Evaluate, then implement. Do not perform agreement.

> Under `/do`: every item is FIXED or DISPROVED; the ask/escalate lines below do not apply — see `## Called by /do`.

## The Loop

1. **Read** all feedback before reacting.
2. **Understand** each item — restate the requirement in your own words.
3. **Clarify** anything unclear *before* implementing anything.
4. **Verify** each item against the codebase.
5. **Decide** implement or push back.
6. **Implement** one item at a time, testing each.
7. **Draft** a reply per item; post only what the user explicitly approves.

## Step 3: Clarify First, Implement Nothing

If any item is unclear, stop and ask about that item before starting on the
others. Items are often related; a partial reading produces the wrong change.

```
❌ Implement 1,2,3,6 now, ask about 4,5 after
✅ "Understand 1,2,3,6. Need clarification on 4 and 5 before starting."
```

## Step 4: Verify Before Implementing

A reviewer sees the diff, not the codebase. Before acting on any item:

- Is it correct for *this* codebase, not the general case?
- Does it break existing behavior? (grep the callers)
- Is there a reason the current code is the way it is? (`git log -S`, blame)
- Does the reviewer have the context that motivated the current shape?

Cannot verify? Say so and ask: `"Can't verify this without <X> — investigate,
or proceed as suggested?"`

**Score each item before acting.** Same rubric as `/review`, pointed the other
way — the score is how confident you are that *the reviewer is right*.

| Score | Meaning | Action |
|---|---|---|
| 100 | Verified against the codebase: the failing case, caller, or test is real. | Implement. |
| 75 | Almost certainly right, one unchecked assumption. | Check it, then implement. |
| 50 | Depends on context the reviewer may not have, or that you don't. | Ask before touching. |
| 25 | Preference, or general-case advice that doesn't hold here. | Push back with evidence. |
| 0 | Contradicted by the code. | Push back, cite the contradiction. |

Never implement on a score you haven't formed. Silently complying with a wrong
review comment is worse than pushing back and being overruled: it lands a
regression with a reviewer's approval on it.

**YAGNI check.** When a reviewer asks for a feature to be "done properly",
grep for real usage first. Unused → propose deleting it instead of building it out.

## Step 5: Push Back When Warranted

Push back when the suggestion breaks behavior, misses context, violates
YAGNI, is wrong for this stack, exists for compatibility reasons, or
contradicts an architectural decision already made.

Push back with evidence — the failing case, the caller, the test, the commit
that introduced it. Not with defensiveness.

Escalate to the user rather than deciding alone when the item conflicts with
a decision they made.

## Step 6: Implementation Order

1. Blocking — breakage, security, data loss
2. Simple — typos, imports, naming
3. Complex — refactors, logic changes

Test each individually. Verify no regressions before moving on.

## Step 7: Replying

**Never post without an explicit instruction to post, and never without asking
first.** A reply goes out under the user's name: it notifies the reviewer and is
public in the PR. Being sent here to act on review feedback is *not* permission —
"address the review", "fix these comments", "resolve it" are about the code and
the thread state. So is a correction to something you already posted: a retraction
is a second post, held to the same bar.

Default: finish the work, then write the drafts in the terminal, one per thread,
and ask which to post. Post only the ones the user says yes to. See
`~/.claude/rules/no-posting-as-user.md`.

Once the user has said yes, one reply per thread, at the comment it answers — not
a top-level summary comment.

```bash
gh api repos/{owner}/{repo}/pulls/{pr}/comments/{comment_id}/replies \
  -f body='Fixed in <sha> — <what changed>.'
```

Content rules (these are the `sharp-answers` rules applied to review):

```
✅ "Fixed in a1b2c3d — moved the nil check above the deref."
✅ "Not changing this: <reason>, see <file:line>."
✅ "Can't verify without <X>. Investigate or proceed?"

❌ "You're absolutely right!"
❌ "Great point!" / "Good catch!" / "Thanks for catching that!"
❌ "Let me implement that now" (before verifying)
❌ Any gratitude expression
```

If you pushed back and were wrong, state it once and move on:
`"Checked — you're right, <X> does <Y>. Fixing."` No apology, no defense of
the pushback, no re-litigating.

## Common Mistakes

| Mistake | Fix |
|---|---|
| Performative agreement | State the requirement, or just act |
| Implementing before verifying | Check against the codebase first |
| Batching fixes, testing once at the end | One at a time, test each |
| Assuming the reviewer is right | Check whether it breaks something |
| Avoiding pushback to stay agreeable | Technical correctness beats comfort |
| Implementing the clear items, asking about the rest later | Clarify everything first |
| Can't verify, proceeding anyway | State the limitation, ask |
| Top-level comment summarizing all replies | Reply in each thread |
| Posting a reply because you were told to "address the review" | Draft it, ask, post only on an explicit yes |
| Publicly retracting a reply you now think was wrong | A retraction is a post too — report in the terminal and ask |

## Called by /do

Steps 12, 14 and 15 (CI, review-bot, user and human findings). "Do mode" supersedes Step 3's ask-first, the score-50 "ask", "Can't verify … ask", "Escalate to the user" and the ask-before-post default above. Nothing is ever left open, blocked, parked or deferred.

- Inputs: `.do/<run>/<lane>/findings.md` (items with id and source), worktree. Run any pre-fix check the repo profile names for step 12 first.
- For each item: verify against the code and score it (same rubric). Then exactly one outcome:
  - FIXED: a commit SHA. Fixes follow `/do` routing (code → step 6, missing test or coverage → step 5, red test first). One commit per finding, never amend or squash.
  - DISPROVED: evidence — `file:line` or command output. A suggestion that conflicts with a user decision is disproved citing it.
- Unclear or unverifiable item: investigate (read code, `git log -S`, run it) and take the most defensible reading; the reply states the reading taken.
- Output: rows in `findings.md`: `id | source | FIXED/DISPROVED | commit-or-evidence | reply-posted y/n`. Add the drafted reply text per row (content rules above; human and bot threads alike). `reply-posted` starts `n`.
- Never post. `/do post-replies` posts the drafts, one per thread.
- Exit: every row FIXED or DISPROVED.
- Return only: status DONE|NEEDS_CONTEXT, commit SHAs, one-line test summary.
