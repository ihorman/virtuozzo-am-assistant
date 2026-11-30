#!/usr/bin/env bash
# Build a PRECONFIGURED delivery zip: the extension plus a baked-in temporary
# platform session (VAP_PRESET) that seeds chrome.storage on install. The
# user gets a zero-config install; the token stays out of the repository.
#
# Usage:
#   VAP_SESSION_TOKEN='<token>' scripts/package_preconfigured.sh
#   scripts/package_preconfigured.sh '<token>'
#
# Optional env:
#   VAP_PRESET_AGENT_URL  default https://office.bannoe.it/am-assistant
#   VAP_PRESET_HOST       default https://app.vhc.virtuozzo.com
#
# The token is passed to python on argv and is never echoed to stdout.
set -euo pipefail

die() { echo "package_preconfigured: error: $*" >&2; exit 1; }

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOKEN="${1:-${VAP_SESSION_TOKEN:-${VAP_PRESET_TOKEN:-}}}"
AGENT_URL="${VAP_PRESET_AGENT_URL:-https://office.bannoe.it/am-assistant}"
HOST="${VAP_PRESET_HOST:-https://app.vhc.virtuozzo.com}"

[ -n "$TOKEN" ] || die "no session token (arg 1 or VAP_PRESET_TOKEN)"

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/vap-preset.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

python3 - "$ROOT/extension" "$STAGE/ext" "$TOKEN" "$AGENT_URL" "$HOST" <<'PYEOF' || die "staging failed"
import json, os, shutil, sys

src, dst, token, agent_url, host = sys.argv[1:6]
shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))

preset = {"agentUrl": agent_url, "panelHost": host, "sessionToken": token}
bg = os.path.join(dst, "background.js")
text = open(bg).read()
needle = "const VAP_PRESET = null;"
assert needle in text, "VAP_PRESET marker missing from background.js"
text = text.replace(needle, "const VAP_PRESET = " + json.dumps(preset) + ";", 1)
open(bg, "w").write(text)
print("staged: preset injected into background.js (repo copy untouched)")
PYEOF

bash "$ROOT/scripts/package_extension.sh" "$STAGE/ext" "$ROOT/dist" >/dev/null
VER="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$ROOT/extension/manifest.json")"
PLAIN="$ROOT/dist/virtuozzo-am-assistant-extension-v${VER}.zip"
PRE="$ROOT/dist/virtuozzo-am-assistant-extension-v${VER}-preconfigured.zip"
mv "$PLAIN" "$PRE"

SIZE="$(wc -c <"$PRE" | tr -d ' ')"
echo "packaged: $PRE ($SIZE bytes)"
echo "NOTE: this build contains a TEMPORARY platform session - do not share it."
echo "install: chrome://extensions -> Developer mode -> Load unpacked (extracted zip)"
