#!/usr/bin/env python3
"""board-backup.py - run ON THE SERVER (backup-boards.sh sends it over SSH): two zips per QA board, each board in
its own folder (OUT_DIR/<board>/):

  qaboard-<board>-restart-<stamp>.zip    everything needed to start that board on a new machine with all it knows:
        its database (questions, answers, users, settings), code and look, Claude's memory, settings, skills,
        plugins and the current conversation in the board's project, the project's knowledge (CLAUDE.md, .claude/,
        work not on GitHub yet), the scripts and cron lines that run it, and RESTORE.md + restore.sh.
        No secrets: see RESTORE.md.
  qaboard-<board>-documents-<stamp>.zip  every document version on the board, for people:
        <active|resolved>/<uploaded|by-claude>/<doc id> <title>/v<n> <file>, with index.csv. restore.sh --docs
        puts them back where the board keeps them.

Each board's zips are complete on their own: what the boards share (Claude's settings, skills and plugins, the
claude-box launcher, the start-up script) is in each.

Usage: board-backup.py OUT_DIR [--board fff|cga]... [--full-history] [--no-docs]
  --board          only this board (repeat for more; default: every board)
  --full-history   all of Claude's past conversations, not only the current one per project (adds GBs)
  --no-docs        only the restart zips
"""
import csv
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile

HOME = os.path.expanduser("~")
OUT = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else os.path.join(HOME, "board-backup-tmp")
FULL = "--full-history" in sys.argv
DOCS = "--no-docs" not in sys.argv
STAMP = time.strftime("%Y-%m-%d_%H%M")
# each board: its folder, the project its Claude works in, and its own scripts on the server
ALL = {"fff": {"dir": "qaboard", "project": "html", "wt": "web-terminal", "watch": "board-watch"},
       "cga": {"dir": "qaboard-cga", "project": "CGAPortal", "wt": "web-terminal-cga", "watch": "board-watch-cga"}}
WANT = [sys.argv[i + 1] for i, a in enumerate(sys.argv[:-1]) if a == "--board"] or list(ALL)
for _b in WANT:
    if _b not in ALL:
        sys.exit("unknown board %s (fff or cga)" % _b)
DOCKER = os.path.join(HOME, "docker")
STATE = os.path.join(DOCKER, "claude-state")
PACKED = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".zip", ".gz", ".tgz", ".pdf", ".mp4", ".mov", ".docx",
          ".xlsx", ".pptx", ".bundle", ".woff", ".woff2"}
SECRET_TEXT = re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}|"
                         r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
left_out = []          # (what, why) for MANIFEST.txt
included = []          # (arcname, bytes)
warnings = []


def log(*a):
    print(*a, flush=True)


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.0f %s" % (n, u)
        n /= 1024
    return "%.1f TB" % n


class Zip:
    def __init__(self, path):
        self.z = zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True)
        self.names = set()

    def _how(self, name):
        return zipfile.ZIP_STORED if os.path.splitext(name)[1].lower() in PACKED else zipfile.ZIP_DEFLATED

    def file(self, src, arc):
        if arc in self.names or not os.path.isfile(src) or os.path.islink(src):
            return
        try:
            self.z.write(src, arc, compress_type=self._how(arc))
        except OSError as e:
            warnings.append("couldn't read %s: %s" % (src, e))
            return
        self.names.add(arc)
        included.append((arc, os.path.getsize(src)))

    def text(self, arc, data):
        b = data.encode() if isinstance(data, str) else data
        self.z.writestr(arc, b, compress_type=zipfile.ZIP_DEFLATED)
        self.names.add(arc)
        included.append((arc, len(b)))

    def tree(self, src, arc, skip=None):
        """A folder; skip(relative path, is_dir) -> True leaves that out."""
        for root, dirs, files in os.walk(src):
            rel = os.path.relpath(root, src)
            dirs[:] = [d for d in dirs if not (skip and skip(os.path.normpath(os.path.join(rel, d)), True))]
            for f in files:
                r = os.path.normpath(os.path.join(rel, f))
                if skip and skip(r, False):
                    continue
                self.file(os.path.join(root, f), os.path.join(arc, r))

    def close(self):
        self.z.close()


def home(p):
    """Where a file sits in the restart zip: home/<path under ~>, restored to the same place."""
    return os.path.join("home", os.path.relpath(p, HOME))


# ---------------------------------------------------------------- secrets: redact, and say where they go
def redact_url(u):
    return re.sub(r"([?&](?:key|token|secret|password)=)[^&#\"\s]+", r"\1PUT-THE-BOARD-KEY-HERE", u)


def redact_json(o):
    if isinstance(o, dict):
        return {k: ("REDACTED" if re.search(r"(?i)^(key|token|secret|password|api[_-]?key|authorization)$", k)
                    and isinstance(v, str) else redact_json(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact_json(v) for v in o]
    if isinstance(o, str):
        return redact_url(o)
    return o


# ---------------------------------------------------------------- the restart zip
def board_db(z, name):
    """A consistent copy of a board's database (sqlite backup), even while the board writes to it."""
    src = os.path.join(HOME, name, "data", "qaboard.db")
    if not os.path.isfile(src):
        warnings.append("%s has no qaboard.db" % name)
        return
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        a, b = sqlite3.connect(src), sqlite3.connect(tmp)
        a.backup(b)
        b.close()
        a.close()
        z.file(tmp, home(src))
    finally:
        os.unlink(tmp)


def board_containers(z, env):
    out = []
    for name in [ALL[env]["dir"]]:
        try:
            info = json.loads(subprocess.run(["docker", "inspect", name], capture_output=True, text=True,
                                             timeout=30).stdout)[0]
        except Exception as e:
            warnings.append("couldn't read the %s container's settings: %s" % (name, e))
            continue
        cmd, hide = [], False
        for a in info["Config"]["Cmd"] or []:
            cmd.append("REDACTED" if hide else a)
            hide = a in ("--key", "--admin-key", "--term-credential")
        hc = info["HostConfig"]
        out.append({"env": env, "name": name, "image": info["Config"]["Image"], "cmd": cmd,
                    "ports": hc.get("PortBindings"), "mounts": [m["Source"] + ":" + m["Destination"]
                                                                for m in info.get("Mounts", [])],
                    "restart": hc.get("RestartPolicy", {}).get("Name"), "memory": hc.get("Memory")})
    z.text("board-containers.json", json.dumps(out, indent=1))


def claude_state(z, env):
    mine = re.compile(r"-docker-projects-%s($|-)" % re.escape(ALL[env]["project"]))
    c = os.path.join(STATE, "claude")
    keep_top = {"settings.json", "skills", "plugins", "history.jsonl", "projects", "CLAUDE.md", "agents",
                "commands", "output-styles", "hooks", "keybindings.json"}
    for f in sorted(os.listdir(c)) if os.path.isdir(c) else []:
        p = os.path.join(c, f)
        if f == ".credentials.json":
            left_out.append(("docker/claude-state/claude/.credentials.json", "Claude's login: sign in again (RESTORE.md)"))
            continue
        if f not in keep_top:
            continue
        if f == "projects":
            continue
        if os.path.isdir(p):
            z.tree(p, home(p))
        else:
            z.file(p, home(p))
    skipped = sorted(set(os.listdir(c)) - keep_top - {".credentials.json"}) if os.path.isdir(c) else []
    if skipped:
        left_out.append(("docker/claude-state/claude/: " + ", ".join(skipped),
                         "caches, logs, undo history and session bookkeeping Claude rebuilds by itself"))
    # projects: memory always; conversations: the newest per project (what `claude -c` continues) or all
    proj = os.path.join(c, "projects")
    old_bytes, old_n = 0, 0
    others = []
    for d in sorted(os.listdir(proj)) if os.path.isdir(proj) else []:
        p = os.path.join(proj, d)
        if not os.path.isdir(p):
            continue
        if not mine.search(d):
            others.append(d)
            continue
        if os.path.isdir(os.path.join(p, "memory")):
            z.tree(os.path.join(p, "memory"), home(os.path.join(p, "memory")))
        talks = sorted((f for f in os.listdir(p) if f.endswith(".jsonl")),
                       key=lambda f: os.path.getmtime(os.path.join(p, f)))
        keep = talks if FULL else talks[-1:]
        for t in talks:
            sid = t[:-6]
            if t in keep:
                z.file(os.path.join(p, t), home(os.path.join(p, t)))
                if FULL and os.path.isdir(os.path.join(p, sid)):
                    z.tree(os.path.join(p, sid), home(os.path.join(p, sid)))
            else:
                old_n += 1
                old_bytes += os.path.getsize(os.path.join(p, t))
        if not FULL:   # a session's folder: its sub-agents' transcripts and large tool outputs
            for sd in os.listdir(p):
                q = os.path.join(p, sd)
                if os.path.isdir(q) and sd != "memory":
                    for r, _, fs in os.walk(q):
                        old_bytes += sum(os.path.getsize(os.path.join(r, x)) for x in fs)
    if others:
        left_out.append(("Claude's notes for %d other folder(s) (%s)" % (len(others), ", ".join(o[-40:] for o in others[:6])),
                         "they belong to other boards or other computers"))
    if not FULL and (old_n or old_bytes):
        left_out.append(("%d older conversations and the sub-agent / tool-output folders (%s)" % (old_n, human(old_bytes)),
                         "not needed to carry on; only the newest conversation per project is kept "
                         "(backup-boards.sh --full-history keeps them all)"))
    # claude.json: Claude Code's own settings (MCP servers, trusted folders). Keys in URLs redacted; the account
    # it was signed in with is dropped (signing in again writes it).
    cj = os.path.join(STATE, "claude.json")
    if os.path.isfile(cj):
        try:
            d = json.load(open(cj))
            for k in ("oauthAccount", "cachedGrowthBookFeatures", "cachedStatsigGates", "cachedDynamicConfigs"):
                d.pop(k, None)
            z.text(home(cj), json.dumps(redact_json(d), indent=2))
        except ValueError:
            warnings.append("claude.json isn't valid JSON: left out")


def docker_dir(z, env):
    for f in ("claude-box", "Dockerfile", "settings.json", "box-settings.json", "gitconfig", "boards-at-boot.sh",
              "move-claude-box.sh"):
        z.file(os.path.join(DOCKER, f), home(os.path.join(DOCKER, f)))
    noise = re.compile(r"\.(log|pid|lock)$|\.bak|\.broken|^state\.json$|^ttyd(\.log)?(\.1)?$")
    for d in (ALL[env]["wt"], "board-terminal", ALL[env]["watch"]):
        p = os.path.join(DOCKER, d)
        if not os.path.isdir(p):
            continue
        for f in sorted(os.listdir(p)):
            q = os.path.join(p, f)
            if not os.path.isfile(q) or noise.search(f):
                continue
            if d == "board-terminal" and re.match(r"(%s)[.-]" % "|".join(b for b in ALL if b != env), f):
                continue   # the other board's terminal settings
            if f.endswith(".cred"):
                left_out.append(("docker/%s/%s" % (d, f), "web terminal password: deploy-qaboard.sh writes it again"))
            elif f == "config.json":
                try:
                    z.text(home(q), json.dumps(redact_json(json.load(open(q))), indent=1))
                    left_out.append(("the board key in docker/%s/config.json" % d,
                                     "redacted: put the board's key back (RESTORE.md)"))
                except ValueError:
                    warnings.append("%s isn't valid JSON: left out" % q)
            else:
                z.file(q, home(q))
    # AWS and GitHub CLI settings, without their logins
    aws = os.path.join(DOCKER, ".aws", "config")
    z.file(aws, home(aws))
    if os.path.isdir(os.path.join(DOCKER, ".aws")):
        left_out.append(("docker/.aws/ (credentials, sso/cli caches)", "AWS login: aws sso login / aws configure (RESTORE.md)"))
    for f in ("gh/config.yml", "git/config", "git/ignore"):
        z.file(os.path.join(DOCKER, ".config", f), home(os.path.join(DOCKER, ".config", f)))
    if os.path.isdir(os.path.join(DOCKER, ".config")):
        left_out.append(("docker/.config/ (gh hosts.yml, browser profiles, Anthropic login)",
                         "logins and browser data: gh auth login (RESTORE.md)"))
    try:
        cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10).stdout
        others = [ALL[b] for b in ALL if b != env]
        def theirs(l):   # a line for another board only
            return any(re.search(r"/(%s|%s)/" % (re.escape(o["wt"]), re.escape(o["watch"])), l) for o in others) or \
                re.search(r"board-ttyd\.sh (%s)\b" % "|".join(b for b in ALL if b != env), l)
        z.text("crontab.txt", "".join(l + "\n" for l in cron.splitlines() if not theirs(l)))
    except Exception as e:
        warnings.append("couldn't read the crontab: %s" % e)


def git(p, *a, **kw):
    return subprocess.run(["git", "-C", p] + list(a), capture_output=True, timeout=600, **kw)


def projects(z, env):
    root = os.path.join(DOCKER, "projects")
    for name in [ALL[env]["project"]]:
        p = os.path.join(root, name)
        if not os.path.isdir(p):
            continue
        arc = os.path.join("projects", name)
        # Claude's knowledge kept in the project: CLAUDE.md files and .claude/ folders (not in node_modules)
        for r, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "dist", "build", "cdk.out", ".next",
                                                     ".cache", "coverage", ".venv", "venv", "__pycache__")
                       and not (d == "worktrees" and os.path.basename(r) == ".claude")]
            rel = os.path.relpath(r, p)
            for f in files:
                if f in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "HANDOVER.md"):
                    z.file(os.path.join(r, f), home(os.path.join(r, f)))
            if ".claude" in dirs:   # not worktrees/: whole copies of the repo for Claude's helpers (saved below)
                z.tree(os.path.join(r, ".claude"), home(os.path.join(r, ".claude")),
                       skip=lambda rr, d: rr.split(os.sep)[0] == "worktrees" or "node_modules" in rr.split(os.sep))
        if not os.path.isdir(os.path.join(p, ".git")):
            continue
        info = {"remote": git(p, "remote", "get-url", "origin", text=True).stdout.strip(),
                "branch": git(p, "rev-parse", "--abbrev-ref", "HEAD", text=True).stdout.strip(),
                "head": git(p, "rev-parse", "HEAD", text=True).stdout.strip()}
        # commits GitHub doesn't have
        ahead = git(p, "rev-list", "--count", "--branches", "--tags", "--not", "--remotes", text=True).stdout.strip()
        info["unpushed_commits"] = int(ahead or 0)
        if info["unpushed_commits"]:
            with tempfile.TemporaryDirectory() as t:
                b = os.path.join(t, "unpushed.bundle")
                r = git(p, "bundle", "create", b, "--branches", "--tags", "--not", "--remotes")
                if os.path.isfile(b):
                    z.file(b, os.path.join(arc, "unpushed.bundle"))
                else:
                    warnings.append("%s: couldn't bundle unpushed commits: %s" % (name, r.stderr.decode()[:200]))
        # uncommitted changes to tracked files
        diff = git(p, "diff", "--binary", "HEAD").stdout
        if diff:
            if SECRET_TEXT.search(diff.decode("utf-8", "replace")):
                warnings.append("%s: the uncommitted changes contain something that looks like a key or token" % name)
            z.text(os.path.join(arc, "uncommitted.patch"), diff)
        # new files not committed and not ignored (secrets files and big files left out)
        new = [f for f in git(p, "ls-files", "--others", "--exclude-standard", "-z").stdout.decode().split("\0") if f]
        info["new_files"], skipped = [], []
        for f in new:
            fp = os.path.join(p, f)
            if not os.path.isfile(fp):
                continue
            base = os.path.basename(f).lower()
            if base.startswith(".env") or re.search(r"(secret|credential|\.pem$|\.key$|id_rsa|id_ed25519)", base):
                skipped.append(f + " (looks like a secret)")
                continue
            if os.path.getsize(fp) > 25 * 1024 * 1024:
                skipped.append(f + " (%s)" % human(os.path.getsize(fp)))
                continue
            z.file(fp, os.path.join(arc, "new-files", f))
            info["new_files"].append(f)
        if skipped:
            left_out.append(("%s: new files %s" % (name, ", ".join(skipped[:20])), "secrets or larger than 25 MB"))
        # git worktrees (Claude's helpers work in .claude/worktrees/...): their commits are in the bundle above as
        # branches; their uncommitted changes go in as one patch each
        info["worktrees"] = []
        wl = git(p, "worktree", "list", "--porcelain", text=True).stdout.split("\n\n")
        for block in wl:
            kv = dict(l.split(" ", 1) for l in block.splitlines() if " " in l)
            wt = kv.get("worktree")
            if not wt or os.path.realpath(wt) == os.path.realpath(p) or not os.path.isdir(wt):
                continue
            entry = {"path": os.path.relpath(wt, p), "branch": kv.get("branch", "").replace("refs/heads/", ""),
                     "head": kv.get("HEAD", "")}
            d = git(wt, "diff", "--binary", "HEAD").stdout
            if d:
                pn = "worktrees/%s.patch" % safe(os.path.basename(wt), 80)
                z.text(os.path.join(arc, pn), d)
                entry["patch"] = pn
            info["worktrees"].append(entry)
        if info["worktrees"]:
            left_out.append(("%s: the files of %d git worktree(s) in .claude/worktrees" % (name, len(info["worktrees"])),
                             "copies of the repo; their branches are in unpushed.bundle and their uncommitted "
                             "changes in projects/%s/worktrees/*.patch" % name))
        z.text(os.path.join(arc, "project.json"), json.dumps(info, indent=1))
    left_out.append(("the projects' code, node_modules and build output",
                     "on GitHub (projects/<name>/project.json says where); restore.sh clones it and puts back the "
                     "work that wasn't pushed"))


def restart_zip(path, env):
    z = Zip(path)
    for name in [ALL[env]["dir"]]:
        b = os.path.join(HOME, name)
        if not os.path.isdir(b):
            warnings.append("no %s folder" % b)
            continue
        z.tree(os.path.join(b, "app"), home(os.path.join(b, "app")), skip=lambda r, d: r.endswith(".prev") or "__pycache__" in r)
        board_db(z, name)
        data = os.path.join(b, "data")
        for f in os.listdir(data):
            if f in ("docs", "qaboard.db") or f.startswith("qaboard.db-"):
                continue
            q = os.path.join(data, f)
            z.tree(q, home(q)) if os.path.isdir(q) else z.file(q, home(q))
    left_out.append(("the boards' documents (data/docs/)", "in the documents zip; restore.sh --docs puts them back"))
    board_containers(z, env)
    claude_state(z, env)
    docker_dir(z, env)
    projects(z, env)
    return z


# ---------------------------------------------------------------- the documents zip
def safe(s, n=60):
    s = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", s or "").strip().strip(".")
    return (s[:n].rstrip() or "untitled")


def documents_zip(path, env):
    z = Zip(path)
    rows = []
    for name in [ALL[env]["dir"]]:
        db_path = os.path.join(HOME, name, "data", "qaboard.db")
        docdir = os.path.join(HOME, name, "data", "docs")
        if not os.path.isfile(db_path):
            continue
        db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        db.row_factory = sqlite3.Row
        claudes = {r["name"] for r in db.execute("SELECT name FROM users WHERE kind='claude'")}
        q = db.execute("""SELECT d.id AS doc, d.title, d.archived, d.question_id AS qid, q.status AS qstatus,
                                 v.version, v.filename, v.author, v.path, v.size, v.created
                          FROM documents d JOIN document_versions v ON v.doc_id = d.id
                          LEFT JOIN questions q ON q.id = d.question_id ORDER BY d.id, v.version""")
        for r in q:
            resolved = bool(r["archived"]) or r["qstatus"] == "resolved"
            by_claude = r["author"] in claudes or r["author"].endswith("-claude") or r["author"] in ("claude", "portal")
            arc = "%s/%s/%04d %s/v%d %s" % ("resolved" if resolved else "active",
                                                "by-claude" if by_claude else "uploaded", r["doc"], safe(r["title"]),
                                                r["version"], safe(r["filename"], 120))
            src = os.path.join(docdir, r["path"])
            if os.path.isfile(src):
                z.file(src, arc)
            else:
                warnings.append("%s: doc %d v%d is missing on disk (%s)" % (env, r["doc"], r["version"], r["path"]))
                arc = ""
            rows.append([env, r["doc"], r["title"], r["qid"] or "", r["qstatus"] or "", r["archived"], r["version"],
                         r["author"], "yes" if by_claude else "no", "resolved" if resolved else "active",
                         time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created"])), r["size"],
                         "%s/data/docs/%s" % (name, r["path"]), arc])
        db.close()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["board", "doc_id", "title", "question", "question_status", "archived", "version", "author",
                "by_claude", "group", "created", "bytes", "board_path", "zip_path"])
    w.writerows(rows)
    z.text("index.csv", buf.getvalue())
    z.text("README.txt", "Every document version on the %s QA board, %s.\n\n"
           "active or resolved/           resolved = its question is resolved, or the document is archived\n"
           "  uploaded or by-claude/      who added that version\n"
           "    <doc id> <title>/v<n> <file name>\n\n"
           "index.csv lists them all, with where each one lives on its board (board_path).\n"
           "To put them back on a restored server:  bash restore.sh --docs %s\n"
           % (env.upper(), time.strftime("%Y-%m-%d %H:%M"), os.path.basename(path)))
    return z, len(rows)


# ---------------------------------------------------------------- restore guide and script
RESTORE_MD = r"""# Restoring the %(BOARD)s QA board on a new machine

This backup (%(stamp)s) holds everything the %(BOARD)s board needs to start again with what it knows:
the questions, answers, users and settings, the boards' code and look, Claude's memory, skills, plugins and current
conversations, the knowledge kept in the projects, and the scripts and cron lines that run it all.
The documents are in the second zip (qaboard-%(board)s-documents-...zip). **No passwords, keys or logins are in it**: the
table at the end says where each one goes.

## 1. A server
Ubuntu (or any Linux) with: `docker`, `tmux`, `cron`, `python3`, `git`, `curl`, and a user **claude** in the
`docker` group (`sudo usermod -aG docker claude`). Docker must start at boot: `sudo systemctl enable docker containerd`.
Your laptop's SSH key in `~claude/.ssh/authorized_keys` (the one in `~/.ssh/id_claude_media`).

## 2. Put the files back
Copy both zips to the server, then as **claude**:

    unzip qaboard-%(board)s-restart-%(stamp)s.zip -d restore-%(board)s && cd restore-%(board)s
    bash restore.sh                                     # files into place, crontab, project cloned from GitHub
    bash restore.sh --docs ../qaboard-%(board)s-documents-%(stamp)s.zip   # the documents, back where the board keeps them

Restoring the other board too: do the same with its zips; shared files already in place are left as they are.

restore.sh won't overwrite anything already there unless you add `--force`.

## 3. Build Claude's container image
    docker build -t claude-box ~/docker

## 4. Start the boards (from your laptop)
The board's keys live on your laptop in `~/claude/Qaboard/` (`.%(board)s-board-key`, `.%(board)s-admin-key`).
deploy-qaboard.sh uses them, keeps the restored database, and sets up the web terminals:

    cd ~/claude/Qaboard
    ./deploy-qaboard.sh --env %(board)s --remote claude@NEW-HOST
    bash restart-boards.sh --remote claude@NEW-HOST --install-boot           # start everything at every boot
    bash restart-boards.sh --remote claude@NEW-HOST --env %(board)s --yes    # start Claude now

The board settings this backup was running with are in `board-containers.json` (keys shown as REDACTED).

## 5. Sign in again (the secrets that were left out)

| What | Where it was | How to put it back |
|---|---|---|
| Claude's login | `~/docker/claude-state/claude/.credentials.json` | Open the board's terminal (or `tmux -L claudebox attach`) and run `/login` in Claude |
| Board keys | `--key` / `--admin-key` of the board containers | Kept on your laptop (`~/claude/Qaboard/.<env>-board-key`, `.<env>-admin-key`); deploy-qaboard.sh puts them in |
| Board key in Claude's MCP settings | `~/docker/claude-state/claude.json`, `?key=` in the qaboard URLs (now `PUT-THE-BOARD-KEY-HERE`) | Replace with the board's key, or re-run the board's connect step |
| Board key for the watcher that nudges Claude | `~/docker/board-watch*/config.json`, `"key"` (now `REDACTED`) | Put the board's key in |
| Web terminal passwords | `~/docker/board-terminal/<env>.cred` | deploy-qaboard.sh makes new ones |
| GitHub (gh, git push) | `~/docker/.config/gh/hosts.yml` | In Claude's box: `gh auth login` |
| AWS | `~/docker/.aws/` credentials and SSO cache | `aws sso login` (or `aws configure`) in Claude's box |
| Browser logins Claude used | `~/docker/.config/google-chrome` | Sign in again when needed |

## 6. Check
    bash restart-boards.sh --remote claude@NEW-HOST --env %(board)s --status

Then point the laptops' tunnels (qaboard-connect.sh, `~/.ssh/config` Host qaboard) at the new host if its address
changed.

## What this backup left out, and why
%(left_out)s
"""

RESTORE_SH = r"""#!/usr/bin/env bash
# restore.sh - put a QA boards backup back on this (new) server, as the claude user. See RESTORE.md.
#   bash restore.sh [--force]                 files into ~, crontab lines added, projects cloned + local work applied
#   bash restore.sh --docs DOCUMENTS.zip      the documents back into each board's data/docs/
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; FORCE=0; DOCS=""
while [ $# -gt 0 ]; do case "$1" in --force) FORCE=1 ;; --docs) DOCS="${2:?--docs needs the documents zip}"; shift ;;
  *) echo "unknown option $1"; exit 2 ;; esac; shift; done
if [ -n "$DOCS" ]; then
  python3 - "$DOCS" "$FORCE" <<'PY'
import csv, io, os, sys, zipfile
z = zipfile.ZipFile(sys.argv[1]); force = sys.argv[2] == "1"; home = os.path.expanduser("~"); n = k = 0
for r in csv.DictReader(io.TextIOWrapper(z.open("index.csv"), encoding="utf-8")):
    if not r["zip_path"]:
        continue
    dest = os.path.join(home, r["board_path"])
    if os.path.exists(dest) and not force:
        k += 1; continue
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with z.open(r["zip_path"]) as s, open(dest, "wb") as d:
        d.write(s.read())
    n += 1
print("documents: %d put back, %d already there" % (n, k))
PY
  exit 0
fi
echo "Restoring into $HOME"
cd "$HERE/home" || { echo "no home/ folder next to restore.sh"; exit 1; }
n=0; k=0
while IFS= read -r -d '' f; do
  dest="$HOME/${f#./}"
  if [ -e "$dest" ] && [ "$FORCE" != 1 ]; then k=$((k+1)); continue; fi
  mkdir -p "$(dirname "$dest")" && cp -p "$f" "$dest" && n=$((n+1))
done < <(find . -type f -print0)
echo "files: $n put in place, $k already there (--force to overwrite)"
chmod +x "$HOME"/docker/claude-box "$HOME"/docker/*.sh "$HOME"/docker/*/*.sh 2>/dev/null
mkdir -p "$HOME/docker/claude-tmp" "$HOME/qaboard/data/docs" "$HOME/qaboard-cga/data/docs"
# cron: add the backed-up lines that aren't there yet
if [ -s "$HERE/crontab.txt" ]; then
  cur="$(crontab -l 2>/dev/null)"
  add="$(grep -v '^\s*#' "$HERE/crontab.txt" | grep -v '^\s*$' | while IFS= read -r l; do grep -qxF "$l" <<<"$cur" || echo "$l"; done)"
  if [ -n "$add" ]; then (printf '%s\n' "$cur"; printf '%s\n' "$add") | grep -v '^$' | crontab - && echo "crontab: added $(wc -l <<<"$add") line(s)"; fi
fi
# projects: clone from GitHub, then the commits and changes that weren't pushed, and new files
for pj in "$HERE"/projects/*/project.json; do
  [ -f "$pj" ] || continue
  name="$(basename "$(dirname "$pj")")"; src="$(dirname "$pj")"; dest="$HOME/docker/projects/$name"
  remote="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["remote"])' "$pj")"
  branch="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["branch"])' "$pj")"
  if [ ! -d "$dest/.git" ]; then
    tmp="$dest.clone"; rm -rf "$tmp"
    if git clone -q "$remote" "$tmp"; then
      cp -an "$dest/." "$tmp/" 2>/dev/null; rm -rf "$dest"; mv "$tmp" "$dest"   # keep CLAUDE.md / .claude restored above
      echo "$name: cloned from $remote"
    else
      echo "$name: couldn't clone $remote (sign in to GitHub first: gh auth login), then run restore.sh again"; continue
    fi
  fi
  if [ -f "$src/unpushed.bundle" ]; then
    git -C "$dest" fetch -q "$src/unpushed.bundle" "refs/heads/*:refs/remotes/backup/*" && echo "$name: unpushed commits in remote branches backup/*"
  fi
  git -C "$dest" checkout -q "$branch" 2>/dev/null
  if [ -f "$src/unpushed.bundle" ] && git -C "$dest" rev-parse -q --verify "backup/$branch" >/dev/null; then
    git -C "$dest" merge -q --ff-only "backup/$branch" && echo "$name: $branch moved on to the unpushed commits"
  fi
  if [ -f "$src/uncommitted.patch" ]; then
    git -C "$dest" apply --whitespace=nowarn "$src/uncommitted.patch" && echo "$name: uncommitted changes applied" \
      || echo "$name: the uncommitted changes didn't apply cleanly; they are in $src/uncommitted.patch"
  fi
  # Claude's helpers' git worktrees: back on their branches, with their uncommitted changes
  python3 - "$pj" <<'PY' | while IFS=$'\t' read -r wpath wbranch wpatch; do
import json, sys
for w in json.load(open(sys.argv[1])).get("worktrees", []):
    print("%s\t%s\t%s" % (w["path"], w.get("branch", ""), w.get("patch", "")))
PY
    [ -n "$wbranch" ] || continue
    [ -d "$dest/$wpath" ] && continue
    ref="$wbranch"; git -C "$dest" rev-parse -q --verify "refs/heads/$ref" >/dev/null || ref="backup/$wbranch"
    if git -C "$dest" worktree add -q "$dest/$wpath" -B "$wbranch" "$ref" 2>/dev/null; then
      [ -n "$wpatch" ] && git -C "$dest/$wpath" apply --whitespace=nowarn "$src/$wpatch" 2>/dev/null
      echo "$name: worktree $wpath ($wbranch) back"
    fi
  done
  if [ -d "$src/new-files" ]; then cp -an "$src/new-files/." "$dest/" 2>/dev/null; echo "$name: new (uncommitted) files put back"; fi
done
echo; echo "Next: RESTORE.md steps 3 to 6 (build the image, deploy the boards from your laptop, sign in again)."
"""


def one_board(env):
    global left_out, included, warnings
    left_out, included, warnings = [], [], []
    out = os.path.join(OUT, env)
    os.makedirs(out, exist_ok=True)
    rz = os.path.join(out, "qaboard-%s-restart-%s.zip" % (env, STAMP))
    log("[%s] making %s" % (env.upper(), os.path.basename(rz)))
    z = restart_zip(rz, env)
    lo = "\n".join("- %s: %s" % (w, why) for w, why in left_out)
    z.text("RESTORE.md", RESTORE_MD % {"stamp": STAMP, "left_out": lo, "board": env, "BOARD": env.upper()})
    z.text("restore.sh", RESTORE_SH)
    total = sum(b for _, b in included)
    z.text("MANIFEST.txt", "QA board %s backup %s from %s\n\n%d files, %s before compression\n\nLeft out:\n%s\n\n"
           "Warnings:\n%s\n\nFiles:\n%s\n" % (env.upper(), STAMP, os.uname().nodename, len(included), human(total), lo,
                                             "\n".join(warnings) or "none",
                                             "\n".join("%10d  %s" % (b, a) for a, b in sorted(included))))
    z.close()
    log("  %d files, %s -> %s" % (len(included), human(total), human(os.path.getsize(rz))))
    if DOCS:
        dz = os.path.join(out, "qaboard-%s-documents-%s.zip" % (env, STAMP))
        log("[%s] making %s" % (env.upper(), os.path.basename(dz)))
        z, n = documents_zip(dz, env)
        z.close()
        log("  %d document versions -> %s" % (n, human(os.path.getsize(dz))))
    for w in warnings:
        log("WARNING: [%s] %s" % (env, w))


def main():
    import shutil
    for env in WANT:                    # one backup at a time in the folder
        old = os.path.join(OUT, env)
        if os.path.isdir(old) and all(f.startswith("qaboard-") for f in os.listdir(old)):
            shutil.rmtree(old)
    os.makedirs(OUT, exist_ok=True)
    for env in WANT:
        one_board(env)
    log("DONE " + OUT)


if __name__ == "__main__":
    main()
