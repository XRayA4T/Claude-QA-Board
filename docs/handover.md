# Handing a board's Claude over to another Claude

Each board's Claude keeps a **HANDOVER.md** in its project's top folder (on the server: `~/docker/projects/<project>/HANDOVER.md`,
kept out of git). It is written for a capable newcomer with none of the current Claude's memory: what the project is and how to
run and deploy it, how the team works and where the Feedback required list lives, what is in progress and what is waiting on
whom, scheduled jobs, which logins the work needs and where they are kept (never the secrets), gotchas, and a first-steps
checklist.

`scripts/handover.sh` (run from your laptop; `board-watch.py` next to it) manages it:

| Command | What it does |
|---|---|
| `handover.sh --install` | Puts the support on the server, for both boards: the watcher learns the daily handover (off by default), Claude's restart loop learns `fresh-start`, HANDOVER.md goes in `.git/info/exclude` |
| `handover.sh --on [--at 05:30] [--env fff]` | The board's watcher asks its Claude to update HANDOVER.md once a day (time in CAT), when Claude is idle |
| `handover.sh --off [--env fff]` | No more daily updates (the file stays) |
| `handover.sh --now [--wait]` | An update at Claude's next idle moment (`--wait`: until it is written) |
| `handover.sh --status` | On or off, when it last ran, how old HANDOVER.md is, whether the next start is fresh |
| `handover.sh --switch` | The handover itself, see below |

## When the Claude login changes

1. `bash handover.sh --switch --env fff`: the current Claude writes a final HANDOVER.md (the script waits for it), and the
   next start is set to be a **new conversation** that begins from HANDOVER.md.
2. In the board's web terminal: `/login` and sign in with the new account, then `/exit`.
3. The restart loop starts the new Claude. It reads HANDOVER.md, CLAUDE.md and `.claude/startup.md`, runs the start-up tasks,
   checks the board, and replies on the Feedback required question that it has taken over.

A plain login change without a new conversation needs none of this: `/login`, and the same conversation carries on.
The daily HANDOVER.md is also the safety net if a conversation is lost (it is in the board backups too).
