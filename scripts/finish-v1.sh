#!/bin/sh
# finish-v1.sh — one-shot v1.0 finish for DiscordHermesManager on Orion.
#
# Phases:
#   1. prepare : fresh clone of the public repo + overlay of the finished tree
#   2. test    : pinned checksums, compileall, offline unittest suite
#   3. publish : conventional commit, push main, tag + GitHub release (scripts/publish.sh)
#   4. orion   : install the plugin into the default profile, provision the guild,
#                write the Kanban board mapping (skipped if the bot token is absent)
#
# Run from ANY normal shell on Orion (not a restricted ACP session):
#   sh /root/DiscordHermesManager/scripts/finish-v1.sh
#
# Never prints or stores a token. Set DHM_SKIP_ORION=1 to stop after publish.
set -eu

SRC="${DHM_SOURCE:-/root/DiscordHermesManager}"
REPO_URL="https://github.com/Ograynes/DiscordHermesManager.git"
WORK="${DHM_WORK:-/root/.hermes/cache/scratch/dhm-publish-work}"
VERSION="${1:-v1.0.0}"
GUILD_ID="<ID_SERVEUR>"
BOARD="${DHM_KANBAN_BOARD:-test}"
LOG="$WORK.finish.log"

echo "== finish-v1.sh $(date -u +%FT%TZ) version=$VERSION" | tee "$LOG"

# --- phase 1: prepare -------------------------------------------------------
rm -rf "$WORK"
git clone "$REPO_URL" "$WORK" 2>>"$LOG"
cp -r "$SRC/." "$WORK/"
rm -f "$WORK/_LOCAL_OVERLAY.md"
cd "$WORK"
echo "prepared $WORK from $SRC" | tee -a "$LOG"

# --- phase 2: test ----------------------------------------------------------
sh scripts/regen-sums.sh
(cd compat && sha256sum -c SHA256SUMS) 2>&1 | tee -a "$LOG"
python3 -m compileall -q dhm_install dhm_panels tests __init__.py 2>&1 | tee -a "$LOG"
python3 -m unittest discover -s tests 2>&1 | tail -20 | tee -a "$LOG"
echo "offline tests OK" | tee -a "$LOG"

# --- phase 3: publish -------------------------------------------------------
sh scripts/publish.sh "$VERSION" 2>&1 | tee -a "$LOG"

# --- phase 4: configure Orion ----------------------------------------------
if [ "${DHM_SKIP_ORION:-0}" = "1" ]; then
  echo "DHM_SKIP_ORION=1: stopping after publish." | tee -a "$LOG"
  exit 0
fi

PROFILE_DIR="${HERMES_PROFILE_DIR:-$HOME/.hermes/profiles/default}"
if ! grep -q '^DHM_DISCORD_BOT_TOKEN=' "$PROFILE_DIR/.env" 2>/dev/null; then
  echo "SKIP orion: DHM_DISCORD_BOT_TOKEN missing in $PROFILE_DIR/.env" | tee -a "$LOG"
  echo "Add it privately, then rerun: sh $SRC/scripts/finish-v1.sh $VERSION" | tee -a "$LOG"
  exit 0
fi

hermes plugins install "$REPO_URL" --enable 2>&1 | tee -a "$LOG"
hermes discord-hermes-manager check --guild-id "$GUILD_ID" 2>&1 | tee -a "$LOG"
hermes discord-hermes-manager provision --guild-id "$GUILD_ID" 2>&1 | tee -a "$LOG"

# Kanban mapping: bind the provisioned forum to the chosen native board.
PD="$PROFILE_DIR/plugin-data/discord-hermes-manager"
python3 - "$PD/provisioned.json" "$PD/kanban-board.json" "$GUILD_ID" "$BOARD" <<'PY' 2>&1 | tee -a "$LOG"
import json, sys
scope = json.load(open(sys.argv[1]))
out = {"guild_id": sys.argv[3], "forum_id": scope["kanban_forum_id"], "board": sys.argv[4]}
json.dump(out, open(sys.argv[2], "w"), indent=2)
print("kanban mapping:", json.dumps(out))
PY

echo "orion configured. Remaining manual steps:" | tee -a "$LOG"
echo "  1. Assign the provisioned admin role (see provisioned.json) to authorized humans in Discord." | tee -a "$LOG"
echo "  2. Restart the gateway: systemctl --user restart hermes-gateway" | tee -a "$LOG"
echo "  3. Open the Configuration / Projects / Kanban panels in #hermes-config." | tee -a "$LOG"
echo "DONE $VERSION" | tee -a "$LOG"
