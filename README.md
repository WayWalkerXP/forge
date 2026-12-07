# forge

A terminal utility for triaging, converting and shelving audiobook files (m4b
and mp3): from a freshly downloaded file to a book filed in Audiobookshelf.

Attended runs **decide**; unattended runs **execute**. The decision is recorded
as a tag inside the audio file itself, so it survives restarts, folder moves and
rebuilds of this tool, and can be inspected or corrected in MP3Tag or `ffprobe`.

An untagged file is never processed. Nothing happens because forge guessed.

## The disposition tag

Stored as `----:com.apple.iTunes:FORGE_DISPOSITION` (MP4) or
`TXXX:FORGE_DISPOSITION` (ID3).

| Value | Meaning | Output | Original |
|---|---|---|---|
| *(absent)* | not yet triaged | — | untouched |
| `downcode` | re-encode with the standard rules | output dir | → archive |
| `drama` | re-encode, keeping stereo for a full-cast production | output dir | → archive |
| `remux` | repackage as m4b without re-encoding the audio | output dir | → archive |
| `as-is` | already correct; relocate only | output dir | consumed |
| `hold` | looked at, deliberately left alone | — | untouched |
| `delete` | not worth keeping; the run throws it away | — | deleted |
| `needs-attention` | forge tried and could not proceed | — | untouched |
| `done` | written onto outputs so they are never reprocessed | — | — |

Any value forge does not recognise is treated as `hold`. A tag written by a
future version can never make an older version do something destructive.

`delete` is the one value with no undo. Nothing is deleted while triage is
running: the tag can be cleared again right up to the moment `forge run` reads
it, and then the file goes — for a folder book, the folder and everything in
it, including the cover art and any other files left in there. There is no
archived copy, because the decision was that the book is not worth keeping. It
is the only disposition that is not on the numbered part of the triage menu; it
is `9`, and triage confirms it even for a single book. A deletion is refused
outright for anything that is not inside the directory being triaged, so a
`delete` tag that reaches the output directory or the library does nothing.

Disposition records **intent only**. Bitrate and channels come from the rules at
conversion time, so retuning the rules applies to every already-triaged book.

## Install

Everything comes from distribution packages. There is no virtual environment,
so an unattended run has nothing to activate.

```
sudo apt install ffmpeg python3-mutagen python3-requests python3-rich python3-textual
```

`libfdk_aac` is preferred and `aac` is the fallback; forge probes for what your
ffmpeg build actually provides rather than assuming.

Then copy the sample configuration and edit the paths:

```
mkdir -p ~/.config/forge
cp config.sample.ini ~/.config/forge/config.ini
```

`output_dir` and `archive_dir` must not live inside `source_dir`. forge refuses
to start otherwise: a run that can discover its own outputs will convert them
again.

## Use

```
forge triage [DIR]           interactive triage. Reads, edits and tags. Never converts.
forge run [PATHS...]         the executor. No paths means everything tagged.
  -n, --dry-run              show what would happen, change nothing
  -d, --disposition LIST     restrict to given dispositions
  --limit N                  stop after N books
forge list                   show the books in the source directory
forge naming [PATH]          the filename templates, their tags, and an example
forge tags show|set PATHS    non-interactive tag inspection and editing
forge disposition PATHS      read, or set with -s
forge lookup TITLE|--asin    query Audible; --apply FILE writes the result
forge history                recent change groups and their ids
  PATH                       one file, field by field
  --stats                    database summary
forge undo GROUP_ID          put that group's previous tag values back
  -n, --dry-run              show what would be restored, change nothing
```

### Undoing a tag change

Every tag write forge makes — in triage, from an Audible lookup, from
`forge tags set` — is recorded as a **change group**. `forge history` lists them
newest first, and the number in brackets is what `forge undo` takes:

```
$ forge history
[7] 2026-10-12 13:39  ASIN 1528866738  (1 field(s))   Ironclads.m4b
[6] 2026-10-11 18:56  ASIN 1528866738  (10 field(s))  Ironclads.m4b
[5] 2026-10-11 18:51  ASIN B0GY23SNTX  (11 field(s))  1453.m4b

$ forge history "/path/to/Ironclads.m4b"      # field by field
$ forge undo 6 -n                             # preview
$ forge undo 6                                # asks before writing
```

`forge undo` with no id lists the ids rather than undoing anything. One edit is
one group however many files it touched, so undoing a folder book's tagging
restores every track in one step. Cover art is recorded but not restorable — the
database stores a hash and a size, not the image.

### Triage

| key | action |
|---|---|
| `space` | set the disposition (every marked book, if any are marked) |
| `x` | clear the disposition (likewise) |
| `m` | mark the selected book and move down |
| `M` | mark every book the filter is showing, or unmark them |
| `U` | clear every mark |
| `e` | edit tags (a folder book asks which track first) |
| `a` | Audible lookup |
| `d` | check this book against the Audiobookshelf library |
| `D` | check every book that has an ASIN |
| `/` | search title, author, series or ASIN |
| `f` | cycle filters (all / untriaged / attention / blocked / ready / duplicate / new-author) |
| `s` | sort the list |
| `r` | rescan |
| `c` | clean this book's metadata with the configured model |
| `C` | clean every marked book |
| `R` | review the AI proposals that are waiting |
| `,` | settings |
| `q` | quit (waits for anything still running) |

The list shows **disposition** and **readiness** in separate columns, because
the state worth noticing is a disposition set on a book that cannot be converted
— forge will defer that book rather than obey blindly. Readiness is computed on
every refresh, so it can never go stale against the file.

The list keeps its place. An action rebuilds the table, but the cursor stays on
the row it was on and the list stays scrolled where it was, so marking a run of
books part-way down a long list moves the view by one row per keystroke rather
than jumping a screenful each time. The highlighted row is also kept on screen
when the list gets shorter underneath it — the detail panel grows by a line for
a book with a blocking reason or a new author, the terminal itself can be
resized, and at a width where the columns do not fit, the horizontal scrollbar
is drawn over the list's bottom line. A selected row that is off screen is
still what the next keystroke acts on, so it is never left there.

The cursor follows the *row*, not the book that was on it: the triage order
moves a book as soon as it is triaged, so the row under the cursor holds the
next book to look at.

The bottom row carries two things: `Last action:` on the left, the result of
whatever you did most recently, and an activity indicator on the right. It reads
a dim `[Idle]` when nothing is running, and an accented `[⠙ Scanning directory]`,
`[⠹ Writing tags]`, `[⠸ Writing disposition]` or `[⠼ Saving tag snapshot]` while
work is in flight. The spinner animates, which is the part that distinguishes
slow work from a wedged interface — scanning a large directory and writing tags
into a multi-gigabyte container both take long enough to look like a hang.

### Editing a folder book's tags

A folder book is one book made of many files, and its tags live at two levels:
the ones every track shares — author, album, series, ASIN — and the ones that
belong to the track, which is title, track number and disc.

`e` on a folder book therefore asks what the edit applies to. The table lists
the tracks with their track number and title; `enter` edits the one under the
cursor and writes to that file alone. `b`, or the button, edits the book as a
whole: those fields are written to every track, and the per-track ones are not
offered at all, because a title written to twelve files turns twelve chapters
into twelve copies of "Chapter 1". A track whose tags cannot be read stays in
the list, labelled, since it is usually the one worth looking at.

Reading a long book's tracks takes a moment, so it happens on a worker with the
activity indicator running rather than freezing the interface.

### Setting a disposition on several books at once

`m` marks the selected book and moves down, so marking a run of them is one
keystroke each. `M` marks everything the current filter is showing — or unmarks
it, if it is all marked already — and `U` clears every mark. Marked rows carry a
`✓` in the `sel` column.

With anything marked, `space` and `x` apply to the marked books rather than to
the one under the cursor. The disposition dialog says so (`Set disposition — 7
marked books`) and, because the choice is one keystroke away from an accidental
`M`, a batch write stops to confirm and names what it is about to touch. One
marked book is not a batch: it writes straight away, like `space` always has.

`delete` is the exception: it confirms however few books it is going to, and the
dialog says that the next run deletes the files with no archived copy. On the
disposition menu it is not one of the numbered choices at all — it is `9`, with
a gap above it, so a slip of a fingertip on `5` cannot land on it.

A few details chosen deliberately:

* **Marks are keys, not rows**, so they survive a re-sort, a filter change and a
  rescan. A mark on a book that has since left the directory is dropped.
* **A filter does not narrow a batch.** If marks are hidden by the current
  filter they are still written to, and the status line says how many are out of
  sight, because a mark is an explicit instruction.
* **One bad file does not stop the run.** The books that could be tagged are,
  the failures keep their marks so they can be retried, and the status line
  names the first failure.
* **A completed batch clears the marks it acted on**, since a stale mark is what
  would make the *next* `space` write the wrong thing.

### Marketing out of the title

Publishers use the title field as advertising space, so the same book arrives as
`The Land: A LitRPG Adventure`, `The Land (A LitRPG Adventure)` or
`The Land - A LitRPG Adventure`. No rule can tell marketing from a title, so
forge keeps a list of phrases *you* have said are not part of one, in
`state_dir/titles.sqlite3`.

Each phrase is removed with whatever punctuation was holding it on — a colon, a
dash, a bracket pair — back to the end of the real title. A question mark or
exclamation mark that touches the title survives, because it belongs to the
title:

```
"What Could Go Wrong?: A LitRPG Adventure"  ->  "What Could Go Wrong?"
"The Land: A LitRPG Adventure!"             ->  "The Land"
"The Land (Deluxe Edition): A LitRPG…"      ->  "The Land (Deluxe Edition)"
```

The second loses its `!` because a colon and a space stand between it and the
title — it was punctuating the marketing. The third keeps its bracket, because
the text inside it opened one.

It applies to the `title` and `album` tags, which hold the same thing for a
book, and so to the folder name, which comes from `album`. **The subtitle is
left alone**: that is where this text belongs, and Audiobookshelf shows it
separately. A phrase that would leave nothing at all is not removed — a book
with no title has no name and no shelf, while an untidy title is merely untidy.

It runs when a book is **shelved**, so it applies to future books only; nothing
already in the library is retitled. `forge shelve --no-title-cleanup` skips it.

| command | what it does |
|---|---|
| `forge titles` | the editor (or the list when not a terminal) |
| `forge titles --report` | print the list |
| `forge titles --add "A LitRPG Adventure"` | add a phrase (repeatable) |
| `forge titles --remove "..."` | remove one |
| `forge titles --test "The Land: A LitRPG Adventure"` | show what a title would become |
| `forge titles --suggest` | read the library and list text that trails several titles, as candidates |

The editor works like `forge authors`: `a` adds, `e` edits, `d` deletes, `u`
drops every unsaved change, `t` tries a title of your own against the list, `/`
searches, `o` sorts, `s` saves with a confirmation, and quitting with unsaved
work offers save / discard / stay. The add and edit dialog previews what the
phrase would do to an example title as you type.

Deleting **is** allowed here, unlike an author identity: a phrase is a decision
about text rather than a record of anything, and the worst a wrong deletion
costs is that the next book keeps its marketing.

`--suggest` never adds anything by itself. `Book 2` trails plenty of titles and
belongs to none of them.

### Ordering the list

`s` opens the sort dialog. A number or the arrow keys picks the column, `r`
reverses the direction, `enter` applies it and `escape` leaves the list alone.
The dialog opens on whatever the list is sorted by now, so reversing an existing
sort is `s`, `r`, `enter`.

| order | by |
|---|---|
| `triage` | needs attention first, then by name — how the list opens |
| `title` | album or title, falling back to the file name |
| `author` | author, then title within an author |
| `series` | series, then number within a series |
| `name` | the name on disk |
| `disposition` | untriaged first, then by what forge will do |
| `readiness` | books that cannot be converted first |
| `duplicate` | library duplicates first; unchecked books last |
| `bitrate` | encoded bitrate, lowest first |
| `duration` | shortest first |

Two rules hold in every order. **Blanks sink**: a book with no author, no
series, or no bitrate because it could not be probed goes to the bottom in both
directions, so reversing never promotes the books carrying the least
information. **Ties break by file name**, so the list does not shuffle between
refreshes. The order survives a filter change and a rescan, and the cursor stays
on the book it was on.

### One author, however Amazon spelled them

Amazon's contributor records do not insist on one spelling, so the same author
arrives as `J.N. Chaney`, `J. N. Chaney`, `JN Chaney` and `J N Chaney` —
sometimes two of those from one API call. Audiobookshelf indexes the author
*tag*, so each spelling becomes its own shelf there, and the library tree grows
a folder per spelling to match. One author in this library had 31 folders and
245 books.

What makes it tractable is that **Audible gives every contributor an ASIN, and
that ASIN does not vary**:

```
tag "JN Chaney"      → B00W2ZAK7E
tag "J. N. Chaney"   → B00W2ZAK7E
tag "J.N. Chaney"    → B00W2ZAK7E
```

So identity is a lookup, not a guess. `forge/authors.py` keeps the answers in
its own SQLite file (`state_dir/authors.sqlite3`): an `author` table of
identities, an `author_alias` table mapping every spelling ever seen to one of
them, and an `author_asin` table holding every Audible contributor id that
turned out to be the same person — because Amazon issues several. It keeps
three contributor records for David Baldacci, so three lookups of his books
produce three ids for one author; they are folded onto one identity rather than
splitting his shelf three ways. `shelve` resolves each contributor through it, writes the canonical
spelling into the tag — so ABS indexes one author — and files the book under
that name, so the folder follows the tag rather than being fixed separately.

Three tiers, strongest first:

1. **The book has an ASIN**, so Audible names its contributors. Where it also
   gives a contributor ASIN, that is the identity. Where it does not — and for
   self-published authors it very often does not, returning a bare
   `{"name": "Rhaegar"}` — the identity is derived from the name itself and
   stored as `name:rhaegar`, which is weaker and says so. One call per book
   whose authors are not already known, and none at all for a book whose
   authors the registry has seen, so a second run is free.
2. **No ASIN**, but the spelling reduces to a key already in the alias table —
   casefolded, punctuation and spacing dropped — so `J N Chaney` resolves
   offline.
3. **Neither.** Nothing happens. The name is written exactly as it arrived and
   recorded as a candidate, because the alternative is guessing.

**An Audible contributor id is not proof of identity.** Amazon gives every
Great Courses lecturer the imprint's own id — one payload returns
`B06XPWVHFB` twice, once as `Constance Kassor` and once as `The Great
Courses` — and Steve Cavanagh shares Mark Dawson's. So a shared id is
believed only when the two names look like one person: one key a subsequence
of the other with a length ratio (a middle initial, an expanded first name,
an honorific, a typo), or the same tokens in a different order
(`Baldacci, David` is `David Baldacci`). That keeps the thirteen genuine
merges in this library and rejects the two wrong ones, which had been about to
erase a lecturer's name from her own author tag. A disputed id is not used as
an identity either: the author is keyed by name, and the id stays with
whoever already held it.

**The key deliberately does not drop initials.** `Brandon Morris` and
`Brandon Q. Morris` reduce to different keys and are never joined
automatically: they might be two people, and a rule clever enough to join them
is also clever enough to join two real authors who share a surname. Only an
author ASIN, or `forge authors --link`, settles that case — once, permanently.

Collaborations get one shelf per line-up. A folder that already names the same
people is reused whatever order it used, so nothing already shelved is renamed
for the sake of it; when a folder has to be created, the names are listed
**alphabetically** — by the whole name as written, first name first, with no
guessing at which part is a surname. Audible bills the same pair in a different
order from one book to the next, and without this that makes a second shelf for
the same two people.

The **tag keeps its billing order**. Only the folder name is sorted: the order
Audible lists authors in is information, and not forge's to rewrite.

Not every comma separates two people. `L. E. Modesitt, Jr.` is one author, and
reading that comma as a separator gave Audiobookshelf an author called `Jr.`
with 39 books in this library. A comma-separated part that is *only* a name
suffix — `Jr`, `Sr`, `II`, `III`, `IV`, `PhD`, `MD`, `Esq` and friends, an
explicit list rather than a guess — rejoins the name before it. A real
co-author after a suffix still splits correctly:
`Martin Luther King, Jr., Coretta Scott King` is two people.

Triage flags an author forge has never identified: the name shows **yellow** in
the `author` column, and the detail panel says `★ new author … this spelling
becomes a shelf in the library`. The spelling in that tag is about to become a
folder and an Audiobookshelf author, and triage is the last point at which
changing it is free — so a name forge cannot place is coloured rather than
silently accepted. `f` cycles to a `new-author` filter that narrows the list to
exactly those books.

Accepting an Audible match clears the flag, because that lookup is what settles
the question: the product carries Audible's contributor ASINs, so the author is
identified the moment you apply the tags rather than hours later when `shelve`
gets to it. The flag also clears when shelving identifies an author, or when you
do it yourself with `forge authors --link`. What stays flagged is an author
forge has no identity for — a hand-typed name, or a book with no ASIN — which is
the case worth a second look.

The colour is advisory: if the registry cannot be opened at all, the list
behaves exactly as it did before any of this existed.

When the registry knows the author but the tag spells them differently, the
panel says `⇒ shelves as J. N. Chaney` instead, since nothing needs checking —
that rewrite is the mechanism working.

`forge authors` opens a review interface over the registry — the frequency vote
is the best rule a machine has and it is wrong often enough to want checking.
It lists every identity with the spellings Amazon has used, how many books the
author has, and how many contributor ids they hold.

| key | action |
|---|---|
| `e` / `enter` | change the spelling; the author's other spellings are offered as numbered choices |
| `p` | pin or unpin the name |
| `u` | drop this row's unsaved change |
| `/` | search name, spelling or identity |
| `f` | cycle filters (all / recorded more than one way / pinned / unpinned / no Audible id / unsaved / unidentified) |
| `o` | sort (books, name, spellings, ids, pinned, recently changed) |
| `s` | save |
| `q` | quit |

**Nothing is written until you save.** Edits live in memory, the status bar
shows `[3 unsaved]`, `s` asks for confirmation, and quitting with unsaved work
offers save / discard / stay. Saving **pins** each name, so the next backfill's
frequency vote cannot overrule a choice you made on purpose.

Deliberately limited: no identity can be deleted, no key edited, and a blank
name is refused three times over — in the dialog, when the save is built, and by
the registry itself. The interface opens the registry and nothing else: no tags,
no files, no change log. Reviewing a name is not an instruction to go and
rewrite a library; `forge backfill` does that, when you ask it to.

The 198 spellings with no identity at all appear in their own read-only filter,
so junk in an author tag (`Full Cast`, `40k Books`) is visible. Linking one to
an identity stays a CLI job, since that is the one operation where a wrong
answer merges two real people.

Non-interactive callers are unaffected: a pipe, a cron job, or `--report` gets
the text summary.

| command | what it does |
|---|---|
| `forge authors` | the review interface (or the text report when not a terminal) |
| `forge authors --report` | the text report: what the registry knows, and which authors Amazon records more than one way |
| `forge authors "JN Chaney"` | the identity behind one spelling, its other spellings, and its Audible ids |
| `forge authors --unknown` | spellings it could not place |
| `forge authors --link "Brandon Morris" B01N7UFRX4` | declare a spelling to be a known author (an ASIN, or a `name:` identity) |
| `forge authors --rename B00W2ZAK7E "J. N. Chaney"` | change how an author is written |

`forge shelve --no-author-lookup` keeps the registry but asks Audible nothing;
`--no-canonical-authors` ignores the registry altogether and shelves under
whatever the tags say.

**Known rough edge.** The canonical spelling is whichever one was learned first,
which is effectively arbitrary — Amazon's own display name for an author varies
between products. It is stable (a later lookup never renames an author, because
that would make the library rename itself at random), and `--rename` fixes any
you care about. Choosing it by frequency across the whole library is a job for
the backfill pass, which has the whole library to count over.

### Quitting while something is running

`q` quits immediately when nothing is in flight. If a write is still going it
does **not** quit: the interface stays up, the indicator reads `[⠙ Finishing
writes before quitting]`, the status line says how many writes it is waiting
for, and forge exits by itself the moment they land. Keys other than `q` are
ignored while it waits, so a stray `r` cannot start new work and extend the
wait.

This is not a safety ritual — it is what was already happening, made visible. A
thread cannot be interrupted, so the old `q` tore the interface down and left
the *process* sitting there silently until the write finished, with no prompt
and no explanation. A ctrl+c in that window printed a traceback over a write
that was, in fact, still running. Waiting for read-only work (a scan, a library
check) is shown for the same reason: the process would wait regardless, so it
may as well say so.

### Is this one already in my library?

`d` asks Audiobookshelf whether the selected book is already shelved, and `D`
asks about every book in the list that has an ASIN. The answer appears in the
`dup` column — `dup` for a match, `new` for a book the library does not have,
`err` when the server could not be reached — and the `f` filter has a
`duplicate` setting that narrows the list to the matches. A match also opens a
dialog naming the shelved copy, because the moment worth interrupting is the
one just before you spend an hour converting a book you already own.

The match is on **ASIN only**. Titles collide across editions, abridgements and
re-releases, so a book with no ASIN is reported as unchecked rather than as new:
"I could not tell" and "you do not have this" are different answers, and only
one of them is safe to act on. Run the Audible lookup (`a`) first if you want a
book included.

Nothing is written to Audiobookshelf, and nothing on disk changes: the check
reads the library and reports. The whole library index is fetched once per
session — a few seconds on a large server, with the activity indicator showing
`Indexing library` — and every check after that answers instantly.

This needs credentials, and they are optional: everything else in forge works
without them. Put them in `[audiobookshelf]` in the config, or keep them out of
the config file and in a `.env` instead:

```
AUDIOBOOKSHELF_URL = "http://audiobookshelf.lan:13378"
AUDIOBOOKSHELF_API_KEY = "…"
AUDIOBOOKSHELF_LIBRARY_ID = "…"     # optional; without it, every book library is indexed
```

forge looks for that file next to the config, then in `~/.config/forge/.env`,
then in the forge directory, and `FORGE_ENV=/path/to/file` overrides the search
entirely. It holds an API key, so `chmod 600` it. Values set in the config file
win over the environment, which wins over the `.env`.

### AI-assisted metadata cleaning

Optional, off by default, and off until you configure it. With it off, forge
behaves exactly as it did before: no endpoint is contacted, nothing is sent
anywhere, and the deterministic cleaning that has always run at shelve time
still runs.

The design in one line: **the model proposes, forge validates, you authorise.**
Nothing the model says reaches a file. It produces rows in a database, and a
keystroke of yours turns one of those rows into a tag write — through exactly
the same code path, and exactly the same checks, as editing the field by hand.

#### What it is for

Publishers treat the metadata fields as advertising space, and `forge titles`
only helps once you have named the phrase. This is the other half: a model
reading one book's tags and proposing what the cleaned version looks like.

```
title    Overwhelming Force: A Military Space Opera (The Bad Company, Book 7)
      →  Overwhelming Force
author   John Russell, Jim Anderson - Translator
      →  John Russell
series   The Bad Company: A Military Space Opera
      →  The Bad Company
```

The subtitle is left exactly as it was. That is where "The Bad Company, Book 7"
legitimately lives, and a cleaner that could edit it would tidy away the one
field that is supposed to say so.

#### Configuring it

Press `,` for Settings. The AI section wants three things:

- **Enabled** — the switch. Turning it off keeps every other setting, so
  switching the feature off and on again does not mean configuring it twice.
- **API base URL** — any OpenAI-compatible endpoint. Paste whatever your server
  printed: `http://box:8080`, `http://box:8080/v1`, even
  `http://box:8080/v1/chat/completions` all name the same endpoint and forge
  works out where `/v1` goes. A URL already behind a prefix (`/api/v1`,
  `/openai/v1`) is left alone.
- **API key** — optional, for an endpoint that wants one. Masked as you type.

Then **Fetch models**, which calls `GET /v1/models` and fills the dropdown. It
is also the only honest test of whether the endpoint and the key work, and it
says which of them did not: a refused key, an unreachable host, a timeout, a URL
with no API behind it, and a server with no model loaded all read differently.

The selected model is remembered across restarts. If it is no longer in the
list the next time you fetch, forge says so and keeps it selected rather than
quietly picking another one — which model produced a proposal is part of what
the proposal means.

Nothing about the inference itself is configurable: no temperature, no context
size, no token limits, no concurrency. Those are forge's to choose, and a
setting somebody could lower is one they would eventually lower into the
failure it exists to prevent — the output budget is eight thousand tokens for
five short fields because a model that thinks before it answers spends almost
all of it on the thinking, and at a thousand the answer came back cut off in
the middle of a word. The choices are deliberate — temperature zero because this is a transformation and
not a brainstorm, one request at a time because a local server serialises them
anyway, and a finite timeout on everything.

forge is not coupled to any particular server. llama.cpp, Ollama, LM Studio and
OpenAI itself differ in which *optional* parts of the protocol they implement,
not in the parts used here, and the one real difference — whether the server can
enforce a JSON schema — is negotiated rather than configured. forge asks for
schema enforcement, falls back to `json_object` if the server refuses, and falls
back again to asking in the prompt; the weaker form is then remembered for the
rest of the session rather than being retried for every book. It validates every
answer itself either way, because schema enforcement means well-formed, not
true.

#### Where the API key is kept

Not in the config file, and not in any database. forge uses the operating
system's credential store when there is a working one — if `python3-keyring` is
installed *and* a round trip through it actually succeeds, which on a headless
box it often does not.

Failing that, it writes an encrypted file:

```
~/.local/share/forge/credentials/ai_api_key.enc     the ciphertext, 0600
~/.local/share/forge-keys/credentials.key           the key, 0600
```

Two directories on purpose: whoever copies the state directory for a backup
takes the ciphertext and not the key. The cipher is built from `hashlib` alone
(encrypt-then-MAC over an HMAC-SHA256 keystream), because forge installs from
distribution packages with nothing extra. It is protection against a key sitting
in a file somebody later copies, against the key being readable by another
account, and against it turning up in a log — not against someone running as
you, which nothing a single-user tool does would be.

There is no plaintext fallback. If the key cannot be stored securely, it is not
stored.

The database holds the *name* the credential is filed under, never the
credential. The endpoint recorded in the audit trail is stripped of any
userinfo, so a URL in the form `https://user:secret@host/v1` does not become a
row somebody later prints.

#### The prompt, and its revisions

The cleaning policy — what counts as marketing, how to treat an editor credit,
when to leave a field alone — is a user-editable prompt, in the same settings
screen. forge ships a default; **Restore Default Prompt** puts it back in the
editor.

The protocol is *not* in that prompt. The field names, the keep/set/clear
contract, the identifier that proves an answer is about the book that was asked
about, and the instruction that book metadata is data rather than instructions
are forge's, and an edit cannot break them. Editing the policy cannot produce a
run of "malformed response" with nothing to say why.

Saving a changed prompt records a new immutable revision and makes it active.
Saving an unchanged one records nothing — the screen saves everything together,
so adjusting the endpoint should not mint a prompt revision identical to the
last. Every evaluation stores the revision id it used, so an old proposal keeps
saying `metadata_cleanup r2` after the active prompt has moved on to r7. There
is no revision browser and no rollback UI: the history is there for auditing,
and `Restore Default Prompt` plus a save is how you go back.

#### Cleaning, and reviewing

`c` cleans the book under the cursor. `C` cleans every marked book.

Processing comes first and review second, deliberately. Each book is one
request, sent in turn, and the whole queue finishes before the review screen
opens. Reviewing between requests would make a local inference server unload and
reload the model for every book, which on a CPU box is most of the wall clock.

One book per request is also deliberate: it keeps the context small, stops one
book's title leaking into another's answer, makes a bad answer cost one book
instead of twenty, and turns validation into a comparison rather than a parse.

The progress dialog shows the total, how many are done, which book is in flight,
how many proposed changes, how many were already clean, and how many failed.
`c` or escape cancels. Cancelling keeps everything already answered — the
proposals are written to the database as each book finishes — and the request in
flight is allowed to finish rather than being abandoned half-written.

One failed book does not stop the queue. A *systemic* failure does: a refused
API key is the same answer two hundred times, so the queue ends and the books it
never sent are recorded as cancelled with the reason, rather than going quiet.

The review screen shows, per book, the original value and the proposed one, the
model, the prompt revision, and the endpoint. A proposed value is green, a
proposal to empty a field is red, and both carry a `+`/`-` marker and a state
word, because this gets read over SSH in whatever palette the terminal happens
to have.

| key | action |
|---|---|
| `a` | accept the highlighted field |
| `r` | reject it (kept in the audit trail) |
| `e` | edit the proposed value, then accept it (the only way to apply an `invalid` one) |
| `A` | accept every proposal for this book |
| `R` | reject every proposal for this book |
| `s` | skip this book, leaving it pending |
| `n` / `p` | next / previous book awaiting review |
| `Y` | accept all remaining changes |
| `escape` | close |

Each decision is written as it is made, so closing the screen half way through
keeps the half that was done and commits none of the half that was not. A book
that proposed nothing never enters the queue, though its evaluation is still
recorded.

`Y` is the deliberate bulk approval. It asks first, saying how many books and
how many changes, and then takes exactly the same path as accepting one field at
a time: every check still happens, and anything that could not be applied is
reported. What it skips is the keystrokes, not the safeguards.

#### What cannot happen

- **Only five fields may change**: title, album, author, narrator, series.
  Everything else — subtitle, series number, description, genre, publication
  date, ASIN, file paths, dispositions — is supplied as read-only context at
  most. An answer that mentions a field outside the five is rejected whole,
  because quietly dropping it would hide that the model tried.
- **A folder book is not asked about its title.** A folder book's title tag
  names the track, which is why the manual editor leaves it out too; a cleaned
  book title written to every file would turn twelve chapters into twelve copies
  of one name.
- **Author and Album can never be saved blank.** They name the two folders a
  book is filed under. A proposal to empty either is recorded, shown as
  `invalid`, and refused — by the review screen, by the bulk acceptance, by the
  editor, and by manual editing, which now refuses it too. Whitespace counts as
  blank. The model is free to propose it; forge is not free to write it.
- **An empty field stays empty.** Cleaning is not enrichment. A proposal that
  fills in a field which currently holds nothing is marked `invalid` and
  refused, however plausible it is — the first live model to see a book with no
  series tag proposed "The Bad Company", read off the title's bracket, and the
  shipped prompt already told it twice not to. A plausible guess written to six
  hundred books is a series that does not exist. If you want the value, `e`
  edits the proposal and your version is recorded as `modified`: a person
  deciding, not a model guessing.
- **A stale proposal cannot overwrite a newer change.** Before anything is
  written, forge re-reads the file and checks that the field still holds the
  value the evaluation was made against. If it does not — you edited it by
  hand, an Audible match landed, a second evaluation ran — the proposal is
  marked stale and refused, for the single acceptance and the bulk one alike.
- **Two answers do not queue up behind each other.** Re-evaluating a book marks
  the earlier pending proposals superseded, so there is never a pair of pending
  values for one field waiting to be applied one after the other.
- **An answer about another book is refused.** Every request carries the book's
  identifier and every answer has to carry it back.
- **Book metadata is data.** A description containing something that reads like
  an instruction is text to be cleaned. Nothing can prove a model ignores one —
  that is the model's business — but an answer that acted on it can only express
  itself as a field outside the five or an identifier that does not match, and
  both are rejected.
- **Certificates are verified.** There is no setting to turn that off.
- **No telemetry, and no default endpoint.** Metadata goes to the endpoint you
  configured and nowhere else.

#### Coming back to a review

Pending proposals survive a restart. Triage says so when it opens — `3 AI
proposal(s) on 2 book(s) are waiting to be reviewed - press R` — and `R` reopens
the queue without a single new request. Skipping a book leaves it pending; it
stays that way until it is accepted, rejected, superseded or found stale.

#### When something goes wrong

Everything is reported on the status line or on the screen that caused it, and
nothing takes the interface down with it:

| what happened | what you see |
|---|---|
| AI switched off | `AI cleaning is switched off - turn it on in Settings (press ,)` |
| no endpoint, or no model | the missing part is named |
| host unreachable | `could not reach the inference server at …` |
| key refused | `the inference server rejected the API key` — and the queue ends |
| timeout | the book fails; the queue carries on |
| model not served | the queue ends, naming the model |
| server error | the book fails; the queue carries on |
| no schema support | silently negotiated down, once per session |
| answer cut off | `the model ran out of output tokens before finishing its answer` |
| malformed JSON | `the model's answer was not valid JSON`; that book fails |
| a protected field in the answer | `tried to change fields that are not allowed to change: …` |
| wrong book identifier | the answer is refused |
| blank author or album | shown as `invalid`, never written |
| a value for an empty field | shown as `invalid`, with the reason on the status line |
| stale proposal | `album has changed since the evaluation: it now holds …` |
| database write failure | reported; the tag write is still in `forge history` |

Everything is also in the debug log: `forge triage --log /tmp/forge.log`. The
log never contains the API key.

#### Where it is stored

A database of its own, `~/.local/share/forge/ai.sqlite3`, beside the author
registry and the phrase list rather than inside the change log — these are the
newest tables forge has, and the change log must never be at risk from a
migration of something else. It is created on first use; nothing migrates, and
nothing existing is touched.

It holds the configuration (one row), the prompt revisions (append-only), one
row per processing run, one evaluation per book per run — including the failures
and the ones that proposed nothing — and one row per proposed field change, with
its original value, the proposed value, what you finally accepted, and the
disposition: `pending`, `accepted`, `modified`, `rejected`, `stale`,
`superseded` or `invalid`.

Rejected proposals are kept. The most useful thing in that table, the next time
the prompt is edited, is what the model got wrong before.

An accepted write is also recorded in the ordinary change log, as source
`ai-clean`, so `forge history` shows it and `forge undo` can put it back.

### Running it on demand, or from cron

```
forge run                                  # everything tagged
forge run ~/audiobooks/one-book.m4b        # just this one
forge run -d downcode --limit 5            # the first five downcodes
forge run --dry-run                        # plan only
```

`bin/forge-cron` is the nightly pass: it converts, then shelves, with
timestamps and exit-code reporting for each stage.

```
30 2 * * * /path/to/forge/bin/forge-cron >> /path/to/forge/cron.log 2>&1
```

Pass `--no-shelve` to convert only, or `--shelve-only` to file books that are
already converted. Shelving runs even when a conversion failed: the books that
did convert should still reach the library, and a book that failed was left
where it was with its disposition intact.

Output is line-oriented and colour-free whenever stdout is not a terminal, so
`cron.log` stays readable.

Press `q` during an attended run to stop after the current book; `p` pauses.
Ctrl-C does the same, and a second Ctrl-C abandons the conversion in flight,
killing ffmpeg and removing its temporary file.

Exit codes: `0` success, `1` failures, `2` usage, `3` configuration, `4` already
locked, `130` interrupted.

### Shelving: into the Audiobookshelf library

The last step. `forge shelve` reads the output directory and files each
finished book where Audiobookshelf expects it — by default:

```
<library>/<Author>/<Series>/<NN - Album>/<Album (year) [asin]>.m4b
```

```
forge shelve -n                            # compute every destination, change nothing
forge shelve                               # file them
forge shelve ~/converted/one-book.m4b      # just this one
forge shelve --target /other/library       # somewhere else, once
forge shelve --csv plan.csv -n             # the dry-run CSV, for a spreadsheet
```

For each book, in order:

1. **Tags are read.** No author, or no album and no title, and the book is
   skipped with the reason — a book with no author has no shelf to go on.
2. **The ASIN is checked against the library.** Already there, and the file is
   moved to a duplicates directory (`<source>/duplicates` by default) instead,
   so you still have it but Audiobookshelf never sees two. A book with no ASIN
   is shelved without the question being asked; a library that cannot be
   *reached* blocks the book rather than risking a duplicate.
3. **Two tags are tidied**, because Audiobookshelf reads them and gets them
   wrong otherwise: role credits come off the author (`Mary Smith -
   Translator` is not an author, and would otherwise get her own shelf, while
   `Tom Clancy aka Jim Jones` is two authors), and the track number is removed,
   since a single-file book carrying one shows up as track 1 of a set. Both
   edits go through forge's tag layer, so they appear in `forge history` and
   `forge undo` puts them back — in the library copy, because the change log
   follows the file when it moves.
4. **The file is moved**, never overwriting: a name already taken gets a `(2)`,
   and two books that compute the same name in one run get different ones.
   Within one filesystem the move is a relink — instant, whatever the size.
   Across filesystems it is copy, hash both ends, then remove the original.

The series part is zero-padded (`3` → `03`) so folders sort, and an illegal
character in a name becomes `_` (`Space: 1969` → `Space_ 1969`). That is not a
style choice: it is what is already on disk, and normalising differently would
file the same author under a second folder.

### Naming

The layout above is two settings, not a rule baked into the code:

```ini
[naming]
shelf_template    = <author>/<series>/<series_part> - <album>
filename_template = <album> (<year>) [<asin>]
```

Literal text is used as written, `<tag>` is replaced with the book's tag value,
and in `shelf_template` a `/` separates directories. The available tags are
`<author>`, `<album>`, `<title>`, `<subtitle>`, `<series>`, `<series_part>`,
`<narrator>`, `<asin>`, `<year>`, `<publisher>`, `<language>` and `<genre>`;
`config.sample.ini` lists them with examples, and `forge naming` prints them
with whatever the current templates would produce — give it a file and it
names that book instead of the example.

`forge run` uses `filename_template` too, so a conversion output already has
the name it will keep in the library. It used to have its own convention,
`Author - Title.m4b`, which carried no series, year or ASIN and collided
whenever an author reused a title across two series.

Optional parts look after themselves, since most books have no series and
plenty have no ASIN: a bracketed run whose tags are all empty is dropped with
its brackets (`(<year>)` leaves nothing, not `()`), punctuation next to an
empty tag goes with it (`<series_part> - <album>` is just the album for a
standalone), and a `shelf_template` directory that comes out empty is skipped.

Both templates are parsed before `forge run` or `forge shelve` looks at a
single book, and a bad one is fatal: an illegal character in the literal text,
an unknown tag, an unclosed `<`, or a template that could only ever render
empty stops forge with the setting named and nothing moved. Nothing is
silently corrected, because a sanitised surprise leaves a library to clean up
by hand. Characters arriving in the *tag values* are the separate, documented
case above — they become `_`, as they always have.

`library_dir` is optional and forge never creates it — a typo should fail
loudly rather than quietly start filling a second library beside the real one.
Nothing is ever written *to* Audiobookshelf: forge reads the library and moves
files, and the server picks them up on its own schedule.

## The encoding rules

Operating on the source bitrate bucketed to the nearest 8 kbps, since encoders
undershoot their nominal rate.

| source | result |
|---|---|
| mono, under 32 kbps | **declined** — re-encoding gains nothing |
| mono, 32–63 kbps | matched to the source rate, mono |
| mono, 64 kbps and up | 64 kbps mono |
| stereo, under 64 kbps | **declined** |
| stereo, 64–127 kbps | half rate, downmixed to mono |
| stereo, 128 kbps and up | 64 kbps mono |
| `drama`, stereo | 128 kbps if the source allows, else 64 — **stereo kept** |
| `drama`, mono | the standard rules |

`max_bitrate` caps ordinary narration. It deliberately does **not** cap `drama`:
that cap exists to shrink narration, and applying it would defeat the point of
marking a book as dramatised.

A declined book whose disposition said to convert becomes `needs-attention`,
with the reason recorded, and sorts to the top of the next triage session.

## What protects your library

Conversions are transactional, in this order:

1. convert to a temporary file beside the final output
2. validate it against the source
3. copy the source's tags and cover onto it
4. only then promote it to its final name
5. only then archive the original
6. finally, stamp the output `done`

The source is never touched until steps 2 and 3 both succeed, so a failed run is
always safe to simply run again.

- **Validation** compares the output against the source: channel count, bitrate
  within tolerance, duration within 1% or 2 seconds, and chapter count exactly.
  A truncated or chapter-stripped output is rejected and discarded.
- **Nothing is overwritten.** Promotion uses an exclusive create; an existing
  output stops the plan; archive collisions get a `(2)` suffix.
- **Nothing is deleted** unless you said so. Originals move to the archive. The
  exceptions are the source of an `as-is` relocation, and only after a
  byte-for-byte hash comparison of the copy; and a book deliberately tagged
  `delete`, which is refused unless it is inside the directory being triaged,
  is not a symbolic link, and is the kind of thing — file or folder — the book
  was scanned as.
- **Tags survive the conversion.** ffmpeg's mp4 muxer writes only the atoms it
  knows about, so `-map_metadata` quietly loses every custom one — series,
  series-part, ASIN, subtitle, publisher, language, explicit. forge re-applies
  them with mutagen after validation, and writes series part both as
  `series-part` (which Audiobookshelf reads) and `SERIES_SEQUENCE` (which other
  tools read).
- **Tag writes are staged.** Every write copies the file, mutates the copy,
  re-opens it to prove it still parses, then replaces the original. mutagen
  rewrites a whole MP4 container when the tag block outgrows its padding, and a
  failure part-way through leaves an unplayable file.
- **Settle detection.** An unattended run waits for size and mtime to stop
  changing and for a minimum age to pass, so a download still in flight is never
  picked up. `*.tmp.*` names are skipped outright.
- **One run at a time**, via a lock file that records its owner's pid and can
  tell a live instance from debris left by a power cut.
- **Pre-flight disk space check** against the estimated output size.
- **Folder books need unanimity.** A disposition is written to every track; if
  the tracks disagree, the book is conflicted and never processed.
- **Author and Album are never blank.** They are the folders a book is filed
  under, so the metadata editor, an accepted AI proposal and a bulk acceptance
  all refuse to empty them; whitespace counts as empty. `forge undo` and
  shelving are deliberately unaffected: undo restores whatever a field held
  before a change, and that is not this rule's business.
- **AI cannot write a tag.** An inference response produces database rows, and
  only a keystroke of yours turns one into a tag write, through the same
  validation and the same writer as a manual edit. Before it is written, the
  file is re-read and the field must still hold the value the model was shown.
- **Shelving never guesses.** A duplicate is set aside rather than shelved, and
  a library that cannot be reached blocks the book instead of being read as "not
  a duplicate". Within a filesystem the move relinks rather than copying, so
  there is no window in which the book exists only as a partial copy; across
  filesystems it copies, hashes both ends, and only then removes the original.
  Both the move and the tag edits are recorded, so `forge history` can say where
  a book went.

## Development

```
python3 -m unittest discover -s tests -t .
```

Only the standard library is needed to run the tests; audio fixtures are
synthesised with ffmpeg, and MP3 fixtures are built from hand-written frame
headers, since not every ffmpeg build ships an MP3 *encoder*.

### Testing against a real inference server

The AI tests answer from canned responses, because a real model's output is not
deterministic and a test that asked one to clean a title would be testing the
model. There is a separate, opt-in set that checks forge's half of the protocol
against a live endpoint — URL normalisation, authentication, model listing,
structured-output negotiation, and a complete pass from request to accepted tag:

```
FORGE_LIVE_AI=1 python3 -m unittest tests.test_ai_live -v
```

Without `FORGE_LIVE_AI=1` all of it skips, so an ordinary run never needs a
server or a credential. The endpoint comes from a file that is **not** in the
repository and is ignored by git:

```
.env.local.test          # or .env.test.local, or $FORGE_AI_TEST_ENV

FORGE_TEST_AI_BASE_URL = "http://box:8080"
FORGE_TEST_AI_API_KEY  = "…"        # optional
FORGE_TEST_AI_MODEL    = "…"
```

That file is for development only. A real install configures AI from the
settings screen, and its key goes to the credential store — never to a dotfile
beside the source. Each test gets its own temporary directory, its own
`ai.sqlite3` and a synthesised fixture, so nothing real is opened; one of them
greps the whole state directory afterwards to prove the key is not in it.

Both of the live findings worth knowing came out of this: a model whose
reasoning ate a 1024-token output budget, and a model that invented a series for
a book that had none. The first is fixed in forge, the second is refused by it.

```
forge/
  cli.py          subcommands              probe.py     ffprobe → AudioInfo
  config.py       INI loading, validation  ffmpeg.py    subprocess, progress, codecs
  disposition.py  the tag and its meaning  rules.py     the encoding decisions
  scan.py         book discovery           plan.py      source + intent → a plan
  convert.py      the executor             validate.py  output verification
  archive.py      promote, archive, move   paths.py     character rules, collisions
  naming.py       templates, sanitising, every name forge writes
  tags.py         mutagen read/write       audible.py   catalogue lookup
  authors.py      author identities        titles.py    marketing-phrase stripping
  history.py      change log and undo      settle.py    wait for files to stop changing
  control.py      interruption handling    lock.py      single-instance lock
  render.py       terminal output          library.py   Audiobookshelf, read-only
  sorting.py      list orders              errors.py    the exception hierarchy
  shelve.py       into the library         backfill.py  re-file the existing library
  aiclean.py      the cleaning contract    aiclient.py  OpenAI-compatible endpoint
  aistore.py      prompts, evaluations, proposals
  airun.py        the cleaning queue, and committing what you accepted
  secrets.py      where the API key is kept
  tui/            the triage interface
```
