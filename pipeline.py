"""Turn the Instagram posts saved from the iPhone share sheet or a DM export into Obsidian notes.

Stages. Each stage picks up the posts the previous one finished, so any stage can be
re-run, interrupted, or limited to a few posts:

  ingest      export JSON -> data/manifest.sqlite (one row per post, deduped by shortcode)
  inbox       same, for the Instagram links the iPhone share-sheet shortcut appends to
              iCloud Drive/Shortcuts/notes-inbox.txt; other links (YouTube, Substack,
              web) wait there until they get a handler
  download    gallery-dl, yt-dlp as fallback -> data/media/<id>/
  transcribe  whisper for videos -> data/transcripts/<id>.txt
              video frames + resized images -> data/visuals/<id>/
  queue       one packet per post for Claude -> data/packets/<id>.md
  (Claude)    a Claude Code session reads each packet and its images and writes
              data/claude/<id>.json (see .claude/skills/enrich-notes/)
  collect     validates data/claude/<id>.json; posts with nothing worth keeping
              are marked "skipped"
  render      data/claude/<id>.json -> the vault (03_Resources/Saved in ~/99_Vault):
              Notes/<Title>.md, one Items/<Name>.md per film, book, place... to get
              through, the Bases views in Views/ and Home.md. Create-only: notes,
              items and views already there are never rewritten
  upgrade     packets for Claude to sort notes from the first format (type and tags,
              rendered to notes/) into family, topics and items; then collect and
              render put them in the vault (see .claude/skills/upgrade-notes/)
  topics      new topics Claude proposed, to approve into the vocabulary or reject
  merge       fold duplicate notes into one: the kept note lists every source

Usage:
  .venv/bin/python pipeline.py ingest [export.json ...]
  .venv/bin/python pipeline.py inbox
  .venv/bin/python pipeline.py download [--limit N]
  .venv/bin/python pipeline.py transcribe [--limit N]
  .venv/bin/python pipeline.py queue [--limit N]      # prints the post ids waiting for Claude
  .venv/bin/python pipeline.py collect
  .venv/bin/python pipeline.py render [--force]
  .venv/bin/python pipeline.py upgrade [--limit N]    # prints the note ids to upgrade
  .venv/bin/python pipeline.py topics [--approve T ...] [--reject T ...]
  .venv/bin/python pipeline.py all [--limit N]         # everything except the Claude step;
                                                       # reads both the export and the inbox
  .venv/bin/python pipeline.py status [-v]
  .venv/bin/python pipeline.py retry          # give failed posts another 3 attempts
  .venv/bin/python pipeline.py merge KEEP DUP [DUP ...]   # after writing the merged
                                               # data/claude/KEEP.json

Instagram cookies come from data/cookies.txt when it exists, otherwise straight from Brave.
"""

import argparse
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "manifest.sqlite"
MEDIA = DATA / "media"
TRANSCRIPTS = DATA / "transcripts"
VISUALS = DATA / "visuals"
CLAUDE = DATA / "claude"
PACKETS = DATA / "packets"
VAULT = Path(os.environ.get("NOTES_VAULT", Path.home() / "99_Vault"))  # the Obsidian vault
SAVED = VAULT / "03_Resources" / "Saved"  # everything the pipeline writes into it
NOTES = SAVED / "Notes"
ITEMS = SAVED / "Items"  # one note per thing to get through: a film, a book, a place
VIEWS = SAVED / "Views"  # Obsidian Bases
IDEAS = SAVED / "Ideas to revisit.md"  # the one file the pipeline rewrites
OLD_NOTES = ROOT / "notes"  # notes in the first format, from before the vault
OLD_CLAUDE = DATA / "claude-v1"  # their first-format JSON, kept when they're upgraded
UPGRADES = PACKETS / "upgrade"
SORTED = CLAUDE / "upgrade"  # Claude's sorting fields for each note being upgraded
TOPICS = ROOT / ".claude" / "skills" / "enrich-notes" / "topics.md"
REJECTED_TOPICS = DATA / "topics-rejected.txt"
COOKIES = DATA / "cookies.txt"
DEFAULT_EXPORT = ROOT / "export-dump" / "messages-to-work-on.json"
# iCloud Drive/Shortcuts/notes-inbox.txt, written by the "Save to Inbox" shortcut on the phone
INBOX = Path.home() / "Library/Mobile Documents/iCloud~is~workflow~my~workflows/Documents/notes-inbox.txt"

BROWSER = "brave"
GALLERY_DL = str(Path(sys.executable).parent / "gallery-dl")
YT_DLP = shutil.which("yt-dlp") or "yt-dlp"
SLEEP = (5, 15)  # seconds between posts, like the old yt-dlp command
MAX_ATTEMPTS = 3
MAX_CONSECUTIVE_FAILURES = 5  # Instagram is probably blocking us; stop instead of burning attempts

WHISPER_MODEL = "mlx-community/whisper-large-v3-turbo"
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
FRAME_EDGE = 1024  # long edge of frames taken from videos
IMAGE_EDGE = 1568  # long edge of post images; Claude downscales anything bigger anyway
MAX_VISUALS = 40  # per post; multi-video carousels reach ~33 frames

STAGES = ["ingested", "downloaded", "transcribed", "enriched", "skipped", "merged"]
LINK = re.compile(r"instagram\.com/(?:[\w.]+/)?(p|reels?|tv)/([\w-]+)")
URL = re.compile(r"https?://\S+")
SHORT_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4}),?\s+(\d{1,2}):(\d{2})")
SOURCES = [  # what an inbox link is; only instagram has a handler so far
    ("instagram", LINK),
    ("youtube", re.compile(r"//(?:[\w-]+\.)?(?:youtube\.com|youtu\.be)/")),
    ("substack", re.compile(r"//(?:[\w-]+\.)?substack\.com/")),
]

# keep in sync with .claude/skills/enrich-notes/note-guide.md
FAMILIES = ["queue", "toolkit", "idea"]
CONTEXTS = ["workout", "kitchen", "camera", "editing", "design", "coding", "work", "journaling",
            "routine", "money", "home", "style", "grooming", "travel", "social"]  # fmt: skip
ACTIONS = ["watch", "read", "listen", "visit", "buy", "try"]
NOTE_FIELDS = {"useful": bool, "reason": str, "title": str, "family": str, "context": str, "topics": list,
               "new_topics": list, "links": list, "items": list, "content": str}  # fmt: skip
ITEM_FIELDS = ["action", "kind", "name", "by", "why", "where", "city"]
SORT_FIELDS = ["family", "context", "topics", "new_topics", "items"]  # what an upgrade adds
TOPIC = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# what the views list, in order: (file name, action)
LISTS = [("Watch", "watch"), ("Read", "read"), ("Listen", "listen"), ("Visit", "visit"), ("Buy", "buy"), ("Try", "try")]


# --- manifest -----------------------------------------------------------------------


def connect() -> sqlite3.Connection:
    DATA.mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE IF NOT EXISTS posts (
            id TEXT PRIMARY KEY,         -- Instagram shortcode
            url TEXT NOT NULL,
            saved_at TEXT NOT NULL,      -- when it was sent to the chat
            share_text TEXT,             -- caption snippet from the export
            caption TEXT,                -- full caption, from the download
            stage TEXT NOT NULL DEFAULT 'ingested',
            attempts INTEGER NOT NULL DEFAULT 0,  -- failed attempts at the next stage
            error TEXT,                  -- last failure
            reason TEXT,                 -- why Claude skipped it
            note TEXT,                   -- file name in the vault's Notes/ (notes/ for version 1)
            merged_into TEXT,            -- id of the note this duplicate was folded into
            version INTEGER NOT NULL DEFAULT 1  -- 1: first-format JSON in notes/; 2: current, in the vault
        )"""
    )
    cols = {r["name"] for r in db.execute("PRAGMA table_info(posts)")}
    if "merged_into" not in cols:
        db.execute("ALTER TABLE posts ADD COLUMN merged_into TEXT")
    if "version" not in cols:
        db.execute("ALTER TABLE posts ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
    return db


def note_json(pid: str) -> dict:
    try:
        return json.loads((CLAUDE / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return {}


def note_path(post) -> Path | None:
    if not post["note"]:
        return None
    return (NOTES if post["version"] == 2 else OLD_NOTES) / post["note"]


def pending(db, stage: str, limit: int | None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM posts WHERE stage = ? AND attempts < ? ORDER BY saved_at DESC"
    rows = db.execute(sql, (stage, MAX_ATTEMPTS)).fetchall()
    return rows[:limit] if limit else rows


def advance(db, pid: str, stage: str, **fields) -> None:
    fields = {"stage": stage, "attempts": 0, "error": None, **fields}
    cols = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE posts SET {cols} WHERE id = ?", (*fields.values(), pid))
    db.commit()


def fail(db, pid: str, error: str) -> None:
    db.execute(
        "UPDATE posts SET attempts = attempts + 1, error = ? WHERE id = ?",
        (error.strip()[-500:], pid),
    )
    db.commit()


# --- ingest -------------------------------------------------------------------------


def fix_mojibake(s: str) -> str:
    """Instagram exports write UTF-8 bytes as if they were Latin-1."""
    try:
        return s.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def add_post(db, kind: str, pid: str, saved: str, share_text: str = "") -> None:
    db.execute(
        """INSERT INTO posts (id, url, saved_at, share_text) VALUES (?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET saved_at = min(saved_at, excluded.saved_at)""",
        (pid, f"https://www.instagram.com/{'p' if kind == 'p' else 'reel'}/{pid}/", saved, share_text),
    )


def ingest(db, paths: list[Path]) -> None:
    before = db.execute("SELECT count(*) FROM posts").fetchone()[0]
    links = other = 0
    for path in paths:
        for msg in json.loads(path.read_text())["messages"]:
            share = msg.get("share") or {}
            m = LINK.search(share.get("link", ""))
            if not m:
                other += 1
                continue
            links += 1
            saved = datetime.fromtimestamp(msg["timestamp_ms"] / 1000).isoformat(timespec="seconds")
            add_post(db, m.group(1), m.group(2), saved, fix_mojibake(share.get("share_text") or ""))
    db.commit()
    added = db.execute("SELECT count(*) FROM posts").fetchone()[0] - before
    print(f"Ingest: {links} post links, {added} new posts, {other} messages without a post link.")


def inbox_links() -> list[tuple[str, str]]:
    """(saved_at, url) for every link the "Save to Inbox" shortcut appended, one
    "<date> <url>" per line. Lines without a date get the file's mtime.
    """
    if not INBOX.exists():
        return []
    fallback = datetime.fromtimestamp(INBOX.stat().st_mtime).isoformat(timespec="seconds")
    links = []
    for line in INBOX.read_text().splitlines():
        saved = line_date(line) or fallback
        links += [(saved, url) for url in URL.findall(line)]
    return links


def line_date(line: str) -> str | None:
    """The shortcut writes either ISO 8601 or the phone's short format, "05/12/26, 02:31"
    (day first, as the phone's region is set)."""
    if m := SHORT_DATE.match(line):
        d, mo, y, h, mi = map(int, m.groups())
        try:
            return datetime(y + 2000 if y < 100 else y, mo, d, h, mi).isoformat(timespec="seconds")
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(line.split(maxsplit=1)[0])
    except (IndexError, ValueError):
        return None
    return (dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt).isoformat(timespec="seconds")


def source(url: str) -> str:
    return next((name for name, pattern in SOURCES if pattern.search(url)), "web")


def unhandled() -> Counter:
    """Inbox links no stage handles yet, per source. They stay in the inbox, so a
    handler added later picks them up from there."""
    try:
        inbox_links()
    except OSError:
        return Counter()
    return Counter(source(url) for url in {url for _, url in inbox_links()} if source(url) != "instagram")


def ingest_inbox(db) -> None:
    """The inbox is never emptied: posts are deduped by shortcode, nothing is lost if
    the phone appends while iCloud is syncing, and links for sources without a
    handler wait there until one exists.
    """
    if not INBOX.exists():
        print("Inbox: nothing shared from the phone yet.")
        return
    try:
        saved_links = inbox_links()
    except OSError as e:
        print(f"Inbox: can't read it ({e.strerror}). Give the app running this access to iCloud Drive (see README).")
        return
    before = db.execute("SELECT count(*) FROM posts").fetchone()[0]
    links = 0
    for saved, url in saved_links:
        if m := LINK.search(url):
            links += 1
            add_post(db, m.group(1), m.group(2), saved)
    db.commit()
    added = db.execute("SELECT count(*) FROM posts").fetchone()[0] - before
    print(f"Inbox: {links} Instagram links, {added} new posts.")
    if waiting := unhandled():
        print("  waiting for a handler: " + ", ".join(f"{n} {name}" for name, n in waiting.most_common()))


# --- download -----------------------------------------------------------------------


def media_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    exts = VIDEO_EXTS | IMAGE_EXTS
    return sorted(f for f in folder.iterdir() if f.suffix.lower() in exts)


def cookie_args() -> list[str]:
    return ["--cookies", str(COOKIES)] if COOKIES.exists() else ["--cookies-from-browser", BROWSER]


def run(cmd: list[str]) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.stdout + r.stderr


def read_caption(folder: Path) -> str:
    for f in sorted(folder.glob("*info.json")):
        info = json.loads(f.read_text())
        if text := info.get("description") or info.get("caption"):
            return text
    return ""


def download(db, limit: int | None) -> None:
    """Stops early (without failing `all`) on a login wall or what looks like rate limiting."""
    # posts that failed before go last: a few dead posts shouldn't look like rate limiting
    todo = sorted(pending(db, "ingested", None), key=lambda p: p["attempts"])[:limit]
    if not todo:
        print("Download: nothing to do.")
        return
    streak = 0
    for i, post in enumerate(todo, 1):
        if i > 1:
            time.sleep(random.uniform(*SLEEP))
        pid, dest = post["id"], MEDIA / post["id"]
        print(f"[{i}/{len(todo)}] {post['url']}", flush=True)
        dest.mkdir(parents=True, exist_ok=True)
        log = run([GALLERY_DL, *cookie_args(), "-D", str(dest), "-f", "{num:>02}.{extension}",
                   "--write-info-json", post["url"]])  # fmt: skip
        if "accounts/login" in log or "cookies database" in log:
            print(f"Instagram wants a login. Refresh data/cookies.txt (see README).\n{log}")
            return
        if not media_files(dest):
            log += run([YT_DLP, *cookie_args(), "--write-info-json", "-o",
                        str(dest / "01.%(ext)s"), post["url"]])  # fmt: skip
        if files := media_files(dest):
            streak = 0
            advance(db, pid, "downloaded", caption=read_caption(dest))
            print(f"  -> {len(files)} file(s)")
            continue
        streak += post["attempts"] == 0
        fail(db, pid, log)
        print(f"  failed: {log.strip().splitlines()[-1] if log.strip() else 'no output'}")
        if streak >= MAX_CONSECUTIVE_FAILURES:
            print(f"{streak} new downloads failed in a row. Instagram may be rate limiting; stopping downloads for now.")
            return


# --- transcribe ---------------------------------------------------------------------


def has_audio(video: Path) -> bool:
    out = run(["ffprobe", "-v", "error", "-select_streams", "a",
               "-show_entries", "stream=index", "-of", "csv=p=0", str(video)])  # fmt: skip
    return bool(out.strip())


def duration(video: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "csv=p=0", str(video)])  # fmt: skip
    try:
        return float(out.strip())
    except ValueError:
        return 0.0


def to_jpeg(src: Path, dest: Path, edge: int, at: float | None = None) -> None:
    """Write src (an image, or the frame of a video at `at` seconds) as a JPEG of at most `edge` px."""
    seek = ["-ss", f"{at:.2f}"] if at is not None else []
    scale = f"scale='min(iw,{edge}*iw/max(iw,ih))':-2"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", *seek, "-i", str(src), "-frames:v", "1",
         "-vf", scale, "-q:v", "4", str(dest)],
        check=True,
    )  # fmt: skip


def frame_times(video: Path) -> list[float]:
    """3-8 evenly spaced timestamps: about one frame per 8 seconds."""
    d = duration(video)
    n = max(3, min(8, round(d / 8)))
    return [(k + 0.5) * d / n for k in range(n)] if d else [0.0]


def transcribe(db, limit: int | None) -> None:
    todo = pending(db, "downloaded", limit)
    if not todo:
        print("Transcribe: nothing to do.")
        return
    import mlx_whisper  # slow to import; only needed here

    for i, post in enumerate(todo, 1):
        pid = post["id"]
        files = media_files(MEDIA / pid)
        print(f"[{i}/{len(todo)}] {pid}: {len(files)} file(s)", flush=True)
        visuals = VISUALS / pid
        shutil.rmtree(visuals, ignore_errors=True)
        visuals.mkdir(parents=True)
        parts = []
        try:
            for f in files:
                if f.suffix.lower() in IMAGE_EXTS:
                    to_jpeg(f, visuals / f"{f.stem}.jpg", IMAGE_EDGE)
                    continue
                for k, t in enumerate(frame_times(f)):
                    to_jpeg(f, visuals / f"{f.stem}_frame{k:02}.jpg", FRAME_EDGE, at=t)
                if has_audio(f):
                    # condition_on_previous_text=False: otherwise turbo sometimes skips whole
                    # stretches of speech in Hindi/Hinglish reels
                    result = mlx_whisper.transcribe(
                        str(f), path_or_hf_repo=WHISPER_MODEL, condition_on_previous_text=False
                    )
                    text = "\n".join(seg["text"].strip() for seg in result["segments"])
                    parts.append(f"[{f.name}, language: {result['language']}]\n{text}")
        except Exception as e:
            fail(db, pid, f"{type(e).__name__}: {e}")
            print(f"  failed: {e}", file=sys.stderr)
            continue
        TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
        (TRANSCRIPTS / f"{pid}.txt").write_text("\n\n".join(parts) + "\n" if parts else "")
        advance(db, pid, "transcribed")
        print(f"  -> {len(list(visuals.iterdir()))} image(s), {len(parts)} transcript(s)")


# --- queue / collect ----------------------------------------------------------------


def write_packet(post) -> Path:
    """Everything Claude needs for one post, in one file, with absolute image paths."""
    pid = post["id"]
    images = sorted((VISUALS / pid).glob("*.jpg"))[:MAX_VISUALS]
    frames = sum("_frame" in f.name for f in images)
    transcript = (TRANSCRIPTS / f"{pid}.txt").read_text().strip()
    lines = [
        f"# {pid}",
        "",
        f"Post: {post['url']}",
        f"Result file: {CLAUDE / f'{pid}.json'}",
        "",
        "## Caption",
        "",
        post["caption"] or post["share_text"] or "(none)",
        "",
        "## Transcript",
        "",
        transcript or "(no speech)",
        "",
        f"## Images ({frames} video frame(s), {len(images) - frames} post image(s))",
        "",
        *(f"- {f}" for f in images),
    ]
    PACKETS.mkdir(parents=True, exist_ok=True)
    path = PACKETS / f"{pid}.md"
    path.write_text("\n".join(lines) + "\n")
    return path


def queue(db, limit: int | None) -> None:
    collect(db, quiet=True)
    todo = pending(db, "transcribed", limit)
    for post in todo:
        write_packet(post)
    print(f"{len(todo)} post(s) waiting for Claude. Packets in data/packets/:")
    for post in todo:
        print(post["id"])


def validate(data, topics: set[str] | None = None) -> str | None:
    """`topics`: the vocabulary, when the caller already read it."""
    if not isinstance(data, dict) or set(data) != set(NOTE_FIELDS):
        return f"fields must be exactly {sorted(NOTE_FIELDS)}"
    for key, kind in NOTE_FIELDS.items():
        if not isinstance(data[key], kind):
            return f"{key} must be {kind.__name__}"
    if not all(isinstance(x, str) for x in data["topics"] + data["new_topics"] + data["links"]):
        return "topics, new_topics and links must be lists of strings"
    if not data["useful"]:
        return None if data["reason"].strip() else "skipped posts need a reason"
    if not (data["title"].strip() and data["content"].strip()):
        return "useful notes need a title and content"
    if data["family"] not in FAMILIES:
        return f"family must be one of {FAMILIES}"
    if data["context"] not in (CONTEXTS if data["family"] == "toolkit" else [""]):
        return f"context must be one of {CONTEXTS} for toolkit notes, and empty otherwise"
    if not 1 <= len(data["topics"]) <= 4:
        return "a note needs 1 to 4 topics"
    known, rejected = set(vocabulary()) if topics is None else topics, rejected_topics()
    for t in data["topics"]:
        if t in rejected:
            return f"topic {t!r} was rejected; pick one from topics.md"
        if t not in known and t not in data["new_topics"]:
            return f"topic {t!r} is not in topics.md; if it's a new one, list it in new_topics too"
    for t in data["new_topics"]:
        if t not in data["topics"] or t in known or not TOPIC.fullmatch(t):
            return f"new topic {t!r} must be lowercase and hyphenated, also in topics, and not in topics.md"
    for item in data["items"]:
        if not (isinstance(item, dict) and set(item) == set(ITEM_FIELDS) and all(isinstance(v, str) for v in item.values())):
            return f"each item needs exactly {ITEM_FIELDS}, all strings"
        if item["action"] not in ACTIONS:
            return f"item action must be one of {ACTIONS}"
        if not (item["name"].strip() and item["why"].strip()):
            return "items need a name and a why"
    if data["family"] == "queue" and not data["items"]:
        return "queue notes need at least one item"
    return None


def collect(db, quiet: bool = False) -> None:
    """New notes from `queue`, and first-format notes Claude has upgraded (see `upgrade`)."""
    counts = {"enriched": 0, "skipped": 0, "upgraded": 0, "invalid": 0}
    topics = set(vocabulary())
    upgrades = [p for p in db.execute("SELECT * FROM posts WHERE stage = 'enriched' AND version = 1")
                if (OLD_CLAUDE / f"{p['id']}.json").exists()]  # fmt: skip
    for post in pending(db, "transcribed", None) + upgrades:
        upgrade = post["stage"] == "enriched"
        path = (SORTED if upgrade else CLAUDE) / f"{post['id']}.json"
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            data, problem = None, f"invalid JSON: {e}"
        else:
            if upgrade and isinstance(data, dict) and set(data) == set(SORT_FIELDS):
                # the note's text stays as it was; only the sorting is new
                old = json.loads((OLD_CLAUDE / f"{post['id']}.json").read_text())
                data = {**{k: v for k, v in old.items() if k not in ("type", "tags")}, **data}
            elif upgrade:
                data = None
            problem = validate(data, topics) if data else f"fields must be exactly {SORT_FIELDS}"
        if problem:
            counts["invalid"] += 1
            fail(db, post["id"], f"{path.name}: {problem}")
            print(f"  {post['id']}: {problem}")
        elif upgrade:
            (CLAUDE / f"{post['id']}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
            counts["upgraded"] += 1
            advance(db, post["id"], "enriched", version=2, note=None)  # render writes it into the vault
        elif data["useful"]:
            counts["enriched"] += 1
            advance(db, post["id"], "enriched", reason=None, version=2)
        else:
            counts["skipped"] += 1
            advance(db, post["id"], "skipped", reason=data["reason"], version=2)
    if not quiet or any(counts.values()):
        print(f"Collect: {counts['enriched']} note(s), {counts['skipped']} skipped, "
              f"{counts['upgraded']} upgraded, {counts['invalid']} invalid.")  # fmt: skip


def waiting_for_upgrade(db) -> list[sqlite3.Row]:
    return db.execute("SELECT * FROM posts WHERE stage = 'enriched' AND version = 1 ORDER BY saved_at DESC").fetchall()


def upgrade(db, limit: int | None) -> None:
    """One packet per first-format note: Claude writes only its family, context, topics and
    items to data/claude/upgrade/<id>.json, and `collect` adds them to the note as it is.
    The old JSON is kept in data/claude-v1/."""
    collect(db, quiet=True)
    todo = waiting_for_upgrade(db)
    todo = todo[:limit] if limit else todo
    for d in (OLD_CLAUDE, UPGRADES, SORTED):
        d.mkdir(parents=True, exist_ok=True)
    for post in todo:
        pid = post["id"]
        old = OLD_CLAUDE / f"{pid}.json"
        if not old.exists():
            shutil.copy2(CLAUDE / f"{pid}.json", old)
        lines = [
            f"# {pid}",
            "",
            f"Post: {post['url']}",
            f"Result file: {SORTED / f'{pid}.json'}",
            "",
            "## Current note",
            "",
            "````json",  # four backticks: the content may hold code blocks
            json.dumps(json.loads(old.read_text()), ensure_ascii=False, indent=2),
            "````",
        ]
        (UPGRADES / f"{pid}.md").write_text("\n".join(lines) + "\n")
    print(f"{len(todo)} note(s) to upgrade. Packets in data/packets/upgrade/:")
    for post in todo:
        print(post["id"])


# --- topics -------------------------------------------------------------------------


def vocabulary() -> list[str]:
    return re.findall(r"^- ([a-z0-9-]+):", TOPICS.read_text(), re.M)


def rejected_topics() -> set[str]:
    return set(REJECTED_TOPICS.read_text().split()) if REJECTED_TOPICS.exists() else set()


def proposed_topics(db) -> Counter:
    """Topics Claude proposed that are neither in the vocabulary nor rejected, by note count."""
    known = set(vocabulary()) | rejected_topics()
    counts = Counter()
    for (pid,) in db.execute("SELECT id FROM posts WHERE stage = 'enriched' AND version = 2"):
        counts.update(t for t in note_json(pid).get("new_topics", []) if t not in known)
    return counts


def approve_topics(names: list[str]) -> None:
    text = TOPICS.read_text().rstrip("\n") + "\n"
    if "\n## Approved proposals\n" not in text:
        text += "\n## Approved proposals\n"
    known = set(vocabulary())
    text += "".join(f"- {t}: proposed by Claude, approved\n" for t in names if t not in known)
    TOPICS.write_text(text)


def reject_topics(names: list[str]) -> None:
    """Rendered notes keep a rejected topic; notes rendered from now on drop it."""
    REJECTED_TOPICS.write_text("".join(f"{t}\n" for t in sorted(rejected_topics() | set(names))))


def topics_cmd(db, approve: list[str], reject: list[str]) -> None:
    if approve:
        approve_topics(approve)
    if reject:
        reject_topics(reject)
    proposed = proposed_topics(db)
    print(f"{len(vocabulary())} topics in the vocabulary, {len(proposed)} proposed:")
    for t, n in proposed.most_common():
        print(f"  {t:<28} {n} note(s)")


# --- render -------------------------------------------------------------------------


def clean_name(s: str) -> str:
    """Safe as both a file name and an Obsidian [[link]]."""
    s = re.sub(r'[\\/*?"<>|#^\[\]]', " ", s.replace(":", " -"))
    return re.sub(r"\s+", " ", s).strip(" .")[:100]


def vault_link(path: Path, label: str = "") -> str:
    """By full path, so an item called "Hyperfocus" can't resolve to another note of that name."""
    target = path.relative_to(VAULT).as_posix().removesuffix(".md")  # a .base keeps its extension
    return f"[[{target}|{label}]]" if label else f"[[{target}]]"


def folder(path: Path) -> str:
    return path.relative_to(VAULT).as_posix()


def note_markdown(post, data: dict, also: list[str] = (), items: list[str] = ()) -> str:
    """`also`: source URLs of duplicate posts merged into this one; `items`: links to its items."""
    rejected = rejected_topics()
    sources = [post["url"], *also]
    lines = [
        "---",
        f"family: {data['family']}",
        *([f"context: {data['context']}"] if data["context"] else []),
        f"topics: [{', '.join(t for t in data['topics'] if t not in rejected)}]",
        f"source: {post['url']}" if not also else "source:\n" + "\n".join(f"  - {u}" for u in sources),
        f"saved: {post['saved_at'][:10]}",
        "---",
        "",
        f"# {data['title']}",
        "",
        data["content"].strip(),
    ]
    if items:
        lines += ["", "To do: " + " · ".join(items)]
    things = {clean_name(item["name"]).lower() for item in data["items"]}  # already linked under To do
    links = [name for name in map(clean_name, data["links"]) if name and name.lower() not in things]
    if links:
        lines += ["", "Related: " + " · ".join(f"[[{name}]]" for name in links)]
    return "\n".join(lines) + "\n"


def item_action(path: Path) -> str:
    m = re.search(r"^action: \"?(\w+)", path.read_text(), re.M)
    return m.group(1) if m else ""


def write_items(post, data: dict, note: Path) -> tuple[list[str], int]:
    """Links to the note's items, and how many were new. Create-only: an item that exists
    is linked, never rewritten, so its status and anything written in it stay. The same
    name with another action (Dune the book, Dune the film) gets its kind added."""
    links, new = [], 0
    for item in data["items"]:
        base = clean_name(item["name"]) or "Untitled"
        name, n = base, 1
        while (ITEMS / f"{name}.md").exists() and item_action(ITEMS / f"{name}.md") != item["action"]:
            n += 1
            name = f"{base} ({item['kind'] or item['action']})" if n == 2 else f"{base} ({n})"
        path = ITEMS / f"{name}.md"
        if not path.exists():
            fields = {"action": item["action"], "kind": item["kind"], "status": "to-do",
                      **{k: item[k] for k in ("by", "why", "where", "city")}}  # fmt: skip
            lines = ["---"]  # the words people type stay quoted: a "why" may hold a colon
            lines += [f"{k}: {v if k in ('action', 'kind', 'status') and TOPIC.fullmatch(v) else json.dumps(v, ensure_ascii=False)}"
                      for k, v in fields.items() if v.strip()]  # fmt: skip
            lines += [f"from: {json.dumps(vault_link(note, data['title']), ensure_ascii=False)}",
                      f"saved: {post['saved_at'][:10]}", "---", ""]  # fmt: skip
            path.write_text("\n".join(lines))
            new += 1
        links.append(vault_link(path, name))
    return links, new


def list_base(action: str) -> str:
    by_city = action == "visit"
    cols = ["file.name", "kind", *(["note.city"] if by_city else []), "why", "by", "where"]
    lines = [
        "filters:",
        "  and:",
        f"    - file.inFolder(\"{folder(ITEMS)}\")",
        f"    - 'action == \"{action}\"'",
        "views:",
        "  - type: table",
        "    name: To do",
        "    filters:",
        "      and:",
        "        - 'status == \"to-do\"'",
        "    order:",
        *(f"      - {c}" for c in cols),
        "    sort:",
        "      - property: note.saved",
        "        direction: DESC",
        *(["    groupBy:", "      property: note.city", "      direction: ASC"] if by_city else []),
        "  - type: cards",
        "    name: Cards",
        "    filters:",
        "      and:",
        "        - 'status == \"to-do\"'",
        "    order:",
        *(f"      - {c}" for c in cols),
        "  - type: table",
        "    name: All",
        "    order:",
        *(f"      - {c}" for c in ["file.name", "status", *cols[1:], "from"]),
        "    groupBy:",
        "      property: note.status",
        "      direction: DESC",
    ]
    return "\n".join(lines) + "\n"


def notes_base(where: str, views: list[str]) -> str:
    return "\n".join(["filters:", "  and:", f"    - file.inFolder(\"{folder(NOTES)}\")", f"    - '{where}'",
                      "views:", *views]) + "\n"  # fmt: skip


def write_views() -> None:
    """Create-only, like notes and items: once a view exists it's the person's to change."""
    bases = {f"{name}.base": list_base(action) for name, action in LISTS}
    bases["To do.base"] = "\n".join([
        "filters:", "  and:", f"    - file.inFolder(\"{folder(ITEMS)}\")", "    - 'status == \"to-do\"'",
        "views:", "  - type: table", "    name: Everything to do",
        "    order:", "      - file.name", "      - kind", "      - why", "      - city",
        "    groupBy:", "      property: note.action", "      direction: ASC",
    ]) + "\n"  # fmt: skip
    bases["Toolkit.base"] = notes_base('family == "toolkit"', [
        "  - type: table", "    name: By situation",
        "    order:", "      - file.name", "      - topics",
        "    groupBy:", "      property: note.context", "      direction: ASC",
    ])  # fmt: skip
    bases["Ideas.base"] = notes_base('family == "idea"', [
        "  - type: table", "    name: Ideas",
        "    order:", "      - file.name", "      - topics", "      - saved",
        "    sort:", "      - property: note.saved", "        direction: DESC",
    ])  # fmt: skip
    bases["New.base"] = notes_base('file.ctime > now() - \"7d\"', [
        "  - type: table", "    name: Last 7 days",
        "    order:", "      - file.name", "      - family", "      - topics",
        "    sort:", "      - property: file.ctime", "        direction: DESC",
    ])  # fmt: skip
    for name, text in bases.items():
        if not (VIEWS / name).exists():
            (VIEWS / name).write_text(text)
    home = SAVED / "Home.md"
    if not home.exists():
        lists = " · ".join(vault_link(VIEWS / f"{name}.base", name) for name, _ in LISTS)
        home.write_text("\n".join([
            "# Saved",
            "",
            "Everything shared from the phone, sorted by what to do with it. The pipeline adds",
            "notes and items here and never changes them afterwards: they're yours to edit.",
            "",
            "## To get through",
            "",
            lists,
            "",
            f"Everything at once: {vault_link(VIEWS / 'To do.base', 'To do')}. When you've done one, set its",
            "`status` to `done` (or `dropped`) and it leaves the list.",
            "",
            "## Toolkit and ideas",
            "",
            f"{vault_link(VIEWS / 'Toolkit.base', 'Toolkit')}, by situation · {vault_link(VIEWS / 'Ideas.base', 'Ideas')}",
            "",
            "## Ideas to revisit",
            "",
            f"!{vault_link(IDEAS)}",
            "",
            "## New this week",
            "",
            f"!{vault_link(VIEWS / 'New.base')}",
            "",
        ]))  # fmt: skip


def write_ideas(db) -> None:
    rows = db.execute("SELECT id, note FROM posts WHERE stage = 'enriched' AND version = 2 AND note IS NOT NULL")
    ideas = [r["note"] for r in rows if note_json(r["id"]).get("family") == "idea" and (NOTES / r["note"]).exists()]
    picks = random.sample(ideas, min(3, len(ideas)))
    IDEAS.write_text(
        "Three ideas from your saved notes, picked again on every sweep. The pipeline rewrites\n"
        "this note each time, so don't write in it.\n\n" + "\n\n".join(f"!{vault_link(NOTES / n)}" for n in picks) + "\n"
    )


def render(db, force: bool) -> None:
    """New notes and their items into the vault. `--force` rewrites every note (not items),
    losing edits made to them in Obsidian."""
    if force:
        for (name,) in db.execute("SELECT note FROM posts WHERE note IS NOT NULL AND version = 2").fetchall():
            (NOTES / name).unlink(missing_ok=True)
        db.execute("UPDATE posts SET note = NULL WHERE version = 2")
    for d in (NOTES, ITEMS, VIEWS):
        d.mkdir(parents=True, exist_ok=True)
    write_views()
    taken = {r["note"].lower() for r in db.execute("SELECT note FROM posts WHERE note IS NOT NULL AND version = 2")}
    todo = db.execute(
        "SELECT * FROM posts WHERE stage = 'enriched' AND version = 2 AND note IS NULL ORDER BY saved_at"
    ).fetchall()
    new_items = 0
    for post in todo:
        data = note_json(post["id"])
        base = clean_name(data["title"]) or post["id"]
        name, n = f"{base}.md", 2
        while name.lower() in taken or (NOTES / name).exists():
            name, n = f"{base} ({n}).md", n + 1
        taken.add(name.lower())
        items, new = write_items(post, data, NOTES / name)
        new_items += new
        also = [r["url"] for r in db.execute(
            "SELECT url FROM posts WHERE merged_into = ? ORDER BY saved_at", (post["id"],))]
        (NOTES / name).write_text(note_markdown(post, data, also, items))
        db.execute("UPDATE posts SET note = ? WHERE id = ?", (name, post["id"]))
    db.commit()
    write_ideas(db)
    print(f"Render: {len(todo)} new note(s) and {new_items} new item(s) in {SAVED}.")


def merge(db, keep: str, dups: list[str]) -> None:
    """Fold duplicate notes into `keep`, whose data/claude JSON already holds the merged note."""
    ids = [keep, *dups]
    rows = {r["id"]: r for r in db.execute(
        f"SELECT * FROM posts WHERE id IN ({','.join('?' * len(ids))})", ids)}
    for pid in ids:
        if pid not in rows or rows[pid]["stage"] != "enriched":
            sys.exit(f"{pid}: not an enriched post")
    if problem := validate(json.loads((CLAUDE / f"{keep}.json").read_text())):
        sys.exit(f"{keep}.json: {problem}")
    for pid in ids:
        if path := note_path(rows[pid]):
            path.unlink(missing_ok=True)
    db.executemany("UPDATE posts SET stage = 'merged', merged_into = ?, note = NULL WHERE id = ?",
                   [(keep, d) for d in dups])  # fmt: skip
    db.execute("UPDATE posts SET note = NULL, version = 2 WHERE id = ?", (keep,))
    db.commit()
    print(f"Merged {', '.join(dups)} into {keep}.")
    render(db, force=False)


# --- status -------------------------------------------------------------------------


def status(db, verbose: bool) -> None:
    total = db.execute("SELECT count(*) FROM posts").fetchone()[0]
    print(f"{total} posts")
    for stage in STAGES:
        n = db.execute("SELECT count(*) FROM posts WHERE stage = ?", (stage,)).fetchone()[0]
        print(f"  {stage:<12} {n}")
    notes = db.execute("SELECT count(*) FROM posts WHERE note IS NOT NULL").fetchone()[0]
    print(f"  notes        {notes}")
    if waiting := unhandled():
        print("\nInbox links waiting for a handler: " + ", ".join(f"{n} {name}" for name, n in waiting.most_common()))
    if old := len(waiting_for_upgrade(db)):
        print(f"\n{old} note(s) still in the first format: `upgrade` sorts them into the vault")
    if proposed := proposed_topics(db):
        print(f"\n{len(proposed)} proposed topic(s) to approve or reject: `topics`")
    failed = db.execute(
        "SELECT * FROM posts WHERE error IS NOT NULL ORDER BY stage, saved_at DESC"
    ).fetchall()
    if failed:
        gave_up = sum(p["attempts"] >= MAX_ATTEMPTS for p in failed)
        print(f"\n{len(failed)} failed at the step after their stage ({gave_up} out of attempts; `retry` resets them)")
        for p in failed if verbose else failed[:10]:
            last = p["error"].strip().splitlines()[-1] if p["error"].strip() else ""
            print(f"  {p['id']:<14} {p['stage']:<11} x{p['attempts']}  {last[:100]}")
    if verbose:
        for p in db.execute("SELECT id, reason FROM posts WHERE stage = 'skipped'"):
            print(f"  skipped {p['id']:<14} {p['reason']}")


# --- cli ----------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ingest")
    p.add_argument("exports", nargs="*", type=Path, default=[DEFAULT_EXPORT])
    for name in ("download", "transcribe", "queue", "upgrade", "all"):
        sub.add_parser(name).add_argument("--limit", type=int, help="process at most N posts, newest first")
    sub.add_parser("inbox")
    sub.add_parser("collect")
    sub.add_parser("render").add_argument("--force", action="store_true", help="rewrite every note")
    sub.add_parser("status").add_argument("-v", "--verbose", action="store_true")
    sub.add_parser("retry")
    p = sub.add_parser("topics")
    p.add_argument("--approve", nargs="+", default=[], metavar="TOPIC")
    p.add_argument("--reject", nargs="+", default=[], metavar="TOPIC")
    p = sub.add_parser("merge")
    p.add_argument("keep")
    p.add_argument("dups", nargs="+")
    args = ap.parse_args()

    db = connect()
    match args.cmd:
        case "ingest":
            ingest(db, args.exports)
        case "inbox":
            ingest_inbox(db)
        case "download":
            download(db, args.limit)
        case "transcribe":
            transcribe(db, args.limit)
        case "queue":
            queue(db, args.limit)
        case "collect":
            collect(db)
        case "render":
            render(db, args.force)
        case "upgrade":
            upgrade(db, args.limit)
        case "topics":
            topics_cmd(db, args.approve, args.reject)
        case "all":
            if DEFAULT_EXPORT.exists():
                ingest(db, [DEFAULT_EXPORT])
            ingest_inbox(db)
            download(db, args.limit)
            transcribe(db, args.limit)
            collect(db)
            render(db, force=False)
            queue(db, args.limit)
        case "merge":
            merge(db, args.keep, args.dups)
        case "status":
            status(db, args.verbose)
        case "retry":
            n = db.execute("UPDATE posts SET attempts = 0, error = NULL WHERE error IS NOT NULL").rowcount
            db.commit()
            print(f"Reset {n} failed post(s).")


if __name__ == "__main__":
    main()
