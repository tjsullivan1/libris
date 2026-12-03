# The Shelf moves into the OSK vault, and Libris adopts OSK's vocabulary

**Draft, proposed 2026-12-01, not yet built.** Amends ADR 0005, ADR 0006, ADR 0007, ADR 0009,
ADR 0012, ADR 0023, ADR 0024, ADR 0028 and ADR 0031. Keeps ADR 0002, ADR 0029 and ADR 0030.

The vault Libris writes into is changing. Exocortex is being retired in favour of an Obsidian
Starter Kit v6 vault (OSK), which ships its own `book-notes` type, a folder for it
(`30 Areas/32 Literature notes/32.03 Book notes`), templates, a linter configuration, and a
`Books (Base)` with 17 views. OSK's field names and values differ from the ones ADR 0005 made
canonical.

**The decision is one vocabulary, end to end: OSK's.** The fields Libris models take OSK's names
and values everywhere: in the Book Note, the loader, the replica, the REST API, the MCP schemas
and the extension. A field is called the same thing wherever someone meets it.

One value is translated, and only at the disk: a Rating is a number inside Libris and stars in
the note. Beyond that, the disk has concerns of its own that no surface sees: the tags that make
a note an OSK book, links around names, key order and aliases.

The move is one-way. Once migrated, OSK is the only shape a Book Note has, and the Exocortex
reader lives inside the migration and nowhere else.

The Shelf stays the source of truth (ADR 0002). Libris keeps writing Book Notes; OSK reads them.

## Why rename rather than translate

The first draft of this ADR kept Libris's names inside Libris and translated at the disk, to
avoid touching the surfaces. Measured on 2026-12-01 across `src/libris`, `tests` and
`extension`:

| Field | Mentions in src | Mentions in tests |
|---|---|---|
| `page_count` | 19 in 7 files | 55 in 10 files |
| `genres` | 17 in 7 files | 49 in 10 files |
| `format` | 26 in 6 files | 51 in 11 files |
| `rating` | 27 in 9 files | 66 in 9 files (plus the extension) |

That is the cost of renaming, and it is paid once. The cost of translating is paid forever: two
names for every field, a mapping to maintain, and a question - "what is this field called?" -
with two answers depending on where you stand. That is the second-spelling defect ADR 0028
exists to prevent, built in on purpose.

The rename is cheaper than the table suggests:

- **The replica rebuilds itself.** Sync upserts whole documents whenever a note's content hash
  changes (ADR 0015), and the migration changes every hash. The first sync after migrating
  rewrites all 3,104 documents under the new names. None of the replica's queries filter on a
  renamed field; they use `status`, `isbn`, `google_books_id` and the title and author keys.
- **The extension builds its form from what the daemon sends**, so it follows the API.
- **What must move together** is the hosted server, which turns replica documents back into
  Book Notes. It deploys in the same window as the first sync (see Migration).

Rating is the exception because stars are a display, not a value. A Rating of 4 can be compared,
averaged and filtered ("rated 4 or more"); `★★★★☆` can only be matched. The extension already
treats it as a number.

## The vocabulary

Measured across the 3,104 Book Notes in Exocortex on 2026-12-01.

| Was | Is, everywhere | Notes carrying a value |
|---|---|---|
| `libris_id`, `title`, `authors`, `isbn` | unchanged | all / all / 3,103 / 2,743 |
| `page_count` | `pages` | 2,939 |
| `date_published` | `published_on` | 3,000 |
| `cover_thumbnail` | `cover` | 2,729 |
| `genres` | `categories` | 1,626 |
| `series` | `franchise` | 66 |
| `format` | `consumed_via` | 2,149 |
| `status`, `priority`, `rating` | unchanged names; values below | 3,104 / 886 / 889 |
| `google_books_id`, `referred_by`, `date_added` | unchanged | 1,948 / 933 / 3,099 |
| `date_started`, `date_finished` | unchanged | 6 / 697 |
| `superseded_ids`, `distinct_from` | unchanged, still absent unless set (ADR 0014, #142) | 77 / 2 |
| `tags` | the reader's own tags; see below | |

`CONTEXT.md` follows: Format becomes Consumed Via, Series becomes Franchise.

A test fails if any of the old names appears as a field name in `src/libris` or the extension,
so the rename cannot leave a survivor. The one exemption is the migration's Exocortex reader,
which has to name the old fields to read them; it is a single named boundary inside the
migration, and the guard covers everything else in `migrate.py`.

**`format` is `consumed_via`, not `formats`.** OSK has both. `formats` is the editions owned,
limited to `Hardcover`, `Paperback`, `Ebook`, `Audiobook`, and feeds the ownership and wishlist
views. `consumed_via` is a free list of how the book was read. Libris's field is reading state
(Audiobook is 1,515 of 2,149), and `Physical` is not one of `formats`' values. `formats` is left
to the person.

**`franchise` is the one series a book belongs to.** It is single-valued, as OSK declares it. 73
of the 77 series entries in Exocortex are already links (`[[Firefly]]`,
`[[The Dresden Files]]`). Twelve notes carry two entries: a series and its universe (Riyria), a
crossover between two series (Harry Bosch and Mickey Haller), or a duplicate or junk second
entry (`Prey`, `s`). Their order is inconsistent, so no rule can tell which is the series. Those
twelve are fixed by hand before migrating, and second series go to OSK's `related_media`, which
Libris does not model.

**Names a person may link are unlinked on read and kept on write.** OSK's author picker writes
`[[Frank Herbert (Person)|Frank Herbert]]`, and Exocortex already holds 8 linked authors and 73
linked series entries, and 4 notes link `referred_by` (`[[Reddit]]`). Inside Libris `authors`,
`franchise` and `referred_by` are plain names: the loader
reduces `[[Target|Name]]` and `[[Name]]` to `Name`, so Matching, filenames and every surface see
a name. The renderer compares against the note on disk and keeps a link wherever the name it
stands for has not changed, so a link the person made survives a Libris write. A name Libris sets
itself (on add or enrichment) is written plain, and so is link syntax handed to Libris: the only
links written are ones a person made in Obsidian. One function does this for every such field.

**Tags.** No surface reads `tags`, and only `merge` touches them. Inside Libris, `tags` is the
reader's own tags (`review`, `reread`, about 230 notes). OSK's `zone/areas`,
`zone/areas/literature_notes` and `type/book` are a disk concern: the renderer always writes
them and the loader removes them. OSK identifies a book note by `type/book` or by a `(Book)`
filename suffix, so writing the tag is what makes a Libris note an OSK book. The Exocortex
`Book` tag, spelled four ways, is dropped by the migration, and the `tags: Book` default goes.

**Fields Libris does not model are carried verbatim** (ADR 0005's rule, kept). That includes
OSK's `created`, `updated`, `formats`, `related_media`, `description` and the ownership fields.
Libris writes `created` from `date_added` when a note has none and never touches it afterwards.
`description` stays empty: the blurb stays in the body (below), and a 1 KB blurb at the top of
the Properties panel on 2,400 notes is the problem ADR 0009 removed. No Base view shows it.

The Libris-only fields are declared as properties on OSK's `book-notes` type, so OSK's
Properties panel and `osk-cli validate` know them. Every type agrees with what Libris writes:
`isbn` is text, which keeps the leading zero ADR 0031 protects; the three `date_*` fields are
dates, and every value Exocortex holds is `YYYY-MM-DD` or empty; `published_on` becomes text
(below).

## Values

**Status** is OSK's seven: `To Read`, `To Read Again`, `Reading`, `On Hold`, `Read`,
`Abandoned`, `Reference`. A person can set any of them in Obsidian, and a surface that hid one
would report the book as something it is not. `Not To Read` leaves the vocabulary; the
migration converts the two notes that hold it.

**Priority** is OSK's, as OSK spells it: `10 - Top`, `20 - Very High`, `30 - High`,
`40 - Medium`, `50 - Low`, `60 - Very Low`, and `99 - TBD` for a book never triaged. `99 - TBD`
is a value, not an absence. It is OSK's default, so a note is never without a priority.

**Rating** is `1`-`5` or unset inside Libris and `★☆☆☆☆`-`★★★★★` or empty on disk. This is
the one value translation, and it lives in the loader and renderer. `0` is not a Rating; the
loader refuses it like any other value outside 1-5.

**`Abandoned` stamps `date_finished`** when it is empty, joining `Reading` and `Read` in
`_STATUS_STAMPS` and reported as a Derived Field (ADR 0024). OSK's plugin runs the same three
automations with the same only-if-empty rule, so a status Libris writes arrives with its date and
the automation finds nothing to do.

## Where the disk concerns live

Not in `split_frontmatter`, which returns text. `note_format` gains a pair that every Book Note
read and write goes through:

- `load_book_frontmatter(text) -> dict`: parse, unlink names, remove the type tags, stars to
  number.
- `render_book_frontmatter(data) -> str`: number to stars, add the type tags, keep links, add
  the title to `aliases`, sort keys and lists, dump.

`parse_frontmatter_yaml` and `dump_frontmatter_yaml` stay as the plain YAML layer beneath them.
A test, like the one that forbids a tenth frontmatter split, enforces that nothing outside
`note_format` and the migration calls the plain layer for a Book Note. ADR 0028's one reader is
now the split followed by this loader; ADR 0031's one writer is this renderer.

## The note body

ADR 0009's layout becomes OSK's:

```markdown
# Title

- Author(s): Frank Herbert
- Link:

## Description
> [!abstract]- Description
> The Google Books blurb, still collapsed and still indexed by Omnisearch.

## Quotes
(a live Dataview block, see below)

## Key ideas
The reader's own writing.

## References
-

## Related
-
```

- **`note_format` is the only code that knows this layout.** `render_body` and `split_body`
  live there, and one constant names the reader's section. The two repair paths in
  `markdown.py` that each test `startswith("## Notes")` become one function using it.
- **Libris owns the H1 and the description callout, and nothing else.** Every other section is
  carried byte for byte: Key ideas, Quotes, References, Related, and anything added by the
  person or by an OSK skill (`osk-book-abandoned-review` inserts
  `## Abandoned - postmortem (date)` before References).
- **`## Key ideas` holds the reader's writing**, the role `## Notes` had. The migration moves
  whatever is under `## Notes` there unchanged, including headings of its own (`# Highlights`,
  `# Notes from GetAbstract`, a second `# Title` H1 in at least one note). 216 notes hold
  writing beyond the blurb, measured by removing the H1, the callout and the empty headings;
  ADR 0009 counted 248 by another method. The migration reports its own count.
- **The H1 is the title, not the filename.** OSK's template writes `# <filename>`; Libris
  writes `# Title`. See the linter below.
- **Quotes is a live query, never a serialized one.** OSK's template uses
  `<!-- QueryToSerialize -->`, which the dataview-serializer plugin expands by writing into the
  file. On 3,104 notes that would change every body whenever it ran, and sync detects change by
  content hash (ADR 0015), so the Shelf would never settle. A fenced `dataview` block is
  evaluated when read and never writes. Dataview is installed and enabled in OSK.

  ```dataview
  LIST FROM #type/quote AND [[]] SORT file.name ASC
  ```

## Filenames and aliases

**Filenames stay `Title - Author.md`.** OSK's type names notes `Title (Book).md`, but its
`noteNameSuffixOptional` is true and it recognises a book by the `type/book` tag. The existing
form tells apart books sharing a title, `clean --rename` depends on it, and renaming 3,104 files
would break every link to them.

**Libris writes `aliases` itself, and only ever adds.** OSK turns `yaml-title-alias` off, so
nothing would otherwise make `[[Dune]]` resolve to `Dune - Frank Herbert.md`. On every write
Libris ensures the current `title` is among the aliases and removes nothing. When a title
changes the old one stays, which keeps old links resolving. This replaces ADR 0009's reliance
on the linter.

## OSK's linter

Read from OSK's `.obsidian/plugins/obsidian-linter/data.json`. It runs on save only, never
across the vault. Every rule that is on:

| Rule | What it would do to a Libris note | Answer |
|---|---|---|
| `yaml-key-sort`, alphabetical, no priority keys | Reorder ADR 0031's grouped keys on every save, so a one-field change becomes a large diff and a new content hash | The renderer writes every key alphabetically, including the ones it carries but does not model, compared as the rule compares them: lowercased, then character by character. Tested against a note the linter sorted and saved (#244) |
| `sort-yaml-array-values`, every array | Sort `authors`, changing which author is first and so the filename | `authors` is added to the rule's `ignore-keys` in OSK. Every other list (tags, categories, consumed_via, aliases) the renderer writes sorted, in the rule's order: lowercased and compared with `localeCompare`, which is ICU, ties broken on the text as written, quotes included. Python has no ICU, so Libris carries ICU's character order in a table generated from Node (#244) |
| `yaml-title`, `first-h1-or-filename-if-h1-missing` | Put the filename, author and all, into `title` if the first H1 were not the title (ADR 0012's bug) | Libris keeps `# Title` as the first heading of every body; the migration checks it. ADR 0012's decision stands for a new reason: the rule is on, but it reads the H1 Libris wrote. It also quotes a title holding `'` (`"Ender's Game"`), and update-time unquotes it two minutes later, which is how Libris writes it. That flip is OSK's own |
| `add-blank-line-after-yaml` | Change every note whose body starts on the line after `---` | The renderer writes the blank line |
| `format-tags-in-yaml` | Strip a leading `#` from tags | Nothing to do |

There is no `yaml-timestamp`. The update-time plugin, though, rewrites the frontmatter through
Obsidian's own writer 120 seconds after an edit: it adds `updated`, and writes every list as a
block list. Libris writes what that writer writes. A note Libris created, saved in OSK, came
back from the linter and update-time the same apart from those two, and that saved note reads
and writes back through Libris byte for byte (#244). `foldersToIgnore`'s empty string ignores
nothing: the test save in `32.03 Book notes` was linted.

## Changes to OSK itself

Made by hand before migrating, and checked by the migration where it can:

- Linter: `authors` in `sort-yaml-array-values`' `ignore-keys`.
- Linter: the alias and tag array styles are multi-line, as every other list is. Left at
  one-line, the linter writes `tags: [a, b]` on save and update-time rewrites it as a block
  list two minutes later, so each edit changed the note twice. Done on 2026-12-02 (#244).
- `book-notes` type: `published_on` becomes `text`, not `date`. Measured: 2,237 values are
  `YYYY-MM-DD`, 689 a bare year, 71 `YYYY-MM`, and three are `19??`, `198?` and `1999*`.
  Obsidian's date type would show 763 of them as invalid. Padding `2005` to `2005-01-01` would
  invent precision (ADR 0029, ADR 0030). ISO-shaped text sorts correctly as text.
- `Books (Base)` replaces `Reading List.base`. Add `date_added` and `consumed_via` to its
  "All (Table)" view. Its Fiction view's `categories.contains("Fiction")` matches 309 notes as it
  is; no note carries `Non-fiction` (Google Books has no such category), so the Non-fiction view
  becomes "has categories and none is `Fiction`". Libris does not derive a category: grouping
  is a judgement the view can show and the person can edit.
- The folder note `32.03 Book notes.md` holds `<!-- QueryToSerialize: LIST FROM #type/book -->`,
  which would write 3,104 links into it. It becomes an embedded `Books (Base)` view.
- Notes enter the Library through Libris (`add`, the extension, MCP). OSK's `TPL Book Note`
  templates are archived, and so is the `osk-library-import` skill, which would create notes
  with no Libris ID.

Other OSK skills (`osk-reading`, `osk-book-abandoned-review`) edit Book Notes the way a person
does, through Obsidian. That is not a second writer in ADR 0031's sense, which is about every
Libris rewrite passing through one function. Sync picks their changes up like any other edit.

## Migration

A new `libris migrate osk` command in `migrate.py`, built on `_read_shelf` (ADR 0028) so a
damaged note is reported rather than skipped. The earlier migrations in `migrate.py`
(`plan_note_migration`, ADR 0009's body rewrite, and `plan_note_format_migration`) are deleted
in the same change: they were written for Exocortex, and against OSK one of them would rewrite
bodies back to `## Notes`. So is the ISBN repair (#116), whose work was done: planned against
the Shelf on 2026-12-02, it would have changed no note. `libris migrate` is now a group whose one
command is `osk`.

The command:

1. Refuses unless `--from` and `--to` are both given and `--to` is inside a vault with an
   `.obsidian` folder.
2. Reads each note the Exocortex way and writes it the OSK way to the new folder, keeping the
   filename. Never deletes the source.
3. Refuses a note whose series holds more than one entry, and lists it. These are fixed by hand
   first.
4. Applies the clean-ups, each counted and reported, never silent:
   - `rating: 0` is cleared: 266 notes, 197 of them To Read and 67 of the 68 Read ones added
     in one April 2026 import. Zero meant unrated, not zero stars.
   - `Not To Read` becomes `Abandoned` (*The Goldfinch*, *The Motivation Hacker*). No
     `date_finished` is invented.
   - `Low`, `Medium` and `High` become `50 - Low`, `40 - Medium` and `30 - High` (886 notes),
     and an unset priority becomes `99 - TBD`.
   - `[[null]]` authors are removed (3). A note left with no author is reported, not guessed at.
   - `rating: "2"` (one note, a quoted string) is read as 2.
   - Every spelling of the old `Book` tag is dropped (`Book`, `book`, `[Book]`, as a list item).
   - A series held as a one-item list (33 notes) becomes a single `franchise` value.

   Links around names are not a clean-up: the comparison in step 6 reads `authors` and
   `franchise` unlinked on both sides, as the OSK loader does.
5. Dry run by default. Prints: notes moved, notes whose writing moved into Key ideas, values
   mapped per field, each clean-up, the three unparseable dates carried as text, notes refused
   and why.
6. Round-trip check before writing anything: reads each converted note back with the OSK loader
   and compares every modelled field to the source, under its new name and *after* the
   clean-ups. Any other difference stops the run.
7. Is idempotent: run again over converted notes, it changes nothing.

The order around it:

1. Fix the twelve two-series notes in Exocortex.
2. Run `libris sync` against Exocortex, so the intent queue is empty and the ticked lines in
   `Libris sync.md` are processed. A pending intent names its fields under the old names, so the
   queue must be empty before the rename ships. Settled intents are history.
3. Disable the `Libris sync` scheduled task. A run between migrating and switching would apply
   intents to the Exocortex copy, where OSK never sees them.
4. Make the OSK changes above.
5. Dry run against a copy of the vault, then against the real one, and read the report.
6. Migrate, and run it again to confirm nothing changes.
7. Point `book_vault` at the OSK folder, and refresh the installed tool with
   `uv tool install ".[sync]" --force --no-cache`. The scheduled task runs the installed copy,
   not the working tree. `Libris sync.md` needs no moving: it lives beside the Shelf and is
   rebuilt there.
8. Deploy the hosted server, then run `libris sync` by hand. Every content hash changes, so
   expect about 3,104 upserts, each document under the new names. Between the deploy and the
   end of the sync the hosted server reads old documents with new code; for one user, that
   window is accepted rather than engineered away.
9. Check the hosted MCP and the extension against a few books.
10. Re-enable the scheduled task.

## What changes for a client

The MCP schemas (ADR 0007, ADR 0023), the REST API and the extension use the new field names,
the seven Statuses and OSK's Priorities. The replica's documents carry the new names (ADR 0006).
This is a breaking change to `/api/v1`, shipped as a `feat:` and a minor version across
`pyproject.toml` and the extension's manifest, package and lock files, so the extension and
daemon that understand each other share one number.

## What does not change

- Identity: `libris_id`, minting, merging and forwarding (ADR 0001, ADR 0011, ADR 0014).
- The single reader and single writer (ADR 0028, ADR 0031).
- Fields Libris does not model are carried verbatim (ADR 0005).
- Dates are text (ADR 0030).
- Rating is a number to everything but the note.
