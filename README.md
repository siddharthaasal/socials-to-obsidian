# insta-scrape

Turns the Instagram posts you save into English Obsidian notes (other sources to follow). Posts come in two ways:
from the iPhone share sheet (below), or from a DM export.

```
share sheet / export JSON → ingest → download (gallery-dl, yt-dlp fallback) → transcribe (whisper + video frames)
            → queue → Claude Code writes the notes (/enrich-notes) → collect → render → Obsidian vault
```

There's no Anthropic API involved: the Claude step runs in a Claude Code session in this
repo, using the `enrich-notes` skill in `.claude/skills/`.

Notes keep the post's useful content at whatever length it needs. Posts with nothing
worth keeping (memes, vibes) are skipped. All state is in `data/manifest.sqlite`; see
the docstring in `pipeline.py` for details.

## In the vault

Notes go to `~/99_Vault/03_Resources/Saved` (set `NOTES_VAULT` to use another vault):

```
Saved/
  Home.md               start here: the lists, ideas to revisit, new this week
  Notes/                every note, flat
  Items/                one note per film, book, place, product... to get through
  Views/                Obsidian Bases: Watch, Read, Listen, Visit, Buy, Try, To do,
                        Toolkit, Ideas, New
  Ideas to revisit.md   three idea notes, picked again on every sweep
```

Each note is sorted by what you'd do with it, in its properties:

- `family`: `queue` (things to get through once: films, books, places, tools),
  `toolkit` (things you use again: workouts, recipes, editing steps, prompts) or
  `idea` (things to know or think about).
- `context`, for toolkit notes: the situation you'd use it in (workout, kitchen,
  camera, editing, coding...). The Toolkit view groups by it.
- `topics`: 1 to 4 from a fixed vocabulary, `.claude/skills/enrich-notes/topics.md`.
  Claude proposes a new topic only when nothing fits; approve or reject proposals in
  the dashboard's Proposed topics tab (or `pipeline.py topics`).
- The films, books and places a note recommends become notes in `Items/` with
  `status: to-do`. Set it to `done` or `dropped` and the item leaves its list. The note
  links to its items, and an item's backlinks show every note that recommended it.

The pipeline only adds: notes, items, views and Home are never rewritten once they
exist, so edit them freely. The exception is `Ideas to revisit.md`, rewritten each time.

Notes from before the vault (the first format, with `type` and `tags`, in `notes/`)
move in with **Upgrade old notes** in the dashboard, or `/upgrade-notes N` in Claude
Code. That keeps each note's text and adds the family, topics and items; it reads text
only, so it's light on usage. The old JSON is kept in `data/claude-v1/`.

## One-time setup

Export your Instagram cookies once, from your own terminal (it needs access to Brave's
cookie store):

```
.venv/bin/gallery-dl --cookies-from-browser brave/.instagram.com --cookies-export data/cookies.txt --simulate "https://www.instagram.com/reel/DR1_bcPgVVf/"
```

Re-run it whenever downloads stop with "Instagram wants a login". `data/cookies.txt`
holds your logged-in session, so don't share it.

### Share-sheet shortcut (iPhone)

Saves anything straight from any app's share sheet, no link copying: in Instagram,
Share → **Share to…** → **Save to Inbox**; in YouTube, Substack or Safari, Share → **Save to Inbox**.
Each tap appends a line to `iCloud Drive/Shortcuts/notes-inbox.txt`, which syncs to the Mac,
and `pipeline.py all` picks it up from there.

Only Instagram links become notes so far. Everything else (YouTube, Substack, other web
pages) waits in the inbox; `pipeline.py status` counts it, and a handler added later
picks it up from there.

Build it once in the Shortcuts app on the phone:

1. **+** → name it `Save to Inbox`. Tap **ⓘ** and turn on **Show in Share Sheet**; set the
   input it receives to **URLs**, **Text** and **Safari web pages**.
2. **Get URLs from Input** (from *Shortcut Input*).
3. **Format Date**: *Current Date*, format **ISO 8601**, **Include ISO 8601 Time** on.
4. **Text**: `Formatted Date` + a space + `URLs`.
5. **Append to Text File**: append *Text* to file path `notes-inbox.txt` (it defaults to the
   Shortcuts folder in iCloud Drive), **Make New Line** on.

In each app's share sheet, use **Edit Actions** to add Save to Inbox to Favorites so it
sits near the top. The file is never emptied; the pipeline dedupes by post, so saving
something twice is harmless.

## Dashboard

```
.venv/bin/python ui.py        # then open http://localhost:8765
```

Shows where every post is (not fetched yet, ready for Claude, notes, skipped, failed, and
the non-Instagram links waiting in the inbox), and runs the steps for you:

- **Fetch and transcribe** runs `pipeline.py all --limit N`.
- **Write notes** runs `/enrich-notes N` in a headless Claude Code session
  (`claude -p`, on your own login, not the API). It may only read and write files and run
  `pipeline.py`. Your Claude usage limits show at the top after a run.
- **Fetch and write notes** does both, one after the other.

If the dashboard says it can't read notes-inbox.txt, macOS is blocking the app you started
it from (Terminal, iTerm, an editor) from iCloud Drive. Allow it under System Settings →
Privacy & Security → Files and Folders (iCloud Drive), or Full Disk Access, then restart it.

One run at a time, with live progress and a Stop button. Each run then shows what it did:
posts fetched, the new notes (click one to read it), new to-dos by list, what was skipped or
failed and why, topics Claude proposed, Claude usage before and after, and what's left for
the next run. The log folds away below it; every run's full output is kept in `data/logs/`.
The page only listens on localhost.

## Running

```
.venv/bin/python pipeline.py all --limit 20   # read the inbox (and export), download, transcribe 20 posts; queue them for Claude
```

Then, in Claude Code in this folder: `/enrich-notes 20`. It writes the notes into the vault.

```
.venv/bin/python pipeline.py status -v        # counts, failures, skip reasons
.venv/bin/python pipeline.py retry            # give failed posts more attempts
.venv/bin/python pipeline.py render --force   # rewrite every note after changing the template
                                              # (loses edits made to them in Obsidian)
.venv/bin/python pipeline.py upgrade --limit N  # packets for /upgrade-notes
.venv/bin/python pipeline.py topics           # proposed topics; --approve T / --reject T
.venv/bin/python pipeline.py merge KEEP DUP   # fold duplicates into KEEP, after writing the
                                              # merged data/claude/KEEP.json
```

Every stage also runs on its own (`ingest`, `download`, `transcribe`, `queue`, `collect`,
`render`) and takes `--limit N` where it makes sense. Stages resume where they left off, so Ctrl-C is safe anywhere.
A newer export can be merged in with `pipeline.py ingest path/to/messages.json`, and
`pipeline.py inbox` reads just the share-sheet file.

`transcribe.py`, `reels/`, `transcribed_reels/` and `transcriptions/` are from the old
manual flow and are not used by the pipeline.
