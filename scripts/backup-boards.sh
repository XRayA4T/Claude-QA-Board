#!/usr/bin/env bash
# backup-boards.sh - back up the QA boards on the server to this laptop, as two zips in
# ~/claude/Qaboard/backups/<date_time>/:
#   qaboard-restart-<stamp>.zip    everything needed to start both boards again on a new machine, with all they
#                                  know (questions, answers, users, settings, Claude's memory and current
#                                  conversations, project knowledge, scripts, cron) + RESTORE.md and restore.sh.
#                                  No passwords, keys or logins: RESTORE.md says what goes where.
#   qaboard-documents-<stamp>.zip  every document on both boards, by board / active or resolved / uploaded or
#                                  by Claude, with index.csv
#
#   bash backup-boards.sh                 both zips
#   bash backup-boards.sh --no-docs       only the restart zip
#   bash backup-boards.sh --full-history  keep all of Claude's past conversations too (several GB more)
#   --keep N    backups kept on the laptop (default 5)     --remote USER@HOST (default claude@192.168.68.104)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REMOTE="${QABOARD_REMOTE:-claude@192.168.68.104}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_claude_media}"
DEST_ROOT="${QABOARD_BACKUPS:-$HOME/claude/Qaboard/backups}"
KEEP=5; ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --no-docs|--full-history) ARGS+=("$1") ;;
    --keep) KEEP="${2:?--keep needs a number}"; shift ;;
    --remote) REMOTE="${2:?--remote needs USER@HOST}"; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
PY="$HERE/board-backup.py"
[ -f "$PY" ] || { echo "board-backup.py must be next to this script ($HERE)" >&2; exit 1; }
SSH=(ssh -i "$SSH_KEY" -o ServerAliveInterval=30 "$REMOTE")
TMP=board-backup-tmp

echo "== Making the backup on $REMOTE (a few minutes)"
"${SSH[@]}" "df -h ~ | tail -1 | awk '{print \"   free on the server: \" \$4}'"
"${SSH[@]}" "python3 - ~/$TMP ${ARGS[*]:-}" < "$PY" | tee /tmp/board-backup.$$.log
grep -q '^DONE ' /tmp/board-backup.$$.log || { echo "The backup didn't finish (see above)." >&2; rm -f /tmp/board-backup.$$.log; exit 1; }
rm -f /tmp/board-backup.$$.log

STAMP="$("${SSH[@]}" "ls ~/$TMP | sed -n 's/^qaboard-restart-\(.*\)\.zip$/\1/p' | tail -1")"
DEST="$DEST_ROOT/$STAMP"
mkdir -p "$DEST"
echo "== Copying to $DEST"
scp -i "$SSH_KEY" -o ServerAliveInterval=30 "$REMOTE:$TMP/qaboard-*-$STAMP.zip" "$DEST/"
# check the copies are whole before removing them from the server
for f in "$DEST"/*.zip; do
  python3 -c 'import sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); b=z.testzip(); sys.exit(1 if b else 0)' "$f" \
    || { echo "$f is damaged; the server copy is kept in ~/$TMP" >&2; exit 1; }
done
"${SSH[@]}" "rm -rf ~/$TMP"
chmod 600 "$DEST"/*.zip
echo "== Saved:"; ls -lh "$DEST" | tail -n +2 | awk '{print "   " $5 "  " $9}'

# keep the newest KEEP backups
ls -1d "$DEST_ROOT"/*/ 2>/dev/null | sort | head -n "-$KEEP" | while read -r old; do rm -rf "$old"; echo "   removed old backup $(basename "$old")"; done
echo "To restore on a new machine: unzip the restart zip and follow RESTORE.md."
