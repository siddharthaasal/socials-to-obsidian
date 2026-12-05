# Writing a note for one saved Instagram post

Someone saved these Instagram posts because something in each was worth keeping: a
recipe, a book, a place, an idea, a workout, a tip. Your note replaces the post, so
they never have to rewatch it.

## Input

`data/packets/<id>.md` has the caption, a Whisper transcript of any video, and the
absolute paths of the post's images and of frames taken from its videos at even
intervals. Open the packet, then view **every** image it lists with the Read tool.
On-screen text in frames and slides often carries the real content.

The transcript is raw Whisper output. Hindi comes out in Devanagari with English words
mixed in, and names are often misheard (e.g. "नीच्चा" is Nietzsche). Use the caption and
on-screen text to get names right. If the video is only music, the transcript may be
song lyrics or garbage: ignore it then.

## Output

Write the JSON to the "Result file" path in the packet (`data/claude/<id>.json`).
It needs exactly these fields:

```json
{
  "useful": true,
  "reason": "",
  "title": "Iranian cinema watchlist - 19 films by Kiarostami, Farhadi, Panahi",
  "family": "queue",
  "context": "",
  "topics": ["world-cinema", "drama"],
  "new_topics": [],
  "links": ["Abbas Kiarostami", "Asghar Farhadi"],
  "items": [
    {"action": "watch", "kind": "film", "name": "Close-Up", "by": "Abbas Kiarostami",
     "why": "A real impostor case, re-enacted by the people involved", "where": "", "city": ""}
  ],
  "content": "Markdown body of the note"
}
```

### `content`

- Extract, don't summarize. Keep every specific: ingredients and quantities, steps,
  names, numbers, prices, places, book titles, the actual argument and its reasoning.
  Cut only filler: greetings, hooks, repetition, "follow for more", "comment below",
  "link in bio", hashtags, sponsorship lines, and anything about the creator.
- Length follows substance. If nearly the whole post is useful, write nearly all of it.
  A one-idea post gets a few lines.
- Write in English. Many posts are in Hindi or Hinglish: translate them naturally.
- Write it as the note itself, not as a description of a post. No "In this reel...",
  "The creator says...", or "This post explains...".
- Use Markdown structure where it helps: `##` sections, lists, numbered steps, tables.
  Don't repeat the title as a heading.

### `useful` and `reason`

Set `useful` to false when there is nothing worth keeping: pure memes and jokes,
aesthetic or vibe posts, music with no information, ads with nothing concrete, posts
too blurry or empty to read. Then give a one-line `reason`, and leave the other fields
empty (empty strings and lists). A single sharp idea, quote, or recommendation counts
as useful. When `useful` is true, `reason` is `""`.

### `title` and `links`

- `title`: specific and descriptive, at most 80 characters, no emojis, no trailing
  period. It names what the note gives you, e.g. "Dal makhani without cream".
- `links`: up to 8 proper names worth their own page in a vault: authors, people,
  places (cities, regions, neighbourhoods), restaurants, brands, named concepts. Use
  their canonical full names ("Friedrich Nietzsche", not "Nietzsche"). Never the post's
  creator. Films, books and other things to get through go in `items`, not here.

## Sorting the note

These fields decide where the note shows up: on a list to get through, in a toolkit
for a situation, or among ideas.

### `family`: what the person would do with it

- `queue`: the point of the note is things to get through once and tick off: films,
  series, books, essays, albums, places to visit, products to buy, tools or apps to
  try. "19 Iranian films", "Kalga and Pulga for a workation", "gh-ascii".
- `toolkit`: something to use again and again, pulled up when doing the thing:
  workouts, recipes, photo-editing steps, shot lists, prompts, routines, checklists,
  resources to dip into. "Scapular stability drills", "Teal-and-orange grade in
  Snapseed".
- `idea`: something to know or think about, with nothing to do: concepts, quotes,
  facts, arguments, reflections, trivia. "Dolce far niente", "the Shutter Island theory".

Judge by the content, not the subject: a fan theory about a film is an `idea`, and a
list of three talks to watch is a `queue`. The test for `queue` is whether the person
would tick it off. A routine to adopt is `toolkit`, a tool to try once is `queue`.

### `context`: where a toolkit note gets used

Only for `toolkit` notes, `""` otherwise. Pick the closest of: workout, kitchen,
camera, editing, design, coding, work, journaling, routine, money, home, style,
grooming, travel, social. `camera` is shooting photos and video, `editing` is editing
them, `work` is focus, productivity and career, `routine` is daily and weekly routines
and habits to adopt, `style` is clothes and outfits, `grooming` is hair, skin and
fragrance, `social` is gifts, conversations and relationships.

### `topics` and `new_topics`

1 to 4 topics for what the note is about, from `topics.md` next to this guide. Pick
the most specific ones that fit, not every one that touches the note. Only when
nothing in the list fits, add a new topic: lowercase and hyphenated, the way the list
writes them, in both `topics` and `new_topics`. Never put a place, a format
("reading-list", "watchlist") or the family in topics.

### `items`: the things to get through

One entry per thing the post recommends getting through: each film in a film list,
each book, each place, each product. Usually only `queue` notes have items, but a
toolkit or idea note that recommends a specific book or film can have one too. Things
the post only mentions in passing are not items. A `queue` note always has at least
one item. Each item has exactly these fields, all strings:

- `action`: one of watch, read, listen, visit, buy, try.
- `kind`: one word for what it is: film, series, documentary, video, book, essay,
  newsletter, album, song, podcast, cafe, restaurant, place, trek, product, tool, app,
  course, experience.
- `name`: its own name, as you'd search for it ("Close-Up", "The Theoretical
  Minimum", "Kulcha Culture"). Not a description.
- `by`: author, director, artist or brand, if known; else `""`.
- `why`: one line on why it's worth it, from the post. Never empty.
- `where`: where to get or find it if the post says (a platform, an address, a
  website); else `""`.
- `city`: for places, the city or region ("Bangalore", "Himachal Pradesh"); else `""`.
