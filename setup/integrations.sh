#!/usr/bin/env bash
# Setup shell integrations: zoxide, atuin, pueue daemon, argc completions,
# gitconfig include, and local config stubs.
set -euo pipefail

DOTFILES="${DOTFILES:-${HOME}/.dotfiles}"

skips=()
acts=()

# ── Zoxide nushell init ────────────────────────────────────────────────────
if [ ! -f "${HOME}/.zoxide.nu" ]; then
    zoxide init nushell > "${HOME}/.zoxide.nu"
    acts+=("zoxide.nu")
else
    skips+=("zoxide.nu")
fi

# ── Atuin nushell init ─────────────────────────────────────────────────────
if [ ! -f "${HOME}/.local/share/atuin/init.nu" ]; then
    mkdir -p "${HOME}/.local/share/atuin"
    atuin init --disable-up-arrow nu > "${HOME}/.local/share/atuin/init.nu"
    acts+=("atuin init.nu")
else
    skips+=("atuin init.nu")
fi

# ── Pueue daemon (systemd systems only) ────────────────────────────────────
if command -v pueued >/dev/null 2>&1 && command -v systemctl >/dev/null 2>&1; then
    systemctl --user enable pueued >/dev/null 2>&1 || true
    systemctl --user start pueued >/dev/null 2>&1 || true
    acts+=("pueue daemon")
else
    skips+=("pueue")
fi

# ── argc-completions tools ─────────────────────────────────────────────────
if [ -d "${DOTFILES}/argc-completions" ]; then
    dl_log="$(mktemp)"
    if (cd "${DOTFILES}/argc-completions" && ./scripts/download-tools.sh >"$dl_log" 2>&1); then
        if grep -Eq '^(download |fetch |successfully installed )' "$dl_log"; then
            echo "→ argc tools download"
            cat "$dl_log"
            acts+=("argc tools")
        fi
    else
        echo "! argc tools download failed (non-fatal)"
        [ -s "$dl_log" ] && cat "$dl_log"
    fi
    rm -f "$dl_log"
else
    echo "! argc-completions dir missing"
fi

# ── argc completions for nushell ───────────────────────────────────────────
ARG_BIN="${DOTFILES}/argc-completions/bin/argc"
if command -v "${ARG_BIN}" >/dev/null 2>&1; then
    mkdir -p "${DOTFILES}/argc-completions/tmp"
    if "${ARG_BIN}" --argc-completions nushell > "${DOTFILES}/argc-completions/tmp/argc-completions.nu" 2>/dev/null; then
        acts+=("argc completions")
    else
        echo "! argc completions generation failed"
    fi
else
    skips+=("argc completions")
fi

# ── Local config stubs ─────────────────────────────────────────────────────
mkdir -p "${HOME}/.config/nushell"
touch "${HOME}/.config/nushell/local.nu" "${HOME}/.config/nushell/local-env.nu"
mkdir -p "${HOME}/Library/Application Support/nushell"
touch "${HOME}/Library/Application Support/nushell/local.nu" \
      "${HOME}/Library/Application Support/nushell/local-env.nu"

if [ "${#skips[@]}" -gt 0 ]; then
    IFS=', '; echo "· skip: ${skips[*]}"; unset IFS
fi
if [ "${#acts[@]}" -gt 0 ]; then
    IFS=', '; echo "✓ ${acts[*]}"; unset IFS
else
    echo "✓ integrations up to date"
fi

