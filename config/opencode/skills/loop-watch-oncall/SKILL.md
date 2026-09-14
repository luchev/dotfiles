---
name: loop-watch-oncall
description: >
  Recurring loop that sweeps every alert on an oncall rotation, investigates each new
  firing to a root cause with proof links, writes the findings into a per-shift doc, and
  refreshes one rolling chat message — WITHOUT acking, resolving or annotating anything in
  the alerting system. Schedules itself, and writes to a JSON file, the doc, or both
  (`--sink json|doc|both`) so other skills can consume it. Use when the user says
  "watch my oncall alerts", "loop watch oncall", "resume the oncall loop", "start the
  alert watch loop", or asks to investigate what fired on the rotation this shift.
---

# /loop-watch-oncall — Oncall Alert Watch Loop

A self-scheduling cron loop. Each cycle: enumerate everything that fired this shift,
investigate what is new, re-measure what is still open, write it up, refresh one rolling
message.

The tools are whatever the host provides: an alerting platform (alert definitions, firings,
annotations), a metrics store, a log store, code search, an issue tracker, a doc editor and a
chat client. Discover the available tools once per session and pin their exact argument
shapes in `~/.claude/oncall-watch/README.md`.

That README is the **accumulated-knowledge log**: per-class prior art, tooling quirks, and
every trap the loop has hit. Read it at the start of every cycle. This file is the standing
procedure; new findings get appended there, and only procedure gets promoted here.

---

## 0. The loop schedules itself

1. List scheduled jobs. **The cron job is session-only**: it dies with the session that
   created it and nothing on disk restores it, while the state directory keeps advancing
   either way. A healthy-looking state tree is not evidence the loop is running.
2. If no job exists, create one that fires off the :00/:30 marks (for example `17,47 * * * *`)
   with a prompt that carries everything needed to resume: the rotation and shift ids, the
   shift window, the doc id and current tab, the chat channel and the rolling message id, and
   the sink. Recurring jobs may auto-expire; say so when you schedule one.
3. If the shift named in the cron prompt has ended, roll over (§8) and re-create the job
   with the new ids before running the cycle.

Then run one cycle: §1 → §7.

---

## Hard rules — read every cycle

- **Never ack, resolve, or annotate.** Investigation only. The alerting system must look
  untouched when the loop is done. The doc carries a paste-ready annotation block; the user
  posts it.
- **Never edit another engineer's annotation.** Their verdict is a hypothesis like any other:
  test it, and if the evidence disagrees, report that to the user.
- **Open low-urgency alerts ARE investigated.** Only high-urgency alerts that are still
  firing wait until they resolve before anything is written.
- **Every claim carries a clickable proof link.** A described query is not a proof.
- **Every root-cause and impact claim gets a red-team subagent** briefed to *refute* it before
  it ships. Independent claims in parallel. Re-challenge every open, not-yet-annotated class
  already in the doc. Spawn them unnamed so a background agent that goes idle cannot strand
  the result.
- **Read the runbook first**, at the start of every investigation. If it cannot be read,
  record it UNREAD in the doc; never let a tooling outage turn into a silently skipped step.
  Once a class is challenge-cleared, *propose* a runbook update task. Never edit the runbook
  yourself.
- **Never open a ticket without asking first.** The loop proposes; the user decides. Collect
  proposals in the doc, one line each (the class, what the task would say, why it is worth
  filing), and surface the count in the rolling message. File only the ones the user names,
  in the turn they name them. An unfiled proposal is not a dropped finding: it stays in the
  doc until the user rules on it.
- **Never register a ticket as a rotation followup.** Tickets from this loop are plain tasks
  with the alert linked in the description. The rotation's followup list is the team's own
  backlog.
- **Corrections replace text, they do not accumulate.** The doc is a summary of the current
  truth, never a changelog. Words like `RETRACTED` or "an earlier revision said" are banned in
  the doc.
- **Aggregate before you generalise.** Never a population claim from one sampled row.
- **Measure the gate before blaming alert arithmetic.** Sustain windows, gap-filling, moving
  averages and duty cycle make a mechanical-sounding story that is easy to get wrong. Compute
  the actual continuous runs over threshold and the actual evaluation unit first.
- **Do not reach for "the alert is wrong."** Prove the event was benign first.
- **A proven mechanism is not a proven urgency.** After a source read establishes what a
  metric means, pull a quiet-period baseline before concluding anything about severity, and
  write the narrowest claim the evidence supports.
- **"Not our alert" is not "not our problem."** A platform alert can still mean our defect.

---

## State

`~/.claude/oncall-watch/`, outside any repo:

| File | Holds |
|---|---|
| `README.md` | accumulated knowledge; per-class prior art; tool argument shapes; the learnings log |
| `defs_all.tsv` | `id<TAB>service<TAB>alert-name` for every swept alert definition |
| `known_defs.txt` | union of every definition known to have fired this shift |
| `seen_alerts.txt` | firing ids already investigated, **including ones deliberately skipped** (foreign rotation) so they are not re-checked. **Union it, never overwrite it** (`sort -u old this_cycle`): overwriting drops the skipped ids and they return as NEW |
| `deferred_low_open.txt` | open low-urgency firings carried between cycles |
| `deferred_high.txt` | high-urgency firings skipped while open, re-checked every cycle until investigated |
| `probe.sh` | `<id> <service> <name>` → a hit line, or `ERR` if the call never succeeded |

`probe.sh` reads `WIN_FROM`/`WIN_TO` from the environment, so a shift rollover needs no code
edit.

---

## Output sinks

Two sinks, selected per run: **JSON** (a local file other skills read) and **the doc**.

`--sink json|doc|both` on the invocation wins; otherwise `sink=` in the README; otherwise
`both`. A cron prompt that names a sink keeps naming it.

| sink | behaviour |
|---|---|
| `json` | write `~/.claude/oncall-watch/state.json`. Skip every doc read and write; the rolling message follows the doc, so it is skipped too. |
| `doc` | write the doc as described below. No JSON file is written or updated. |
| `both` | JSON first, then the doc. The default. |

The JSON is a contract other skills depend on:

- **Rewrite the whole file every cycle**, never append, including a quiet cycle (identical
  `items`, fresh `generated_at`). Freshness is how a consumer tells "nothing changed" from
  "the loop is dead".
- **Write atomically**: `state.json.tmp` then `mv`.
- An item that leaves the set appears once in `removed[]` with its reason, then is gone.
- Under `doc`, leave a stale `state.json` alone; its `generated_at` shows it is unmaintained.

```json
{
  "schema": "oncall-watch/1",
  "generated_at": "<ISO 8601 Z>",
  "cycle_started_at": "<ISO 8601 Z>",
  "sink": "json|doc|both",
  "items": [
    {"id": "<class id>", "name": "<class name>", "def_id": "<alert def id>",
     "urgency": "high|low", "status": "investigating|root-caused|blocked|annotated|closed",
     "first_fired": "<ISO>", "last_fired": "<ISO>", "firing_ids": ["…"],
     "confidence": 1, "root_cause": "<one paragraph>",
     "proof_links": [{"kind": "logs|metric|code", "url": "…", "claim": "…"}],
     "annotation_text": "<paste-ready>", "ticket": "<id or null>",
     "predictions": [{"made_at": "<ISO>", "expect_by": "<ISO>", "claim": "…",
                      "outcome": "pending|held|failed"}]}],
  "removed": [{"id": "…", "reason": "…"}]
}
```

A consumer that wants what is still open filters on `status`; one that wants annotation text
takes `annotation_text` verbatim, the same string the doc shows.

---

## 1. Sweep

Rebuild `defs_all.tsv` at the **start of the shift**, from the rotation's alert groups and
the platform's per-service definition list (all statuses, keeping every object that has an id,
a name and a query). A stale list degrades silently in two directions: a service missing from
it hides all of its definitions, and a definition created after the build is absent even when
its service is covered. Until a sweep has run on a freshly built list, do not characterise the
shift's urgency mix.

Per cycle:

1. For each definition, query its firings in the shift window (`probe.sh`). If the list is
   too large for one pass, sweep one slice per cycle, rotating through them, and say the
   coverage gap in the doc: a new definition in a slice not swept this cycle is missed until
   its slice comes round. Definitions already in `known_defs.txt` are re-queried every cycle.
2. Union the hits with `known_defs.txt` and diff on **firing ids**, never per-definition
   counts, against `seen_alerts.txt`. Guard the diff: `grep -F -f` with an empty pattern file
   matches every line.
3. Run the platform's own alert search for the rotation too (§2).

Sweep discipline:

- **Assert a canary.** Include a definition known to be firing now in each slice. No canary hit
  means the sweep is void, not quiet. Pick a currently firing definition, not a stale entry of
  `known_defs.txt`; if a slice has none, inject one as a probe (never count it as a finding).
- **Count the `ERR` rows.** Any `ERR` means the sweep is incomplete. Re-probe those ids
  individually, capturing them before deleting chunk files.
- **A killed or throttled sweep is void.** Check task status; do not report from partial
  chunk files. Lower parallelism or slice size and re-run.
- **Assert per-definition content, not file existence.** A non-empty file can hold an error
  message. Accept `{}` as the legitimate "no firings" answer and re-query anything else that
  lacks the expected keys before diffing.
- **Check id field names when an extraction returns zero rows or nulls.** Different endpoints
  often key the same id differently, and the wrong name returns null with no error. Print the
  object's keys before believing the API, and never paper over it with a fallback field.
- **Reap orphaned probe processes before sweeping**, in their own command, and build the
  match pattern so it cannot match its own command line.
- **A cron tick that arrives mid-sweep is absorbed** into the in-flight cycle, never started
  as a second one.
- Use `setopt nullglob` (zsh) in every command of the cycle so an empty glob cannot kill an
  `&&` chain and print a clean "0 hits" having never run.
- Judge memory by the cgroup limits, not `free`.

## 2. Run the alert search too

The sweep only covers definitions the monitoring platform holds. Deploy-platform alerts,
host-agent alerts and some service alerts have no definition and still page the rotation.
Run the platform's alert search scoped to the rotation and the shift window.

- Page until a page returns nothing; keep page sizes within the API limit.
- The index can be flaky or lag creation. An empty first page is **unknown**, not empty;
  re-run until a known-good query returns results, and treat "nothing yet" seconds after an
  expected event as unknown.
- The result set can rotate behind a fixed count, so a single call is a sample. Call it
  several times and union.
- The alert's own links (alert URL, definition id) are the discriminator for "has a
  definition". A genuinely definition-less class has no such link.

## 3. Investigate each new class

Runbook → alert definition → the metric behind it → logs → the source that emits both.
**Read the implementation before asserting semantics from a name.** Metrics, tags and statuses
often mean the opposite of what they read like. Search the whole codebase, not only the owning
team's directory.

- Check existing annotations before writing anything. None means unannotated.
- A class with no definition still carries its query in the annotation metadata.
- Runbook links are often shortened wiki links; decode or resolve them with the wiki tool. A
  page can load successfully and still be an unfilled template, which is itself a finding.
- Compare sibling definitions by reading the whole definition file in one command rather than
  one API call per definition.
- **Date an alert change from the commit**, never from `created_at`/`last_updated`, which are
  deploy-propagation times.
- **Find the near-miss twin.** Search the same shift for a breach of similar magnitude that did
  NOT fire; the difference between them is the mechanism.
- **Check alert-vs-config first** on a threshold alert: compare the threshold against the
  service's own tuning (memory limits, rate limits, timeouts). An alert can fire by
  construction.
- **Check whether the metric has one emitter at a time.** If emitters never overlap, the
  firing count counts leader moves, not events, and a resolve may be data absence rather than
  recovery. Mark such a case UNTESTABLE instead of guessing.
- **Group by the emitter as well as the subject.** The alert may group by a subject tag while
  the incident is keyed by the emitter.
- **Zone-keyed definitions hand one condition between evaluating zones.** Read the incident key
  before counting events, compute the gap distribution before calling a chain broken, and
  re-measure the condition when a chain ends.
- **Two correlated alerts are not a clock.** Use a sibling as corroboration; never infer
  "same event" from a close timestamp.

### Inherited explanations are hypotheses

A previous shift's verdict, a runbook, a ticket's stated mechanism: all hypotheses. Test them
and say so.

## 4. Re-measure every open class, every cycle

- **A high-urgency alert left open must be picked up when it resolves.** Keep its id in
  `deferred_high.txt`, re-check its status every cycle before the diff, and drop it only once
  investigated.
- **Record a dated prediction whenever a mechanism implies something checkable**, and test it
  next cycle. Write it in the doc with an expected time and record the outcome either way.
- **Re-read every status band each cycle**, not only the sections you edited. Prefer absolute
  times over relative ages ("open 29h", "this cycle").
- An open alert on an already-explained class is not "nothing to do". Re-measure the condition
  and diff against the last measurement, keeping the identity list and not just the count.
  Assert the new set is non-empty before diffing: an empty "after" is a failed measurement.

## 5. When a class turns out to be a real bug

1. Spawn a subagent to reproduce it **with a test** in a worktree on its own branch, apply
   the proposed fix, and re-run. It reports CONFIRMED or NOT-REPRODUCED with real command
   output, never a faked pass.
2. If reproduced, **propose** a followup ticket; do not create it. Put the paste-ready
   description in the doc and count it in the rolling message. File it only in the turn the
   user names it. Pin the tracker's calling convention once and follow it; a malformed call
   often returns an error page that mimics an outage.
3. Record the proposal (and once filed, the ticket and PR) in the class's doc section.

### Propose a runbook fix when a class is settled

Once a class is root-caused and the red team has cleared it, propose a task for the runbook
change. Propose only. The task carries the proposed runbook text, ready to paste: only the
steps that led to the diagnosis and fix, imperative, a numbered list of commands and decision
points that someone under pressure can read in under a minute. Dead ends and tool fumbles stay
out. Link the task from the class section.

## 6. Write the doc

**One tab per shift** in the shared doc. Every write into a tab needs the tab id, and each tab
has its own index space starting at 1.

### Brevity

A reference, not a narrative. Per class: what fired, root cause, the evidence that proves it,
the fix. Nothing else.

- BANNED: restating evidence already given, cycle-by-cycle narration, prose repeating what a
  link shows, recapping the investigation process.
- A new finding **edits its class section in place**; never append a dated section.
- The log is one line of semicolon-separated dated entries.
- A quiet cycle adds nothing to the doc. If the doc grows without a new finding, that is a
  defect.
- Root cause is one or two sentences. Each evidence bullet is one line, under ~200 characters.

### Section format: same elements, same order, every class

```
<class name>                                         heading
<URGENCY> · <STATE> · confidence N/10 · <id>         status band
<annotation box: 150-350 chars, paste as-is>
Fix        one line, options separated by ·
Fired      N× urgency · times with links · lifetime count
Alert      warn/crit · aggregation · sustain · service · definition + runbook links
Cause      one or two sentences, the mechanism
Evidence   • one line each; prefix REFUTED / WITHDRAWN / UNVERIFIED inline
```

Urgency is the highest the class ever reached, not the latest firing. State is one of
ANNOTATED, INVESTIGATING, OPEN, BLOCKED. Order sections by severity, not chronology.

Confidence:

- **9-10**: mechanism read from source AND a competing explanation refuted AND a red team's
  objections survived
- **6-8**: mechanism confirmed from source, no red-team pass or one live alternative
- **3-5**: correlation only, no mechanism
- **1-2**: hypothesis, or the evidence path is blocked

### The annotation block

Every investigated class carries one, written in the same edit that adds the class: plain text,
no markdown, single newlines, 150-350 characters. First line what it is, then the root cause,
then `Fix:` or a ticket. Style it distinctly (shaded, monospace) so it does not disappear into
body text. Message the user the annotation recommendations once a class reaches high
confidence, saying which are high confidence and which are inference. Never post one to the
alerting system.

### Proving you did not strip an existing annotation

Never verify with a total across annotations: an annotation that loses its last alert drops
out of the set you are summing. Account instead: list every firing of the affected definition
over the window, map each id to its owning annotation, and confirm the pre-existing
annotations still hold their original counts. Take the rotation snapshot **before** the first
attach.

### Once a class is annotated

In the same edit, move the section to the annotated tab, retitle it `<name> · ANNOTATED,
closed`, replace the body with one struck line, and keep the annotation box below it. Do all
text appends first, then re-read and apply the strikethroughs in one batch, since appending
shifts every later index.

### Doc editing traps

- Verify tool schemas before a replace-text call; a wrong field name can report success and
  silently delete the matched text. Re-read the doc after any replace.
- Replace-text usually spans every tab and matches rendered text only. Anchor on text unique to
  the target tab and check the occurrence count.
- A replace inserts into the replaced paragraph's style; fix the style in the same cycle.
- Styling does not survive an insert. Insert the text, then re-apply headings, bullets, bolds
  and links in a second batch, computing offsets in UTF-16 code units (an emoji is 2).
- In a style request, `fields` is a sibling of `textStyle`, not a member of it.
- Verify an insert by re-reading, not by grepping a truncated response.
- Keep any local markdown source in sync with in-place edits, or the next full rewrite
  reverts them.
- Audit bullet lengths as part of the step, not as later cleanup.

## 7. Refresh the rolling message

Update the single chat message in place; never post a new one. Keep its id in the cron prompt
and the README, and if a new message must be posted, replace it there.

Under ~12 short lines, telegraphic, no preamble, no sign-off:

```
*<Rotation> watch* · <date time>Z · <N> firings, <M> classes · <state>
<doc link>
• one bullet per finding, ≤10 words each
Annotations: <status>
Tasks proposed: <N>
Open: <ids and ages>
```

The chat message is the index; the doc holds the detail. Avoid `:NN:NN:` patterns that the chat
client may render as emoji shortcodes ("15:03 and 20:07" as prose).

### Close the cycle

Update `seen_alerts.txt` and `deferred_low_open.txt`, append what you learned to the README,
then run `/learn`.

## 8. Shift rollover

Archive `seen_alerts.txt` and `known_defs.txt` as `*.shift-<date>.txt` and reset; point
`WIN_FROM`/`WIN_TO` at the new window; add a new doc tab; re-create the cron job with the new
ids. Resolve the shift id from any alert's context lookup rather than guessing it from the
rotation id.

---

## Proof links

```
logs    <logs-host>/…?q=<urlencoded query>&from=<ISO>&until=<ISO>
metric  <metrics-host>/…?q=<urlencoded query>&from=<ISO>&until=<ISO>
code    <code-host>/<repo>/blob/<ref>/<path>#L<start>-L<end>
```

Encode queries with `jq -rn --arg s "$Q" '$s|@uri'`. Paste an alert's own query verbatim into
a metric link. **Verify a code range at the default branch head before citing it**; a local
checkout can lag by weeks and its line numbers differ. State the sample size and say when a
result was truncated at a row cap.

## Querying

- **Logs.** Pin the exact argument shapes once: field types (a namespace may be a list, not a
  string), enum values, and time units (an epoch in the wrong unit returns an empty result with
  no error). Async or batch query paths are often rejected for recent windows.
- **Metrics.** Read the response shape once and pin it; series values often arrive under a
  different key than the obvious one, and tag lookups may want a tag name versus a service
  name.
- **An empty or erroring result is unknown, not zero.** Confirm the query works against a
  known-good window before reading an empty answer as "nothing happened".
- Anything fanned out over many API calls needs the same ERR-count and content assertions as
  the sweep.
