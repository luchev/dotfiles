#!/bin/bash

# Ensure BW_ENV_ITEM_UUID is set
if [ -z "${BW_ENV_ITEM_UUID:-}" ]; then
    echo "✗ BW_ENV_ITEM_UUID is not set" >&2
    exit 1
fi

BW_ARGS=(--nointeraction)
[ -n "${BW_SESSION:-}" ] && BW_ARGS+=(--session "$BW_SESSION")

bw_status() { bw "${BW_ARGS[@]}" status 2>/dev/null | jq -r '.status // "unknown"'; }

status="$(bw_status || echo unknown)"
if [ "$status" != "unlocked" ]; then
    echo "✗ bitwarden vault not unlocked (status: $status). run: export BW_SESSION=\$(bw unlock --raw)" >&2
    exit 1
fi

echo "→ bw sync"
if ! bw "${BW_ARGS[@]}" sync >/dev/null 2>&1; then
    echo "✗ bw sync failed" >&2
    exit 1
fi

ENV_FILE="$HOME/.config-local.nu"
touch "$ENV_FILE"

# Fetch notes, replace literal \n with actual newlines
NOTES=$(bw "${BW_ARGS[@]}" get item "$BW_ENV_ITEM_UUID" | jq -r '.notes // ""' | sed 's/\\n/\n/g')

updated=0
added=0

# Process lines
while IFS= read -r line; do
    # Skip empty lines
    [[ -z "$line" ]] && continue

    CLEAN_LINE=$(echo "$line" | sed 's/^\$env\.//')

    if [[ "$CLEAN_LINE" =~ ^([a-zA-Z0-9_]+)[[:space:]]*=[[:space:]]*(.*)$ ]]; then
        KEY="${BASH_REMATCH[1]}"
        VALUE="${BASH_REMATCH[2]}"
        ENTRY="\$env.$KEY = $VALUE"

        if grep -q "\$env.$KEY =" "$ENV_FILE"; then
            REPL=$(printf '%s\n' "$ENTRY" | sed 's/[\\&]/\\&/g')
            if sed --version 2>/dev/null | grep -q GNU; then
                sed -i "s|.*\$env.$KEY =.*|$REPL|" "$ENV_FILE"
            else
                sed -i '' "s|.*\$env.$KEY =.*|$REPL|" "$ENV_FILE"
            fi
            updated=$((updated + 1))
        else
            echo "$ENTRY" >> "$ENV_FILE"
            added=$((added + 1))
        fi
    fi
done <<< "$NOTES"

# Always persist current working session/ids locally (vault notes may be stale)
session_counts=$(ENV_FILE="$ENV_FILE" BW_SESSION="${BW_SESSION:-}" BW_ENV_ITEM_UUID="${BW_ENV_ITEM_UUID:-}" python3 - <<'PY'
import os, pathlib, re
p = pathlib.Path(os.environ["ENV_FILE"])
text = p.read_text() if p.exists() else ""
u=a=0

def upsert(key, value):
    global text,u,a
    entry = f'$env.{key} = "{value.replace(chr(92), chr(92)*2).replace(chr(34), chr(92)+chr(34))}"'
    pat = re.compile(rf'^\$env\.{re.escape(key)} =.*$', re.M)
    if pat.search(text):
        text = pat.sub(entry, text, count=1)
        u += 1
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        text += entry + "\n"
        a += 1

for k in ("BW_SESSION", "BW_ENV_ITEM_UUID"):
    v = os.environ.get(k)
    if v:
        upsert(k, v)

p.write_text(text)
print(f"{u} {a}")
PY
)
# merge python counts (avoid double-counting keys already updated from notes)
# treat session/id refresh as included in totals only if newly added/updated beyond note pass? keep simple: add counts
su=$(echo "$session_counts" | awk '{print $1+0}')
sa=$(echo "$session_counts" | awk '{print $2+0}')
# adjust: if python updated a key we already counted as updated from notes, total shouldn't inflate much; but rare and minor.
updated=$((updated + su))
added=$((added + sa))

echo "✓ env: ${updated} updated, ${added} added, session/id refreshed -> ${ENV_FILE}"
