#!/usr/bin/env bash
# Merge personal keys into ~/.claude/settings.json (dotbot shell step).
#
# An external provisioning tool owns most of this file (apiKeyHelper, env,
# enabledPlugins, otel*, extraKnownMarketplaces) and rewrites it whenever it
# updates. Managing the whole file would mean the two clobbering each other, so
# this merges in only the keys that are genuinely personal and leaves the rest
# of the existing file untouched. Idempotent: safe to re-run every apply.
set -euo pipefail

SETTINGS="${HOME}/.claude/settings.json"
mkdir -p "$(dirname "$SETTINGS")"
current=$(cat "$SETTINGS" 2>/dev/null || true)
[ -n "$current" ] || current='{}'

session_start_context='At the start of any task-oriented session - any interaction where you will use tools and produce deliverables - invoke the task-observer skill before beginning work. This ensures skill improvement opportunities are captured throughout the session. When loading any skill, check the observation log for OPEN observations tagged to that skill and apply their insights to the current work, even if the skill file has not been updated yet. Additionally, the caveman skill is active every session, every response, at ultra intensity by default. Invoke it at the start of the session and keep it active until the user asks for normal mode or asks to stop caveman. Follow the skill own boundaries: use normal prose for security warnings, irreversible-action confirmations, and code, commit, and PR text.'

# Scheduled tasks and /loop prompt before running a skill that declares
# allowed-tools or hooks (Claude Code >= 2.1.325), which stalls an unattended
# loop. Older versions don't know Skill() rules, so only add them once supported.
skill_allow='[]'
ver=$(claude --version 2>/dev/null | grep -oE '^[0-9]+\.[0-9]+\.[0-9]+' || true)
if [ -n "$ver" ] && [ "$(printf '%s\n' 2.1.325 "$ver" | sort -V | head -1)" = 2.1.325 ]; then
  skill_allow=$(cd "$(dirname "$0")/../config/opencode/skills" \
    && ls -d loop-* | jq -R '"Skill(" + . + ")"' | jq -s .)
fi

# shellcheck disable=SC2016
printf '%s' "$current" | jq \
  --arg home "$HOME" \
  --argjson skill_allow "$skill_allow" \
  --arg ctx "$session_start_context" \
  --argjson allow '[
    "Bash(awk:*)",
    "Bash(bash:*)",
    "Bash(cat:*)",
    "Bash(cd:*)",
    "Bash(chmod:*)",
    "Bash(diff:*)",
    "Bash(echo:*)",
    "Bash(find:*)",
    "Bash(git:*)",
    "Bash(grep:*)",
    "Bash(head:*)",
    "Bash(jq:*)",
    "Bash(ln:*)",
    "Bash(ls:*)",
    "Bash(mkdir:*)",
    "Bash(mv:*)",
    "Bash(nu:*)",
    "Bash(sed:*)",
    "Bash(sort:*)",
    "Bash(tail:*)",
    "Bash(uniq:*)",
    "Bash(wc:*)",
    "Bash(which:*)",
    "Glob",
    "Grep",
    "WebSearch"
  ]' '
  # Scalars: personal preferences, safe to assert outright.
  .model                              = "sonnet"
| .effortLevel                        = "medium"
| .fastMode                           = false
| .teammateMode                       = "auto"
| .preferredNotifChannel              = "terminal_bell"
| .skipAutoPermissionPrompt           = true
| .permissions.defaultMode            = "auto"
| .permissions.additionalDirectories  = [$home]
  # Provisioning tool re-adds these on update; they print a banner every launch.
| del(.companyAnnouncements)

  # Union rather than replace: external tooling and per-project prompts add
  # entries here too, and losing them would mean re-approving everything.
| .permissions.allow = ((.permissions.allow // []) + $allow + $skill_allow | unique)

  # Drop any previous copy of this hook before re-adding, so repeated
  # apply runs stay idempotent.
| .hooks.SessionStart = ((.hooks.SessionStart // [])
    | map(select((.hooks[0].command // "") | test("task-observer|/\\.claude/hooks/") | not))
    + [{
        hooks: [{
          type: "command",
          timeout: 5,
          command: ($home + "/.claude/hooks/memory-size-check.sh")
        }]
      }, {
        matcher: "compact",
        hooks: [{
          type: "command",
          timeout: 5,
          command: ($home + "/.claude/hooks/post-compact-context.sh")
        }]
      }, {
        hooks: [{
          type: "command",
          timeout: 5,
          command: ("printf '"'"'%s'"'"' " + (
            {hookSpecificOutput: {
              hookEventName: "SessionStart",
              additionalContext: $ctx
            }} | tojson | "'"'"'" + . + "'"'"'"
          ))
        }]
      }])

  # Enforce in hooks what rules/ only states in prose: destructive git, AI
  # attribution, posting as the user, mechanical lint-go conventions.
  # Same drop-then-re-add shape as above to stay idempotent.
| .hooks.PreToolUse = ((.hooks.PreToolUse // [])
    | map(select((.hooks[0].command // "") | test("/\\.claude/hooks/") | not))
    + ([["Bash", "block-dangerous-git.sh"],
        ["Bash", "block-ai-attribution.sh"],
        ["Bash", "lint-go-precommit.sh"],
        ["Bash|mcp__.*", "confirm-public-post.sh"]]
      | map({
          matcher: .[0],
          hooks: [{
            type: "command",
            timeout: 10,
            command: ($home + "/.claude/hooks/" + .[1])
          }]
        })))

  # Long Bash output goes to a file; Claude sees head, tail and the path.
| .hooks.PostToolUse = ((.hooks.PostToolUse // [])
    | map(select((.hooks[0].command // "") | test("/\\.claude/hooks/") | not))
    + [{
        matcher: "Bash",
        hooks: [{
          type: "command",
          timeout: 10,
          command: ($home + "/.claude/hooks/offload-long-output.sh")
        }]
      }])
' > "${SETTINGS}.tmp" && mv "${SETTINGS}.tmp" "$SETTINGS"
echo "✓ claude settings merged -> ${SETTINGS}"
