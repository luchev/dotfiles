#!/usr/bin/env bash
# PreToolUse hook: force a permission prompt on anything that writes prose to
# an external system under the user's identity (rules/no-posting-as-user.md).
# The rule failed twice as prose; this turns "ask first" into a real prompt.
#
# Emits permissionDecision "ask" rather than blocking: posting is legitimate
# once the user has seen the exact text and said yes.
# Any internal failure allows the call: a broken guardrail must never wedge
# the session.
set -uo pipefail

command -v jq >/dev/null 2>&1 || exit 0

input=$(cat) || exit 0
tool=$(printf '%s' "$input" | jq -r '.tool_name // empty' 2>/dev/null) || exit 0

ask() {
  jq -n --arg r "$1" '{hookSpecificOutput: {
    hookEventName: "PreToolUse",
    permissionDecision: "ask",
    permissionDecisionReason: ("confirm-public-post: " + $r + " Posts go out under the user'"'"'s name — show the exact text and get an explicit yes first.")
  }}'
  exit 0
}

if [ "$tool" = "Bash" ]; then
  cmd=$(printf '%s' "$input" | jq -r '.tool_input.command // empty') || exit 0
  printf '%s' "$cmd" | grep -Eq '\bgh +(pr|issue) +comment\b' \
    && ask 'gh comment.'
  printf '%s' "$cmd" | grep -Eq '\bgh +pr +review\b' \
    && ask 'gh pr review posts a review.'
  printf '%s' "$cmd" | grep -Eq '\bgh +issue +create\b' \
    && ask 'gh issue create.'
  # gh api defaults to POST once a field is given, so match fields or an
  # explicit write method against comment/review/issue endpoints.
  if printf '%s' "$cmd" | grep -Eq '\bgh +api\b[^;&|]*(comments|reviews|replies|issues)'; then
    printf '%s' "$cmd" | grep -Eq '(-X|--method) *(POST|PATCH|PUT)|(^| )(-f|-F|--field|--raw-field|--input)( |=)' \
      && ask 'gh api write to a comment/review/issue endpoint.'
  fi
  if printf '%s' "$cmd" | grep -Eq '\bclaude +plugin +eval\b' && ! printf '%s' "$cmd" | grep -Eq '\binit\b|--no-publish'; then
    ask 'claude plugin eval uploads its report to claude.ai unless --no-publish is passed.'
  fi
  printf '%s' "$cmd" | grep -Eq 'slack\.com/api/(chat\.(postMessage|update)|reactions\.add)' \
    && ask 'Slack API write.'
  exit 0
fi

# MCP: match write-shaped tool names on chat/tracker/review/mail servers. For
# gateway tools (invoke_tool) the downstream server and tool name are in the
# input, so add those to the match.
case "$tool" in
  mcp__*)
    hay=$tool
    case "$tool" in
      *invoke_tool|*invoke_command)
        hay="$hay $(printf '%s' "$input" | jq -r '[.tool_input | .server, .server_name, .tool_name, .command_name, .name] | map(select(. != null)) | join(" ")' 2>/dev/null)"
        ;;
    esac
    hay=$(printf '%s' "$hay" | tr '[:upper:]' '[:lower:]')
    printf '%s' "$hay" | grep -Eq 'slack|jira|github|confluence|gmail|mail|review|google|docs|wiki' || exit 0
    printf '%s' "$hay" | grep -Eq '(post|send|reply|comment|create_issue|create_page|update_page|add_comment|write|publish|transition|react)' \
      && ask "MCP tool $tool looks like an external write."
    ;;
esac

exit 0
