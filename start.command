#!/bin/bash
# ダブルクリックで画面を開く。ログイン時にも自動で起動する。解除: ./start.command remove
set -euo pipefail
cd "$(dirname "$0")"
case "$PWD/" in "$HOME"/Downloads/*|"$HOME"/Desktop/*|"$HOME"/Documents/*)
  echo "このフォルダは macOS の保護で自動起動できません。ホームフォルダ（$HOME）の直下などに移してから、もう一度開いてください。"; exit 1;; esac
LABEL=local.calsync
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = remove ]; then rm -f "$PLIST"; echo "自動起動を解除しました"; exit; fi
[ -x .venv/bin/python ] || { python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt; }
mkdir -p "$HOME/Library/LaunchAgents"
.venv/bin/python - "$PLIST" "$LABEL" "$PWD" <<'PY'
import plistlib, sys
path, label, here = sys.argv[1:]
with open(path, "wb") as f:
    plistlib.dump({"Label": label, "RunAtLoad": True, "KeepAlive": True,
                   "ProgramArguments": [f"{here}/.venv/bin/python", "-u", f"{here}/app.py"],
                   "StandardOutPath": f"{here}/calsync.log",
                   "StandardErrorPath": f"{here}/calsync.log"}, f)
PY
for _ in 1 2 3 4 5; do launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break; sleep 1; done
for _ in 1 2 3 4 5 6 7 8 9 10; do curl -fs -o /dev/null http://127.0.0.1:8765/ && break; sleep 1; done
open http://127.0.0.1:8765/
