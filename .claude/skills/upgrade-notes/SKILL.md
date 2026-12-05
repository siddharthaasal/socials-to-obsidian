---
name: upgrade-notes
description: Sort notes from the first format (type and tags) into the current one (family, context, topics, items) so they move into the Obsidian vault. Use when asked to upgrade, backfill, or sort the old notes. Takes an optional number of notes (e.g. "/upgrade-notes 50").
---

# Upgrade notes

Notes written before the vault have a `type` and free-form `tags`. This session sorts
them into the current format. Python writes a packet per note, Claude writes only the
sorting fields to `data/claude/upgrade/<id>.json`, and Python adds them to the note
(whose title and content stay as they are) and renders it into the vault. The
first-format JSON is kept in `data/claude-v1/`.

Use only the Read and Write tools on the packets and result files, and Bash only for the
`pipeline.py` commands below: no scripts, `cat` or `cd`. The dashboard runs this skill
headless, where nothing else is allowed and nobody can approve it.

1. Queue: `.venv/bin/python pipeline.py upgrade --limit N` (N from the arguments; omit
   `--limit` for everything). It prints the ids to upgrade. If none, say so and stop.
2. Split the ids into groups of about 25. Start one `general-purpose` subagent per group,
   up to 5 at a time, in a single message so they run in parallel. There are no images,
   but a few hundred notes still don't fit one context, so don't do them in the main
   session unless there are 10 or fewer; there, read each packet with Read and write
   each result file with Write, one by one. Give each subagent this prompt, with its
   ids filled in:

   > Upgrade these saved notes to the current note format:
   > <ids, one per line>
   > First read /Users/siddharthaasal/00_Code/insta-scrape/.claude/skills/enrich-notes/note-guide.md
   > (the "Output" and "Sorting the note" sections) and
   > /Users/siddharthaasal/00_Code/insta-scrape/.claude/skills/enrich-notes/topics.md.
   > For each id, read data/packets/upgrade/<id>.md (relative to
   > /Users/siddharthaasal/00_Code/insta-scrape). It holds the note's current JSON. Write
   > the result file it names, using the Write tool directly (other agents run in
   > parallel, so no shared helper scripts), with exactly these fields, chosen by the
   > guide from reading the note: `family`, `context`, `topics`, `new_topics`, `items`.
   > Nothing else: the note's title and content stay where they are. The old type and
   > tags are hints, not answers: pick topics from topics.md. Don't run pipeline.py or
   > touch any other files.
   > Reply with one line per id: the family, then the item names if any.

3. When every group is done: `.venv/bin/python pipeline.py collect`. Any file it reports
   as invalid: fix the JSON (read the packet again if needed) and run collect again.
4. `.venv/bin/python pipeline.py render`, then `.venv/bin/python pipeline.py topics`.
5. Report: how many notes were upgraded, how many items were created, the new topics
   proposed (the person approves or rejects them in the dashboard), and any failures.
