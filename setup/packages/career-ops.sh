#!/usr/bin/env bash
# Install career-ops (AI job-search agent) as a code checkout plus an external
# data root. The checkout lives outside $HOME's dotfiles and the data root is
# separate, so a CV/tracker/report never lands inside the public dotfiles repo.
set -euo pipefail

CAREER_OPS_HOME="${CAREER_OPS_HOME:-${HOME}/.local/share/career-ops}"
CAREER_OPS_DATA="${CAREER_OPS_DATA:-${HOME}/.local/share/career-ops-data}"
REPO="https://github.com/career-ops-hq/career-ops.git"

if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    echo "⚠ Skipping career-ops (node/npm not found)"
    exit 0
fi

if [ -d "${CAREER_OPS_HOME}/.git" ]; then
    echo "Updating career-ops..."
    git -C "${CAREER_OPS_HOME}" pull --ff-only --quiet
else
    echo "Cloning career-ops..."
    mkdir -p "$(dirname "${CAREER_OPS_HOME}")"
    git clone --depth 1 --quiet "${REPO}" "${CAREER_OPS_HOME}"
fi

# Data-root marker file (resolution precedence #2 in the README). Written on
# every run so a fresh clone is re-pointed at the persistent data root.
mkdir -p "${CAREER_OPS_DATA}/data" "${CAREER_OPS_DATA}/reports" "${CAREER_OPS_DATA}/output"
printf '%s\n' "${CAREER_OPS_DATA}" >"${CAREER_OPS_HOME}/.career-ops-data"

echo "Installing career-ops dependencies..."
(cd "${CAREER_OPS_HOME}" && npm install --no-audit --no-fund --loglevel=error)

# PDF generation and posting-liveness checks need a Chromium build owned by
# Playwright. Idempotent: skipped when the binary is already on disk.
PW_BIN="$(cd "${CAREER_OPS_HOME}" && node -e 'console.log(require("playwright").chromium.executablePath())' 2>/dev/null || true)"
if [ -z "${PW_BIN}" ] || [ ! -f "${PW_BIN}" ]; then
    echo "Installing Chromium for Playwright (one-off download)..."
    (cd "${CAREER_OPS_HOME}" && npx --yes playwright install chromium)
else
    echo "✓ Playwright Chromium present"
fi

echo "✓ career-ops ready — code: ${CAREER_OPS_HOME} data: ${CAREER_OPS_DATA}"
