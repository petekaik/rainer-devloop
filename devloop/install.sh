#!/bin/sh
# Install the dev loop's launchd agents. Usage: install.sh [--from <local checkout>] | --uninstall
# DEVLOOP_HOME overrides ~/.rainer-devloop; DEVLOOP_NO_LAUNCHCTL=1 renders everything but skips launchctl.
set -eu
GH=https://github.com/owner/private-repo.git
DH=${DEVLOOP_HOME:-$HOME/.rainer-devloop}
LA=$HOME/Library/LaunchAgents
ENVDIR=$HOME/.config/rainer-devloop
ENVF=$ENVDIR/env
LABELS="com.rainer.devloop com.rainer.devloop.digest"
SRC=$GH
uid=$(id -u)

lc() { [ -n "${DEVLOOP_NO_LAUNCHCTL:-}" ] || launchctl "$@"; }

if [ "${1:-}" = "--uninstall" ]; then
  for l in $LABELS; do lc bootout "gui/$uid/$l" 2>/dev/null || true; rm -f "$LA/$l.plist"; done
  echo "uninstalled; env file and $DH state left in place"
  exit 0
fi
case "${1:-}" in
  "") ;;
  --from) SRC=${2:-}; [ -n "$SRC" ] || { echo "usage: install.sh [--from <path>] | --uninstall" >&2; exit 2; } ;;
  *) echo "usage: install.sh [--from <path>] | --uninstall" >&2; exit 2 ;;
esac

PY=$(command -v python3) || { echo "python3 not found" >&2; exit 1; }
# launchd's PATH has no nvm/volta dirs: put node's own dir first. Without node the loop refuses work.
if NODE=$(command -v node); then NODE_DIR=$(dirname "$NODE"); else
  NODE_DIR=/usr/local/bin; echo "WARN: node not found; the loop will refuse to work until it is" >&2; fi
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$DH/logs" "$DH/work" "$LA"

for c in app repo; do
  [ -e "$DH/$c/.git" ] && continue
  git clone -q "$SRC" "$DH/$c"
  git -C "$DH/$c" remote set-url origin "$GH"
done

# env file: create 0600 in a 0700 dir; append only the keys that are missing; never print it
umask 077
mkdir -p "$ENVDIR"; chmod 700 "$ENVDIR"
[ -e "$ENVF" ] || : > "$ENVF"
chmod 600 "$ENVF"
[ -s "$ENVF" ] && [ -n "$(tail -c1 "$ENVF")" ] && echo >> "$ENVF"  # no trailing newline: keep the last line intact
add() { k=${1%%=*}; grep -q "^#* *${k#\#}=" "$ENVF" || echo "$1" >> "$ENVF"; }
# optional keys with a code default stay commented, since an empty value would override the default
for kv in CLAUDE_CODE_OAUTH_TOKEN=paste-your-token-here OPENROUTER_API_KEY=paste-your-key-here \
  DEVLOOP_RAINER_HOST= DEVLOOP_DISCORD_CHANNEL= DEVLOOP_DISCORD_WEBHOOK= DEVLOOP_RAINER_HOME= DEVLOOP_DOCKER= \
  "#RAINER_SSH=prod-container" "#DEVLOOP_NAS_SSH=prod-host" "#DEVLOOP_OLLAMA_URL=http://localhost:11434" "#DEVLOOP_MAX_RUNS_PER_HOUR=2" \
  "#DEVLOOP_MAX_RUNS_PER_DAY=8" "#DEVLOOP_MAX_CONSECUTIVE_FAILURES=3" "#DEVLOOP_STALL_MINUTES=45" \
  "#DEVLOOP_AGENT_TIMEOUT=1800" "#DEVLOOP_CI_TIMEOUT=1200"; do add "$kv"; done

for l in $LABELS; do
  sed -e "s#@PYTHON@#$PY#g" -e "s#@NODE_DIR@#$NODE_DIR#g" -e "s#@DEVLOOP_HOME@#$DH#g" -e "s#@HOME@#$HOME#g" \
    "$here/launchd/$l.plist.in" > "$LA/$l.plist"
  plutil -lint "$LA/$l.plist" >/dev/null
  lc bootout "gui/$uid/$l" 2>/dev/null || true
  lc bootstrap "gui/$uid" "$LA/$l.plist"
done
echo "installed $LABELS (python: $PY, node dir: $NODE_DIR). Edit $ENVF to set the tokens."
