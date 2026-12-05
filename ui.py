"""A local dashboard for the pipeline: where every post is, and a button for each step.

  .venv/bin/python ui.py            # then open http://localhost:8765

Buttons run the same commands you'd type: `pipeline.py all` to fetch and transcribe, and
`claude -p "/enrich-notes N"` for the notes (`/upgrade-notes N` to sort first-format notes
into the vault). That's a headless Claude Code session on your own login, not the API. One run at a time; each run's output is kept in
data/logs/. The page only listens on localhost.
"""

import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pipeline as pl

PORT = 8765
PAGE = Path(__file__).resolve().parent / "ui.html"
LOGS = pl.DATA / "logs"
RUNS = LOGS / "runs.jsonl"
PIPELINE = [sys.executable, "-u", str(pl.ROOT / "pipeline.py")]
# what the headless notes session may do without asking: the skill's own steps, nothing else
CLAUDE_TOOLS = ["Read", "Write", "Edit", "Glob", "Task", "Agent", "Bash(.venv/bin/python pipeline.py:*)"]
KEEP_LINES = 400

# kind -> (label, steps); a step is ("pipeline", args) or ("claude", skill)
JOBS = {
    "fetch": ("Fetch and transcribe", [("pipeline", ["all"])]),
    "notes": ("Write notes", [("claude", "enrich-notes")]),
    "both": ("Fetch, transcribe and write notes", [("pipeline", ["all"]), ("claude", "enrich-notes")]),
    "upgrade": ("Upgrade old notes", [("claude", "upgrade-notes")]),
    "retry": ("Retry failed", [("pipeline", ["retry"])]),
}


def waiting_for_claude(limit: int | None) -> list[str]:
    """The posts `/enrich-notes N` will pick up: same order as `pipeline.py queue`."""
    db = pl.connect()
    try:
        ids = [p["id"] for p in pl.pending(db, "transcribed", None) if not (pl.CLAUDE / f"{p['id']}.json").exists()]
    finally:
        db.close()
    return ids[:limit] if limit else ids


def waiting_for_upgrade(limit: int | None) -> list[str]:
    """The notes `/upgrade-notes N` will pick up: same order as `pipeline.py upgrade`."""
    db = pl.connect()
    try:
        ids = [p["id"] for p in pl.waiting_for_upgrade(db)]
    finally:
        db.close()
    return ids[:limit] if limit else ids


def snapshot() -> dict:
    """Where everything is before a run, so what the run did is the difference after it."""
    db = pl.connect()
    try:
        posts = {r["id"]: (r["stage"], r["attempts"], r["error"], r["version"])
                 for r in db.execute("SELECT id, stage, attempts, error, version FROM posts")}  # fmt: skip
        topics = set(pl.proposed_topics(db))
    finally:
        db.close()
    items = {p.name for p in pl.ITEMS.glob("*.md")}
    return {"posts": posts, "topics": topics, "items": items, "usage": usage}


def outcome(db, before: dict) -> dict:
    """What changed since `before`: posts fetched, notes written or upgraded, new to-dos,
    skips, failures, proposed topics and Claude usage."""
    out = {"fetched": 0, "notes": [], "upgraded": [], "skipped": [], "failed": [], "items": {}, "topics": []}
    for r in db.execute("SELECT id, url, stage, attempts, error, reason, note, version FROM posts"):
        stage, attempts, error, version = before["posts"].get(r["id"], ("ingested", 0, None, 1))
        if stage in ("ingested", "downloaded") and r["stage"] in ("transcribed", "enriched", "skipped"):
            out["fetched"] += 1
        if r["stage"] == "enriched" and stage != "enriched":
            out["notes"].append({"id": r["id"], **note_info(r)})
        elif r["stage"] == "enriched" and version == 1 and r["version"] == 2:
            out["upgraded"].append({"id": r["id"], **note_info(r)})
        if r["stage"] == "skipped" and stage != "skipped":
            out["skipped"].append({"id": r["id"], "url": r["url"], "reason": r["reason"] or ""})
        if r["error"] and (r["attempts"], r["error"]) != (attempts, error):
            out["failed"].append({"id": r["id"], "url": r["url"], "stage": r["stage"], "error": last_line(r["error"])})
    for path in sorted(p for p in pl.ITEMS.glob("*.md") if p.name not in before["items"]):
        out["items"].setdefault(pl.item_action(path) or "other", []).append(path.stem)
    out["topics"] = sorted(set(pl.proposed_topics(db)) - before["topics"])
    if usage and usage != before["usage"]:
        out["usage"] = {"before": before["usage"], "after": usage}
    return out


class Job:
    def __init__(self, kind: str, limit: int | None):
        self.kind, self.limit = kind, limit
        self.label = JOBS[kind][0]
        self.lines: list[str] = []
        self.started, self.ended, self.code = time.time(), None, None
        self.proc: subprocess.Popen | None = None
        self.stopped = False
        self.step = ""  # "pipeline", or the skill Claude is running
        self.targets: list[str] = []  # post ids the Claude step is writing
        self.before = snapshot()
        self.outcome: dict | None = None  # set when the run ends; worked out live until then
        LOGS.mkdir(parents=True, exist_ok=True)
        self.log = LOGS / f"{datetime.now():%Y-%m-%d_%H%M%S}-{kind}.log"

    def say(self, line: str) -> None:
        self.lines.append(line.rstrip())
        del self.lines[:-KEEP_LINES]

    def run(self) -> None:
        with self.log.open("w") as raw:
            for what, args in JOBS[self.kind][1]:
                if self.stopped:
                    break
                if what == "pipeline":
                    cmd = PIPELINE + args + (["--limit", str(self.limit)] if self.limit and args == ["all"] else [])
                    self.step = "pipeline"
                else:
                    upgrading = args == "upgrade-notes"
                    self.targets = (waiting_for_upgrade if upgrading else waiting_for_claude)(self.limit)
                    if not self.targets:
                        self.say("No notes left in the first format." if upgrading else "Nothing is waiting for Claude.")
                        continue
                    self.step = args
                    self.say(f"Claude is {'upgrading' if upgrading else 'writing'} {len(self.targets)} note(s)...")
                    cmd = [shutil.which("claude") or "claude", "-p", f"/{args} {len(self.targets)}",
                           "--output-format", "stream-json", "--verbose", "--allowedTools", *CLAUDE_TOOLS]  # fmt: skip
                raw.write(f"$ {' '.join(cmd)}\n")
                try:
                    self.proc = subprocess.Popen(cmd, cwd=pl.ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                 stderr=subprocess.STDOUT, text=True, start_new_session=True)  # fmt: skip
                except OSError as e:
                    self.say(f"Couldn't start {cmd[0]}: {e}")
                    self.code = 1
                    break
                for line in self.proc.stdout:
                    raw.write(line)
                    raw.flush()
                    if what == "claude":  # stream-json events
                        if shown := claude_line(line):
                            self.say(shown)
                    else:
                        self.say(line)
                self.code = self.proc.wait()
                if self.code:
                    break
        db = pl.connect()
        try:
            self.outcome = outcome(db, self.before)
        finally:
            db.close()
        self.ended = time.time()
        if self.stopped:
            self.say("Stopped.")
        with RUNS.open("a") as f:
            f.write(json.dumps(self.summary()) + "\n")

    def stop(self) -> None:
        self.stopped = True
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)  # the whole group: Claude's subagents too

    def progress(self) -> dict | None:
        if self.step == "enrich-notes":
            done = sum((pl.CLAUDE / f"{pid}.json").exists() for pid in self.targets)
            return {"what": "Writing notes", "done": done, "total": len(self.targets)}
        if self.step == "upgrade-notes":
            done = sum((pl.SORTED / f"{pid}.json").exists() for pid in self.targets)
            return {"what": "Upgrading notes", "done": done, "total": len(self.targets)}
        for line in reversed(self.lines):
            if m := re.match(r"\[(\d+)/(\d+)\] (\S+)", line):
                what = "Downloading" if m.group(3).startswith("http") else "Transcribing"
                return {"what": what, "done": int(m.group(1)) - 1, "total": int(m.group(2))}
        return None

    def summary(self) -> dict:
        return {
            "kind": self.kind,
            "label": self.label,
            "limit": self.limit,
            "started": self.started,
            "ended": self.ended,
            "code": self.code,
            "stopped": self.stopped,
            "log": self.log.name,
            "outcome": self.outcome,
        }


def claude_line(line: str) -> str | None:
    """One readable line for a stream-json event, or None for the noise."""
    global usage
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return line
    kind = event.get("type")
    if kind == "rate_limit_event":
        usage = event.get("rate_limit_info", {}).get("unifiedWindows") or usage
        return None
    if kind == "result":
        return ("Claude failed: " if event.get("is_error") else "Claude: ") + str(event.get("result", "")).strip()
    if kind != "assistant":
        return None
    sub = event.get("parent_tool_use_id") is not None  # a subagent's step
    out = []
    for block in event.get("message", {}).get("content", []):
        if block.get("type") == "text" and not sub and block["text"].strip():
            out.append(block["text"].strip())
        elif block.get("type") == "tool_use":
            name, args = block["name"], block.get("input", {})
            if sub:
                if name == "Write":
                    out.append(f"  wrote {Path(args.get('file_path', '')).name}")
            elif name == "Bash":
                out.append(f"$ {args.get('command', '')}")
            elif name in ("Task", "Agent"):
                out.append(f"subagent: {args.get('description', '')}")
            else:
                out.append(f"{name} {Path(str(args.get('file_path', ''))).name}".strip())
    return "\n".join(out) or None


job: Job | None = None
usage: dict | None = None  # Claude's 5-hour and weekly limits, from the last notes run
lock = threading.Lock()
inbox_seen: float | None = None  # mtime of notes-inbox.txt when it was last read into the manifest


def sync_inbox(db) -> None:
    """Add new shares to the manifest as soon as iCloud syncs them, not only on a Fetch run.
    Cheap: only when the file changed, and posts are deduped by shortcode."""
    global inbox_seen
    try:
        mtime = pl.INBOX.stat().st_mtime
    except OSError:
        return
    if mtime != inbox_seen:
        with contextlib.redirect_stdout(io.StringIO()):
            pl.ingest_inbox(db)
        inbox_seen = mtime


def note_info(post) -> dict:
    data = pl.note_json(post["id"])
    family = data.get("family") if post["version"] == 2 else "old format"
    return {"title": data.get("title") or (post["note"] or post["id"]).removesuffix(".md"), "family": family or "",
            "context": data.get("context", ""), "items": len(data.get("items", []))}  # fmt: skip


def last_line(text: str | None) -> str:
    lines = (text or "").strip().splitlines()
    return lines[-1][:300] if lines else ""


def state() -> dict:
    db = pl.connect()
    try:
        sync_inbox(db)
        counts = dict(db.execute("SELECT stage, count(*) FROM posts GROUP BY stage").fetchall())
        rows = lambda sql, *a: [dict(r) for r in db.execute(sql, a)]  # noqa: E731
        failed = rows("SELECT id, url, stage, attempts, error, saved_at FROM posts WHERE error IS NOT NULL ORDER BY saved_at DESC")
        for p in failed:
            p["error"], p["gave_up"] = last_line(p["error"]), p["attempts"] >= pl.MAX_ATTEMPTS
        notes = db.execute(
            "SELECT id, url, note, saved_at, version FROM posts WHERE note IS NOT NULL ORDER BY saved_at DESC LIMIT 100"
        ).fetchall()
        lists = {
            "notes": [{"id": p["id"], "url": p["url"], "saved_at": p["saved_at"], **note_info(p)} for p in notes],
            "ready": rows("SELECT id, url, saved_at, caption, share_text FROM posts WHERE stage = 'transcribed' ORDER BY saved_at DESC"),
            "queued": rows("SELECT id, url, saved_at, stage, share_text FROM posts WHERE stage IN ('ingested', 'downloaded') ORDER BY saved_at DESC"),
            "skipped": rows("SELECT id, url, saved_at, reason FROM posts WHERE stage = 'skipped' ORDER BY saved_at DESC"),
            "failed": failed,
            "topics": [{"topic": t, "notes": n} for t, n in pl.proposed_topics(db).most_common()],
        }  # fmt: skip
        old = len(pl.waiting_for_upgrade(db))
        for p in lists["ready"]:
            p["caption"] = (p.pop("caption") or p.pop("share_text") or "")[:200]
        current = None
        if job:
            current = {**job.summary(), "lines": job.lines[-KEEP_LINES:], "progress": job.progress(),
                       "running": job.ended is None}  # fmt: skip
            current["outcome"] = job.outcome or outcome(db, job.before)
    finally:
        db.close()
    try:
        links, inbox_error = pl.inbox_links(), None
    except OSError as e:  # e.g. the terminal isn't allowed into iCloud Drive
        links, inbox_error = [], f"Can't read notes-inbox.txt: {e.strerror}"
    seen, other = set(), []
    for saved, url in reversed(links):
        if (src := pl.source(url)) != "instagram" and url not in seen:
            seen.add(url)
            other.append({"url": url, "source": src, "saved_at": saved})
    lists["other"] = other
    try:
        inbox = pl.INBOX.stat().st_mtime
    except OSError:
        inbox = None
    runs = []
    if RUNS.exists():
        runs = [json.loads(line) for line in RUNS.read_text().splitlines()[-15:]][::-1]
    if not current and runs and runs[0].get("outcome"):  # the dashboard restarted: show the last run
        current = {**runs[0], "lines": [], "progress": None, "running": False}
    for r in runs:  # the list only needs the counts
        if o := r.pop("outcome", None):
            r["counts"] = {"fetched": o["fetched"], "notes": len(o["notes"]), "upgraded": len(o["upgraded"]),
                           "items": sum(map(len, o["items"].values())), "skipped": len(o["skipped"]),
                           "failed": len(o["failed"])}  # fmt: skip
    return {
        "counts": counts,
        "old": old,
        "lists": lists,
        "inbox_updated": inbox,
        "inbox_error": inbox_error,
        "job": current,
        "runs": runs,
        "usage": usage,
        "now": time.time(),
    }


def start(kind: str, limit: int | None) -> tuple[int, dict]:
    global job
    with lock:
        if job and job.ended is None:
            return 409, {"error": f"{job.label} is still running."}
        if kind == "notes" and not waiting_for_claude(limit):
            return 400, {"error": "Nothing is waiting for Claude. Fetch some posts first."}
        if kind == "upgrade" and not waiting_for_upgrade(limit):
            return 400, {"error": "No notes left in the first format."}
        job = Job(kind, limit)
        threading.Thread(target=job.run, daemon=True).start()
    return 200, {"ok": True}


class Handler(BaseHTTPRequestHandler):
    def send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code: int, data) -> None:
        self.send(code, json.dumps(data).encode())

    def do_GET(self) -> None:
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == "/":
            self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/state":
            self.send_json(200, state())
        elif url.path == "/api/note":
            path = self.note_path(query.get("id", [""])[0])
            if path and path.exists():
                self.send_json(200, {"name": path.name, "text": path.read_text()})
            else:
                self.send_json(404, {"error": "No such note."})
        elif url.path == "/api/log":
            path = LOGS / Path(query.get("name", [""])[0]).name
            if path.suffix == ".log" and path.exists():
                self.send(200, path.read_bytes(), "text/plain; charset=utf-8")
            else:
                self.send_json(404, {"error": "No such log."})
        else:
            self.send_json(404, {"error": "Not found."})

    def do_POST(self) -> None:
        # a plain form post from another site can't set this, so it can't start runs
        if self.headers.get("Content-Type") != "application/json":
            return self.send_json(415, {"error": "Expected JSON."})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self.send_json(400, {"error": "Bad JSON."})
        path = urlparse(self.path).path
        if path == "/api/run" and body.get("kind") in JOBS:
            limit = body.get("limit")
            self.send_json(*start(body["kind"], int(limit) if limit else None))
        elif path == "/api/stop":
            if job and job.ended is None:
                job.stop()
            self.send_json(200, {"ok": True})
        elif path == "/api/topics":
            names = [t for t in body.get("topics", []) if isinstance(t, str) and pl.TOPIC.fullmatch(t)]
            if body.get("action") not in ("approve", "reject") or not names:
                return self.send_json(400, {"error": "Say approve or reject, and which topics."})
            (pl.approve_topics if body["action"] == "approve" else pl.reject_topics)(names)
            self.send_json(200, {"ok": True})
        elif path == "/api/reveal":
            target = self.note_path(body.get("id", "")) or pl.SAVED
            subprocess.run(["open", "-R", str(target)] if target.is_file() else ["open", str(target)])
            self.send_json(200, {"ok": True})
        else:
            self.send_json(404, {"error": "Not found."})

    def note_path(self, pid: str) -> Path | None:
        db = pl.connect()
        try:
            row = db.execute("SELECT note, version FROM posts WHERE id = ?", (pid,)).fetchone()
        finally:
            db.close()
        return pl.note_path(row) if row else None

    def log_message(self, *args) -> None:
        pass


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Dashboard on http://localhost:{PORT}  (Ctrl-C to quit)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if job and job.ended is None:
            print("Stopping the current run...")
            job.stop()


if __name__ == "__main__":
    main()
