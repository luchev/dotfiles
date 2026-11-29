#!/bin/bash
# Restore ALL SSH keys from Bitwarden SSH Key items (type 5).
# Iterates every SSH key item in the vault and writes to ~/.ssh/<name>.

set -euo pipefail

SSH_DIR="$HOME/.ssh"
mkdir -p "$SSH_DIR"
chmod 700 "$SSH_DIR"

BW_ARGS=(--nointeraction)
[ -n "${BW_SESSION:-}" ] && BW_ARGS+=(--session "$BW_SESSION")

bw_status() { bw "${BW_ARGS[@]}" status 2>/dev/null | jq -r '.status // "unknown"'; }

status="$(bw_status || echo unknown)"
if [ "$status" != "unlocked" ]; then
    echo "✗ bitwarden vault not unlocked (status: $status). run: export BW_SESSION=\$(bw unlock --raw)" >&2
    exit 1
fi

restored=0
skipped=0
agent_added=0

while IFS= read -r entry; do
    [ -z "$entry" ] && continue
    item_name=$(echo "$entry" | jq -r '.name')
    priv_key=$(echo "$entry" | jq -r '.privateKey // ""')
    pub_key=$(echo "$entry" | jq -r '.publicKey // ""')

    if [ -z "$priv_key" ]; then
        skipped=$((skipped + 1))
        continue
    fi

    # Derive filename: "ssh hetzner" → "hetzner"
    file_name=$(echo "$item_name" \
        | tr '[:upper:]' '[:lower:]' \
        | sed 's/^ssh[ _-]*//' \
        | sed 's/[^a-zA-Z0-9._-]/_/g')
    [ -z "$file_name" ] && file_name=$(echo "$item_name" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-zA-Z0-9._-]/_/g')

    priv_path="$SSH_DIR/$file_name"
    echo "$priv_key" > "$priv_path"
    chmod 600 "$priv_path"

    if [ -n "$pub_key" ]; then
        pub_path="$SSH_DIR/$file_name.pub"
        echo "$pub_key" > "$pub_path"
        chmod 644 "$pub_path"
    fi

    if [ -n "${SSH_AUTH_SOCK:-}" ] && ssh-add "$priv_path" >/dev/null 2>&1; then
        agent_added=$((agent_added + 1))
    fi
    restored=$((restored + 1))
done < <(bw "${BW_ARGS[@]}" list items | jq -c '.[] | select(.type == 5) | {id, name, privateKey: .sshKey.privateKey, publicKey: .sshKey.publicKey}')

msg="ssh: ${restored} keys restored"
[ "$skipped" -gt 0 ] && msg="$msg, ${skipped} skipped"
[ -n "${SSH_AUTH_SOCK:-}" ] && msg="$msg, ${agent_added} agent-added"
echo "✓ $msg"
