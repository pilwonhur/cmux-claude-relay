#!/usr/bin/env bash
# Install the cmux-dev-relay skill into an OpenClaw agent workspace.
#
#   ./openclaw-skill/install.sh                     # default: ~/.openclaw/workspace
#   ./openclaw-skill/install.sh /path/to/workspace  # another agent workspace
#
# Fills {{RELAY_DIR}} (this repository) and {{OPENCLAW_WORKSPACE}} into the template and
# writes <workspace>/skills/cmux-dev-relay/SKILL.md. Run it again after updating the repo.
set -euo pipefail

RELAY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKSPACE="${1:-$HOME/.openclaw/workspace}"
SRC="$RELAY_DIR/openclaw-skill/cmux-dev-relay/SKILL.md"
DEST_DIR="$WORKSPACE/skills/cmux-dev-relay"

if [ ! -d "$WORKSPACE" ]; then
  echo "OpenClaw workspace not found: $WORKSPACE" >&2
  exit 1
fi
WORKSPACE="$(cd "$WORKSPACE" && pwd)"
mkdir -p "$DEST_DIR"

python3 -I - "$SRC" "$DEST_DIR/SKILL.md" "$RELAY_DIR" "$WORKSPACE" <<'PY'
import sys
src, dst, relay_dir, workspace = sys.argv[1:5]
with open(src, encoding="utf-8") as f:
    text = f.read()
text = text.replace("{{RELAY_DIR}}", relay_dir).replace("{{OPENCLAW_WORKSPACE}}", workspace)
with open(dst, "w", encoding="utf-8") as f:
    f.write(text)
PY

echo "installed: $DEST_DIR/SKILL.md"
echo "relay dir: $RELAY_DIR"
if [ "$WORKSPACE" != "$HOME/.openclaw/workspace" ]; then
  echo "note: set \"chris_workspace\": \"$WORKSPACE\" in the relay config.json"
fi
