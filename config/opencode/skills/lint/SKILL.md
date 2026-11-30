---
name: lint
description: Check or fix code conventions in any language. Applies language-neutral rules itself and delegates language-specific rules to a `lint-<language>` skill (Go → `lint-go`). Use when the user says "lint", "check conventions", "fix style", "check my diff against the conventions", "add a convention", or asks to apply or check coding practices — in any language.
---

# /lint — Conventions Router

Generic rules live here. Language rules live in `lint-<language>` skills. This skill scopes the work, applies the generic rules to every file, and hands each language's files to its own skill.

## Usage

- `/lint check [file or glob]` — report violations, no changes
- `/lint check-diff [base]` — report only lines changed vs `base` (default: `main`)
- `/lint check-range <file>:<start>-<end> [...]` — report only the given line ranges
- `/lint fix [file or glob]` — report, then fix; run the repo's build and tests after
- `/lint` — list the generic rules and the available language skills
- `/lint add` — record a new convention (describe it next)

No target given for `check`/`fix` → the files changed on this branch (`git diff <base>...HEAD --name-only`).

**Report format:** `<file>:<line>  [Rule]  <description>` per violation, summary at the end. List any files that had no language skill so the user knows only generic rules ran on them.

## 1. Scope

Resolve the mode to a list of files, each optionally with line ranges. Skip generated code, vendored directories, and lockfiles.

`check-diff` — changed lines only:

```bash
git diff <base>...HEAD --name-only
git diff <base>...HEAD -U0 -- <file> \
  | grep '^@@' \
  | sed 's/.*+\([0-9]*\),\{0,1\}\([0-9]*\).*/\1 \2/' \
  | awk '{start=$1; len=($2==""?1:$2); for(i=start;i<start+len;i++) print i}'
```

`check-range` — parse each argument as `<file>:<start>-<end>`; check those lines only.

Outside a range, report nothing, even if a rule is clearly broken there.

## 2. Route by language

Group the files by language. For each language, look for a skill named `lint-<language>` in your available skills.

| Files | Skill |
|---|---|
| `*.go` | `lint-go` |
| anything else | `lint-<language>` if it exists, else generic rules only |

- **Small scope** (up to ~15 files in total) → load each language's skill with the `skill` tool and apply it inline, together with the generic rules below, even across two languages.
- **Large scope** (more than ~15 files) → dispatch one subagent per language on `anthropic/claude-sonnet-5-5` (name the model; do not inherit yours). Each brief contains: the skill ID to load, the file list with any line ranges, the mode, and the report format. It returns only violations (and, in `fix` mode, the files it changed). Merge the reports yourself.

Pass the language skill the scope you resolved, never the whole repo. When a language rule and a generic rule flag the same line, report only the language rule.

## 3. Generic rules

Apply to every file, in any language. Examples are illustrative; use the file's own syntax.

### Comments

**GC1.** Comments state why, never what. Delete comments that restate the identifier or the next line.
**GC2.** A comment that contradicts the code is a defect. Verify each claim against the code beside it; fix or delete.
**GC3.** Never add a comment to code the change does not otherwise touch.
**GC4.** Comment budget is one line. Longer rationale belongs in the PR description.
**GC5.** Never restate a config value, duration, or computed number in a comment — it rots silently. Name the knob, not its value.
**GC6.** `TODO`/`FIXME`/`XXX` need a tracking ticket — `TODO(PROJ-123): …`.
**GC7.** Commented-out code carries a one-line marker saying what re-enables it; otherwise delete it.

### Naming

**GN1.** Spell words out in every name, test name, file name and comment of new code: `transaction` not `txn`, `configuration` not `cfg`, `message` not `msg`, `request` not `req`, `response` not `resp`, `count` not `cnt`, `buffer` not `buf`, `temporary` not `tmp`. Flag any identifier whose abbreviation a new reader would have to ask about. Allowed: single-letter names in short scopes, a language's idioms (`ctx`, `err`, `i`, `ok`), and names that already exist (leave those; do not rename code the change does not own).

### Errors

**GE1.** No silent failure. An error branch must return, wrap, or log. Empty handlers and a bare `continue`/`break` on error swallow the cause.
**GE2.** A fallback path records why it was taken — a default that looks like success is undebuggable.
**GE3.** Retry loops surface the last real error, not a synthesized "retries exhausted".
**GE4.** Handle an error once: log it or propagate it, never both.
**GE5.** Error context adds information. No "failed to …" prefixes; they stack.
**GE6.** Close resources deterministically, and do not drop the close error where it matters (writes, flushes).

### Design

**GD1.** Functions do one thing and stay short — target ≤15 lines, hard limit ~30. A block that needs a comment to explain it should be its own function.
**GD2.** No magic numbers. Name constants at the narrowest scope that fits.
**GD3.** Enforce invariants in the constructor, not in a doc comment. Do not expose a writable field the invariant depends on.
**GD4.** Copy mutable collections at module boundaries; do not retain a caller-owned reference.
**GD5.** Do not mutate input arguments.
**GD6.** Return early. No `else` after a branch that returns, and keep nesting shallow.
**GD7.** Do not reimplement what the standard library provides (membership checks, sorted keys, min/max).
**GD8.** Timestamps and intervals use the language's time types, stored in UTC. If forced to use a bare number, put the unit in the name (`intervalMillis`).

### Tests

**GT1.** Every test maps to a regression it would catch. If deleting a line of production code leaves the suite green, that line is untested.
**GT2.** Assert the specific error (type or message), never "an error occurred" — a bare check passes on any failure.
**GT3.** One assertion per fact. Do not assert the same thing twice in two forms.
**GT4.** No `sleep` to wait for async work. Wait on a signal, or poll with a timeout.
**GT5.** Test data is self-documenting — `"expired-token"`, not `"a"` or `tok1`.
**GT6.** No production export, constructor, or flag whose only caller is a test.

## Fix mode

Report first, then fix each violation. Then run the repo's build and test commands for the touched code: take them from `AGENTS.md`/`CONTRIBUTING.md`, the language skill, or the build files. Confirm they pass before reporting done. Never edit outside the scoped files and ranges.

## Adding a convention

Ask whether it is language-specific.

- **Language-specific** → add it to that language's `lint-<language>` skill. If none exists, create `~/.config/opencode/skills/lint-<language>/SKILL.md` using `lint-go` as the template (frontmatter, usage block, grouped rules with IDs), then add the language to the table in section 2.
- **Applies to every language** → add it to the matching group in section 3 with the next free ID.

Keep each rule to one line: the rule, then a bad/good example only if the rule is not obvious.
