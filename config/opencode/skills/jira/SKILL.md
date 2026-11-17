---
name: jira
description: Create, update, and track Jira issues from the CLI. Use when creating tickets, updating status, linking issues, commenting, or managing sprints.
---

# Managing Jira Issues

Works against any Atlassian Cloud site. Everything below goes through the REST API with a
small curl wrapper; a dedicated Jira CLI works too if one is installed.

## Which Jira is it?

First, load any environment-specific Jira skill that is available (one that names this
machine's instance hosts, auth, field IDs and tool names). It overrides the defaults here.

A company can run more than one Jira. Before acting on a ticket the user names:

- **The URL's host wins.** If the user pastes a browse URL, call that host. A CLI or
  wrapper configured for a different host will answer "Issue Does Not Exist" for a key
  that is real. That is the wrong instance, not a typo — stop retrying the key.
- **Prove auth before believing a 404.** Call `/rest/api/<v>/myself` on the host. If it
  fails, the token is wrong for that host, and "does not exist or you do not have
  permission" from the issue endpoint is not an answer. Do not conclude a ticket or epic
  is missing from an unauthenticated or wrong-instance call.
- **When the CLI can't reach the right instance**, look for an Atlassian MCP server in
  the tool gateway. Its calls need a `cloudId`; list the accessible sites first and pick
  the one whose URL matches the user's.
- **State which instance an answer came from** whenever more than one exists, so "no such
  epic" is never taken as global.

## Setup (run once)

Create `jira-curl`, a wrapper that adds auth and the base URL so no command has to repeat
them:

```bash
cat > ~/.local/bin/jira-curl << 'SCRIPT'
#!/usr/bin/env bash
# usage: jira-curl GET /rest/api/3/issue/PROJ-123
METHOD=$1; shift
PATH_=$1; shift
curl -sS -X "$METHOD" \
  -H "Authorization: Bearer $JIRA_TOKEN" \
  -H "Content-Type: application/json" \
  "$JIRA_BASE_URL$PATH_" "$@"
SCRIPT
chmod +x ~/.local/bin/jira-curl
```

Set `JIRA_BASE_URL` and `JIRA_TOKEN` in your shell profile. Keep the token out of the repo
and out of any command you paste into a ticket or PR.

## API version

Atlassian Cloud is migrating off `/rest/api/2`; prefer **`/rest/api/3`** and fall back to
`2` only when an endpoint has no v3 form. A v2 call that suddenly returns a deprecation
error is not an auth problem — switch the version before debugging anything else.

## Commands

```bash
# read
jira-curl GET  "/rest/api/3/issue/PROJ-123"
jira-curl GET  "/rest/api/3/search?jql=assignee=currentUser()+AND+statusCategory!=Done"

# create
jira-curl POST "/rest/api/3/issue" -d '{"fields":{
  "project":{"key":"PROJ"},"summary":"...","issuetype":{"name":"Task"}}}'

# update, comment, transition
jira-curl PUT  "/rest/api/3/issue/PROJ-123" -d '{"fields":{"summary":"..."}}'
jira-curl POST "/rest/api/3/issue/PROJ-123/comment" -d '{"body":"..."}'
jira-curl POST "/rest/api/3/issue/PROJ-123/transitions" -d '{"transition":{"id":"31"}}'

# link two issues
jira-curl POST "/rest/api/3/issueLink" -d '{"type":{"id":"10003"},
  "inwardIssue":{"key":"PROJ-1"},"outwardIssue":{"key":"PROJ-2"}}'
```

Transition ids are per-project — list them with
`GET /rest/api/3/issue/PROJ-123/transitions` rather than guessing. A transition to a
closed state usually requires a `resolution` in the same call.

## Sprints

Sprint endpoints live under the Agile API and need the board id:

```bash
jira-curl GET  "/rest/agile/1.0/board/<BOARD>/sprint?state=active,future"
jira-curl POST "/rest/agile/1.0/sprint/<SPRINT>/issue" -d '{"issues":["PROJ-123"]}'
```

Future sprints often have no `startDate` — order them by `id`, not by date, or they sort
arbitrarily. Never start a sprint that is already complete.

## Finding related tickets and epics

- **`text ~ "X"` is fuzzy and spans every project.** A short acronym returns hundreds of
  unrelated tickets. Scope with `project = KEY`, prefer `summary ~`, quote exact phrases
  (`text ~ "\"host level consistency\""`), and run the search twice: once in the project,
  once outside it excluding the project.
- **Check the count and the next-page token** before saying a list is complete.
- **Look for an existing epic before proposing a new one.** Search epics in the project
  by several wordings, and by `assignee = currentUser()`; the user may already own one.
  Read the user's own ticket that mentions it, and any planning ticket from a teammate
  that overlaps. Report overlap before filing duplicates.
- **A ticket the user gives you is a lead.** Read it, its parent and its links; one hop
  usually finds the epic, the planning ticket and the prior art.
- **Adding to an epic: re-parenting removes the ticket from its current epic**, which
  changes someone else's tracking. Offer a `Relates` link as the non-destructive option
  and let the user choose.

## Gotchas

- **Transient failures are common over MCP** (`unexpected EOF`, `-32603`). Retry up to
  three times with a short sleep before reporting an error.
- **Read back every write.** A tool saying "Linked X" is not proof. Re-read the issue
  through the JSON search output; some formatted single-issue views omit links and
  parent.
- **Formatted views differ from JSON.** A single-issue read can return a text block, not
  JSON, so a parser fails on it. Use the search call with a `fields` list when you need
  structured data.
- **The old search endpoint is removed on cloud sites.** Use the `/search/jql` form.
- **A tool listing can be truncated.** One catalog view showed 50 of 68 tools and hid the
  create tool. Search for a tool by name before concluding it does not exist.
- **Bulk create safely:** create one issue, read it back (type, priority, parent, text),
  then create the rest from a script that records each created key so a re-run cannot
  duplicate. Confirm the final count with a search.

- **Assignee is an account id**, not a username or email:
  `{"fields":{"assignee":{"accountId":"..."}}}`. Look it up via
  `/rest/api/3/user/search?query=<email>`. Setting the wrong shape often fails silently —
  read the issue back and confirm.
- **Quote URLs containing `?`** in zsh, or the shell globs them.
- **Bodies need `-d`.** A PUT/POST without one sends an empty body and returns 400.
- **Close, never delete.** Deleting loses history; a closed issue stays searchable.
- **Never comment or transition without being told to.** Every write here posts under
  the user's identity and notifies watchers. Reads are free; writes need an explicit
  instruction *and* a permission check showing the exact text. See
  `~/.claude/rules/no-posting-as-user.md`.
- **Never overwrite someone's comment** with a PUT. Add a new one.
- Keep comments terse — the ticket is a record, not a transcript.
