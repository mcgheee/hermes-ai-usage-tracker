#!/usr/bin/env bash
# One-time setup for the private browser used by the Honcho and OpenDesign
# balance readers. Installs Playwright into an isolated runtime (no browser
# download: the system Chrome is used) and keeps it out of the repository.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
runtime=${AI_USAGE_TRACKER_BROWSER_RUNTIME:-${XDG_DATA_HOME:-$HOME/.local/share}/ai-usage-tracker/browser-runtime}

umask 077
mkdir -p "$(dirname "$runtime")"

python3 -m venv "$runtime"
"$runtime/bin/pip" install --disable-pip-version-check --quiet --upgrade pip
"$runtime/bin/pip" install --disable-pip-version-check --quiet -r "$here/../requirements-browser.txt"
# Headless reads use Playwright's Firefox build; login uses the system Firefox.
"$runtime/bin/playwright" install firefox

echo "Browser runtime ready: $runtime/bin/python"
echo "Next: sign in once with $here/browser-login honcho (and opendesign)."
