#!/usr/bin/env bash
# backup-boards.sh - back up the QA boards on the server to this laptop, each board in its own folder:
#   ~/claude/Qaboard/backups/<board>/<date_time>/
#     qaboard-<board>-restart-<stamp>.zip    everything needed to start that board again on a new machine with all
#                                            it knows (questions, answers, users, settings, Claude's memory and
#                                            current conversation, the project's knowledge, scripts, cron)
#                                            + RESTORE.md and restore.sh. No passwords, keys or logins: RESTORE.md
#                                            says what goes where.
#     qaboard-<board>-documents-<stamp>.zip  every document on the board, by active or resolved / uploaded or by
#                                            Claude, with index.csv
#
#   bash backup-boards.sh                  both boards
#   bash backup-boards.sh --fff            only the FFF board      (--cga: only the CGA board)
#   bash backup-boards.sh --cga --no-docs  only the CGA board's restart zip
#   --full-history   keep all of Claude's past conversations too (several GB more)
#   --keep N         backups kept per board on the laptop (default 5)
#   --remote USER@HOST   the server (default claude@192.168.68.104)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REMOTE="${QABOARD_REMOTE:-claude@192.168.68.104}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_claude_media}"
DEST_ROOT="${QABOARD_BACKUPS:-$HOME/claude/Qaboard/backups}"
KEEP=5; ARGS=(); BOARDS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --fff|--cga) BOARDS+=("${1#--}") ;;
    --board|--env) case "${2:-}" in fff|cga) BOARDS+=("$2") ;; both) BOARDS+=(fff cga) ;;
                     *) echo "$1: fff, cga or both" >&2; exit 2 ;; esac; shift ;;
    --no-docs|--full-history) ARGS+=("$1") ;;
    --keep) KEEP="${2:?--keep needs a number}"; shift ;;
    --remote) REMOTE="${2:?--remote needs USER@HOST}"; shift ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
[ ${#BOARDS[@]} -gt 0 ] || BOARDS=(fff cga)
for b in "${BOARDS[@]}"; do ARGS+=(--board "$b"); done
PY="$HERE/board-backup.py"
[ -f "$PY" ] || { echo "board-backup.py must be next to this script ($HERE)" >&2; exit 1; }
SSH=(ssh -i "$SSH_KEY" -o ServerAliveInterval=30 "$REMOTE")
TMP=board-backup-tmp
LOG="$(mktemp)"; trap 'rm -f "$LOG"' EXIT

echo "== Backing up ${BOARDS[*]} on $REMOTE (a few minutes)"
"${SSH[@]}" "df -h ~ | tail -1 | awk '{print \"   free on the server: \" \$4}'"
"${SSH[@]}" "python3 - ~/$TMP ${ARGS[*]}" < "$PY" | tee "$LOG"
grep -q '^DONE ' "$LOG" || { echo "The backup didn't finish (see above)." >&2; exit 1; }

for b in "${BOARDS[@]}"; do
  STAMP="$("${SSH[@]}" "ls ~/$TMP/$b 2>/dev/null | sed -n 's/^qaboard-$b-restart-\(.*\)\.zip$/\1/p' | tail -1")"
  [ -n "$STAMP" ] || { echo "No backup was made for $b." >&2; continue; }
  DEST="$DEST_ROOT/$b/$STAMP"
  mkdir -p "$DEST"
  echo "== $b: copying to $DEST"
  scp -q -i "$SSH_KEY" -o ServerAliveInterval=30 "$REMOTE:$TMP/$b/qaboard-$b-*-$STAMP.zip" "$DEST/"
  for f in "$DEST"/*.zip; do   # check the copies are whole before the server's are removed
    python3 -c 'import sys,zipfile; sys.exit(1 if zipfile.ZipFile(sys.argv[1]).testzip() else 0)' "$f" \
      || { echo "$f is damaged; the server copy is kept in ~/$TMP/$b" >&2; exit 1; }
  done
  "${SSH[@]}" "rm -rf ~/$TMP/$b"
  chmod 600 "$DEST"/*.zip
  ls -lh "$DEST" | tail -n +2 | awk '{print "   " $5 "  " $9}'
  # keep the newest KEEP backups of this board
  ls -1d "$DEST_ROOT/$b"/*/ 2>/dev/null | sort | head -n "-$KEEP" | while read -r old; do
    rm -rf "$old"; echo "   removed old backup $b/$(basename "$old")"; done
done
"${SSH[@]}" "rmdir ~/$TMP 2>/dev/null; true"
echo "To restore a board on a new machine: unzip its restart zip and follow RESTORE.md."
