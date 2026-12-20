#!/usr/bin/env bash
# handover.sh - keep a HANDOVER.md in each board's project, so another Claude can take the work over (for example
# when the Claude login changes), and do that take-over. Run from the laptop:
#
#   bash handover.sh --install              put the handover support on the server (both boards; changes nothing
#                                           else: the daily update stays off until --on)
#   bash handover.sh --on  [--at 05:30]     the board's Claude updates HANDOVER.md every day (time in CAT)
#   bash handover.sh --off                  stop the daily update (HANDOVER.md stays as it is)
#   bash handover.sh --now [--wait]         ask for an update at Claude's next idle moment (--wait: until it's written)
#   bash handover.sh --status               on or off, when it last ran, how old HANDOVER.md is
#   bash handover.sh --switch               hand over to a new Claude (e.g. a new login): a final HANDOVER.md, then
#                                           the next Claude starts a new conversation from it (steps are printed)
#   --env fff|cga   which board (default fff)      --remote USER@HOST (default claude@192.168.68.104)
#
# How it works: the board's watcher (board-watch.py, which already wakes Claude for board questions) types the
# handover request into Claude's session once a day when Claude is idle, if "handover" is on in its config.json.
# For --switch, a "fresh-start" file makes Claude's restart loop start a new conversation with a prompt to read
# HANDOVER.md first, instead of continuing the old one. HANDOVER.md is kept out of git (.git/info/exclude).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REMOTE="${QABOARD_REMOTE:-claude@192.168.68.104}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_claude_media}"
ENV=fff; MODE=""; AT=""; WAIT=0
while [ $# -gt 0 ]; do
  case "$1" in
    --install|--on|--off|--now|--status|--switch) MODE="${1#--}" ;;
    --at) AT="${2:?--at needs HH:MM}"; shift ;;
    --wait) WAIT=1 ;;
    --env) ENV="${2:?--env needs fff or cga}"; shift ;;
    --remote) REMOTE="${2:?--remote needs USER@HOST}"; shift ;;
    -h|--help|"") sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
[ -n "$MODE" ] || { sed -n '2,22p' "$0"; exit 0; }
case "$ENV" in
  fff) WATCH=board-watch; WT=web-terminal; PROJ=html ;;
  cga) WATCH=board-watch-cga; WT=web-terminal-cga; PROJ=CGAPortal ;;
  *) echo "--env: fff or cga" >&2; exit 2 ;;
esac
[ -z "$AT" ] || [[ "$AT" =~ ^[0-2][0-9]:[0-5][0-9]$ ]] || { echo "--at: HH:MM" >&2; exit 2; }
rsh() { ssh -i "$SSH_KEY" -o ServerAliveInterval=30 "$REMOTE" "$@"; }
D='$HOME/docker'

install() {
  local W="$HERE/board-watch.py"
  [ -f "$W" ] || W="$HERE/../watcher/board-watch.py"
  [ -f "$W" ] || { echo "board-watch.py must be next to this script" >&2; exit 1; }
  echo "== Putting the handover support on $REMOTE"
  for w in board-watch board-watch-cga; do
    rsh "test -d $D/$w" || continue
    rsh "cp -p $D/$w/board-watch.py $D/$w/board-watch.py.bak-\$(date +%F-%H%M) && cat > $D/$w/board-watch.py.new && \
         python3 -m py_compile $D/$w/board-watch.py.new && mv $D/$w/board-watch.py.new $D/$w/board-watch.py" < "$W"
    echo "   $w: watcher updated (the daily handover is off until --on)"
  done
  # Claude's restart loop: a 'fresh-start' file next to it starts a new conversation from HANDOVER.md
  rsh python3 - <<'PY'
import os, re, time
home = os.path.expanduser("~")
fn = '''handover_prompt() {
  echo "[handover] You are taking over this project from another Claude (for example after the Claude login changed), with none of its memory. Before anything else read HANDOVER.md in this folder, then CLAUDE.md and .claude/startup.md (do the start-up tasks it lists). Run feedback_required and check_inbox on the QA board, then post a short reply on the board's Feedback required question saying you have taken over and what you understand is next. Then carry on with the work."
}
'''
for wt in ("web-terminal", "web-terminal-cga"):
    p = os.path.join(home, "docker", wt, "claude-loop.sh")
    if not os.path.isfile(p):
        continue
    s = open(p).read()
    if "fresh-start" in s:
        print("   %s: restart loop already knows fresh-start" % wt); continue
    old = '  "$BOX" -c "$@" "$(prompt)"; rc=$?\n'
    if old not in s or "\nstop=0; quick=0\n" not in s:
        print("   %s: claude-loop.sh isn't the expected one; left as it is (--switch won't start fresh)" % wt); continue
    s = s.replace("\nstop=0; quick=0\n", "\n" + fn + "stop=0; quick=0\n", 1)
    s = s.replace(old, '  if [ -f "$HERE/fresh-start" ]; then   # a handover (handover.sh --switch): a new conversation\n'
                       '    rm -f "$HERE/fresh-start"\n'
                       '    "$BOX" "$@" "$(handover_prompt)"; rc=$?\n'
                       '  else\n'
                       '    "$BOX" -c "$@" "$(prompt)"; rc=$?\n'
                       '  fi\n', 1)
    open(p + ".bak-" + time.strftime("%Y-%m-%d-%H%M"), "w").write(open(p).read())
    open(p + ".new", "w").write(s)
    os.chmod(p + ".new", 0o755)
    os.replace(p + ".new", p)
    print("   %s: restart loop can now start fresh from HANDOVER.md" % wt)
for proj in ("html", "CGAPortal"):
    ex = os.path.join(home, "docker", "projects", proj, ".git", "info", "exclude")
    if os.path.isdir(os.path.dirname(ex)):
        t = open(ex).read() if os.path.exists(ex) else ""
        if "HANDOVER.md" not in t.split():
            open(ex, "a").write(("" if t.endswith("\n") or not t else "\n") + "HANDOVER.md\n")
        print("   %s: HANDOVER.md kept out of git" % proj)
PY
  restart_watchers board-watch board-watch-cga
}

restart_watchers() {   # run.sh starts the watcher again within 10 seconds
  for w in "$@"; do rsh "pkill -f '$w/[b]oard-watch.py$' && echo '   $w: watcher restarted' || true"; done
}

set_config() {   # handover on/off (and the time) in that board's watcher config
  rsh python3 - "$ENV" "$WATCH" "$1" "${AT:-same}" <<'PY'
import json, os, sys
env, watch, on, at = sys.argv[1], sys.argv[2], sys.argv[3] == "on", sys.argv[4].replace("same", "")
p = os.path.expanduser("~/docker/%s/config.json" % watch)
d = json.load(open(p))
d["handover"] = on
if at:
    d["handover_at"] = at
d.setdefault("handover_at", "05:30"); d.setdefault("handover_tz", "Africa/Maputo")
open(p + ".tmp", "w").write(json.dumps(d, indent=1)); os.replace(p + ".tmp", p)
print("%s: daily handover %s%s" % (env.upper(), "ON at %s %s" % (d["handover_at"], d["handover_tz"]) if on else "OFF", ""))
PY
}

status() {
  rsh python3 - "$ENV" "$WATCH" "$PROJ" "$WT" <<'PY'
import json, os, sys, time, re, subprocess
env, watch, proj, wt = sys.argv[1:5]
h = os.path.expanduser("~/docker")
try:
    c = json.load(open(os.path.join(h, watch, "config.json")))
except Exception:
    c = {}
print("%s board" % env.upper())
print("  daily handover:  %s" % (("ON at %s %s" % (c.get("handover_at", "05:30"), c.get("handover_tz", "Africa/Maputo")))
                                  if c.get("handover") else "off"))
src = open(os.path.join(h, watch, "board-watch.py")).read() if os.path.exists(os.path.join(h, watch, "board-watch.py")) else ""
print("  watcher:         %s, %s" % ("running" if subprocess.run(["pgrep", "-f", watch + "/[b]oard-watch.py"], capture_output=True).returncode == 0 else "NOT running",
                                     "has the handover support" if "HANDOVER_PROMPT" in src else "needs --install"))
try:
    s = json.load(open(os.path.join(h, watch, "handover-state.json")))
    print("  last asked:      %s (%s)" % (s.get("at"), s.get("why")))
except Exception:
    print("  last asked:      never")
print("  asked for now:   %s" % ("yes, at Claude's next idle moment" if os.path.exists(os.path.join(h, watch, "handover.now")) else "no"))
f = os.path.join(h, "projects", proj, "HANDOVER.md")
if os.path.exists(f):
    t = open(f, errors="replace").read()
    m = re.search(r"(?im)^.*last updated[^\n]*", t)
    age = (time.time() - os.path.getmtime(f)) / 3600
    print("  HANDOVER.md:     %d lines, written %.0f hours ago%s" % (t.count("\n"), age, (" - " + m.group(0).strip()[:80]) if m else ""))
else:
    print("  HANDOVER.md:     not written yet")
print("  next start:      %s" % ("NEW conversation from HANDOVER.md (fresh-start is set)" if os.path.exists(os.path.join(h, wt, "fresh-start"))
                                  else "continues the current conversation"))
PY
}

ask_now() {
  rsh "touch $D/$WATCH/handover.now"
  echo "$ENV: asked for a HANDOVER.md update at Claude's next idle moment (watch it on the board's Live tab)."
  if [ "$WAIT" = 1 ]; then
    local before; before="$(rsh "stat -c %Y $D/projects/$PROJ/HANDOVER.md 2>/dev/null || echo 0")"
    printf 'Waiting for HANDOVER.md to be written (up to 30 minutes)'
    for _ in $(seq 1 180); do
      sleep 10; printf '.'
      now="$(rsh "stat -c %Y $D/projects/$PROJ/HANDOVER.md 2>/dev/null || echo 0")"
      if [ "$now" != "$before" ]; then
        sleep 60   # Claude may still be adding to it
        echo; echo "HANDOVER.md is written."; return 0
      fi
    done
    echo; echo "Not written yet after 30 minutes (Claude busy?). Check the Live tab, or run --now again later." >&2; return 1
  fi
}

case "$MODE" in
  install) install ;;
  on) set_config on; restart_watchers "$WATCH" ;;
  off) set_config off; restart_watchers "$WATCH" ;;
  status) status ;;
  now) ask_now ;;
  switch)
    echo "== Handing $ENV over to a new Claude"
    echo "1. The current Claude writes a final HANDOVER.md"
    WAIT=1; ask_now || { echo "Run again once it's written, or add the steps below by hand." >&2; exit 1; }
    rsh "touch $D/$WT/fresh-start"
    echo "2. The next Claude will start a NEW conversation from HANDOVER.md (instead of continuing this one)."
    cat <<EOF
3. Now, in the board's web terminal (Live tab -> Open terminal, admin key), or over ssh with
     ssh -t -i $SSH_KEY $REMOTE tmux -L $( [ "$ENV" = fff ] && echo claudebox || echo claudebox-cga ) attach
   a) type  /login  and sign in with the new account (it shows a link and asks for the code)
   b) type  /exit
   Claude's restart loop then starts the new Claude, which reads HANDOVER.md, CLAUDE.md and .claude/startup.md,
   checks the board, and replies on the Feedback required question that it has taken over.
Changed your mind before step 3b?  ssh -i $SSH_KEY $REMOTE rm ~/docker/$WT/fresh-start
EOF
    ;;
esac
