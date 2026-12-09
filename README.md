# Libris

A simple CLI tool to track your reading list in Obsidian. The name comes from the Latin expression "Ex Libris" (from the books of). 

## Features
- Search books using the Google Books API.
- Add books to your Obsidian vault with a pre-defined schema (Frontmatter).
- Track reading status (To Read, To Read Again, Reading, On Hold, Read, Abandoned, Reference).
- Enrich existing book notes with data from Google Books.
- Interactive search and selection.
- Clip books from a book page with the [browser extension](#browser-extension).
- Search and update your Library [from an assistant](#talking-to-libris-from-an-agent) over MCP.
- Push the Shelf to a [remote Library](#14-push-the-shelf-to-the-remote-library) in Azure for the hosted server.
- Ask Claude or Gemini about your Library through the [hosted server](#15-ask-claude-or-gemini-about-the-library).

## Installation
Ensure you have `uv` installed.
```bash
uv build
uv run libris --help
```

## Usage

### 1. Configure Libris
Set the directory where your book notes will be stored, your Obsidian vault root, and optionally a Google Books API key.

```bash
# Set the folder where book notes are stored
libris config --vault ~/Documents/ObsidianVault/Books

# Set the Obsidian vault root (used for wikilink updates when renaming files)
libris config --obsidian-vault ~/Documents/ObsidianVault

# Set a Google Books API key (optional; increases rate limits)
libris config --api-key YOUR_KEY

# Show current configuration
libris config
```

### 2. Search for Books
Search the Google Books catalog without adding anything to your vault. You can search by a general query, or narrow results by author, title, or ISBN:
```bash
# General search
libris search "The Great Gatsby"

# Search by author
libris search --author "Frank Herbert"

# Search by title
libris search --title "Dune"

# Search by ISBN
libris search --isbn 9780441013593
```

### 3. Add a Book
```bash
libris add "The Great Gatsby"
```
Follow the interactive prompt to select the correct book.

### 4. Update Reading Status
```bash
libris status
```
Start typing to narrow the list — it matches anywhere in the filename, not just the start — then choose one of **To Read**, **To Read Again**, **Reading**, **On Hold**, **Read**, **Abandoned**, **Reference**.

Name the book and the status and it asks nothing, which is what lets a script or a shortcut reach it:

```bash
# By filename
libris status "Dune - Frank Herbert.md" --set Read

# By Libris ID, which survives a rename and a merge
libris status --id 01M0WQEHRZ6KZK0D3BM7C2YXEM --set Reading
```

A status the Library does not define is refused before the Shelf is read, so a typo costs nothing. Naming a book both ways at once is refused rather than resolved: the two can name different books, and Libris will not guess which you meant.

Marking a book **Reading** stamps `date_started`, and **Read** stamps `date_finished`, but only when the field is empty: re-marking a book you have already dated leaves your date alone. Anything Libris fills in for you is printed, so you can correct it while you still remember that you actually started it last Tuesday.

### 5. List Books
```bash
libris list
```

### 6. Enrich a Book Note
Fill in missing frontmatter fields for an existing book note using Google Books data.
```bash
# Select a book interactively
libris enrich

# Enrich a specific file
libris enrich "The Great Gatsby.md"
```

### 7. Clean Up Book Notes
Standardize frontmatter and optionally rename files to the canonical `Title - Author.md` format:
```bash
# Clean all book frontmatter (title casing, missing fields, etc.)
libris cleanup

# Also rename files to match Title - Author.md pattern (updates wikilinks)
libris cleanup --rename

# Automatically enrich books with missing title/author from Google Books
libris cleanup --rename --auto-enrich

# Stop after N files that needed action
libris cleanup --limit 10

# Clean a single book interactively
libris clean
libris clean --rename
```

### 8. Find Duplicate Books
Scan your vault for duplicate book notes matched by title, ISBN, or Google Books ID.
```bash
libris duplicates

# A pair it offers that is really two books - a companion volume, say.
# Recorded on both notes, so it is not offered again.
libris distinct "Unreasonable Hospitality - Will Guidara.md" "Unreasonable Hospitality The Field Guide - Will Guidara.md"
```

### 9. Merge Duplicates
Merge duplicate book notes, combining metadata from both files into one.
```bash
# Interactive merge — review each duplicate group
libris merge

# Auto-merge when ISBN + Google ID match and no conflicts exist
libris merge --auto
```

### 10. Auto-Enrich All Books
Batch-enrich every book in your vault by filling missing frontmatter fields from Google Books. Automatically applies when there is a single result, or when all confident matches share the same title (e.g., different editions).
```bash
# Enrich all books (auto-match only)
libris autoenrich

# Prompt for selection when multiple ambiguous matches are found
libris autoenrich --interactive

# Preview what would be enriched without making changes
libris autoenrich --dry-run

# Stop after N files that needed action
libris autoenrich --limit 10
```

### 11. Import Books
Import books from external sources (e.g., Audible JSON export) into your vault. By default runs in dry-run mode showing what would happen.
```bash
# Dry-run: preview what would be imported
libris import library.json

# Actually create/update notes
libris import library.json --apply

# Specify format explicitly
libris import library.json --format audible-json

# Limit to first N entries
libris import library.json --apply --limit 50
```

Currently supported import formats:
- `audible-json` — Audible library JSON export (auto-detected for `.json` files)

### 12. Check the Shelf for damage
Report notes that need a person to decide something. Reads and reports — nothing is written, and nothing is asked of the network.

```bash
# Summarise what is damaged
libris doctor

# Show every damaged string, in context
libris doctor --verbose
```

Three checks so far, each ending in a judgement Libris will not make for you.

**Contested identities** — two Book Notes claiming one Libris ID. `find_by_libris_id` returns whichever the scan reaches first, so an Intent naming that id can apply to a different book on a different run. Merging is right when the notes are one book and re-minting one id is right when they are not, and the identity alone does not say which — so `doctor` reports what the ISBNs say — the same one, different ones, or nothing at all when a note names none — and leaves the call to you.

**Lost characters**: a note carrying `�` where an accented letter used to be. The letter itself is gone from the file, so `doctor` says which notes are affected and what identifies them — it never guesses at the correct spelling, because there is no way to tell `S�ren` from Søren, Sören or Suren without asking the API or a reader.

Notes whose *filename* carries the damage are counted separately: renaming a note rewrites the wikilinks pointing at it, so `repair` does it only when you ask with `--rename`.

**Not UTF-8**: a note saved in another encoding, such as Latin-1. Unlike a lost character, its letters are still in the file, but nothing else in Libris can read it: search passes over it and `libris status` refuses it. `doctor` lists these notes on their own, separate from lost characters, since their fix is saving the file as UTF-8 rather than looking up a spelling. The file doesn't record which encoding it was written in, so `doctor` doesn't guess. A note like this still counts toward a contested identity, because its Libris ID survives the decode.

### 13. Put back a lost character

`doctor` finds the damage; `repair` puts the letters back. It shows each damaged string and takes the correction from you, one string at a time.

```bash
libris repair

# Try it on a handful first
libris repair --limit 5
```

```
41 note(s) have lost a character; 41 have damage outside the filename, which is what this repairs.

Chinese Poems - Po Ch�-i.md
  the volume says nothing that fits; the spelling has to come from you.
  authors: Po Ch�-i
    corrected (empty to leave it): Po Chü-i

Ch'an and Zen Teaching - Lu K'uan Y�, ed..md
  authors: Lu K'uan Y�, ed.
    the volume says: Lu K'uan Yü, ed.
    corrected (empty to leave it): Lu K'uan Yü, ed.
```

**You supply the letter, because almost nothing else can.** Measured against this Shelf: of 57 damaged strings, the volumes Google Books returns account for **three**. The rest are beyond it — the vault's author values carry life dates the API never states (`S�ren Kierkegaard (1813-1855)`), some volumes name a different author entirely (`Po Ch�-i` resolves to `Anonymous`), four volumes serve text carrying the replacement character themselves, and three notes carry `_not_found_in_google_books_api` where an id should be. Where a volume does fit, its spelling is offered as the default, so accepting it is one keystroke.

An empty answer leaves that string alone. An answer that still carries a `�` - easy to do with a name like `Benito P�rez Gald�s`, where fixing one letter leaves the other - is not written back: `repair` says the answer still has a lost character, shows where, and asks again with your answer filled in, so you only fix what was missed.

Frontmatter and body are written together in one pass, because a damaged title and the `# Title` heading rendered from it are the same damage in two places.

Filenames are left alone unless you ask for them. `libris repair --rename` gives each note the name its frontmatter says it should have, and points the wikilinks at the new name.

```bash
libris repair --rename
```

```
38 have damage in the filename. Renaming rewrites the wikilinks pointing at a note, so each is shown before it is asked:

Jane Eyre - Charlotte Bront�.md
  -> Jane Eyre - Charlotte Bronte.md
  rename it? Yes
  Renamed to Jane Eyre - Charlotte Bronte.md

Renamed 1 note(s); left 0 alone.
```

The name comes from the frontmatter rather than from another question, so the file ends up saying exactly what the note says. Two things follow from that, and both are why it asks per note rather than sweeping: where a filename carries more than its note does - an author's dates, a pen name, an alternative spelling - that text is not carried across; and a note whose frontmatter is still damaged is refused, because the name it would be given would carry the lost character too.

### 14. Push the Shelf to the remote Library

`libris sync` copies every Book Note to the remote Library in Azure Cosmos DB, which the hosted Libris server reads from. The Shelf stays the source of truth: the remote changes only when you sync. Deploying the remote Library itself is covered in [infra/README.md](infra/README.md).

```bash
uv tool install 'libris[sync]'     # anywhere else; in this repo, uv sync --all-extras
az login                            # sync signs in as you; no key is involved
libris config --cosmos-endpoint https://<account>.documents.azure.com
libris sync
```

Each sync first applies any books added from the hosted server (section 15), then pushes only the notes that changed since the last one, renames included, and deletes the remote copy of any note that has left the Shelf. What was pushed is recorded in `sync-state.json` beside `config.yaml`. If you delete it, the next sync pushes everything and rebuilds it.

Sync refuses to push anything while two notes share a Libris ID, and names them, because the remote would keep only one. A note it cannot push - one with no Libris ID, say, which `libris cleanup` gives - is named, and the command exits non-zero while every other note still goes up.

Sync also stops, writing nothing, if the Shelf scans empty or more than a tenth of it (and more than 20 notes) has gone since the last sync. That is what an unmounted drive or a half-finished Obsidian Sync looks like. If you really did remove them, run `libris sync --allow-deletions`. While any note can't be read, or any file's frontmatter won't parse, no deletions are made, because that note might be one of them. Sync names the file so you can fix it.

To keep the remote current without thinking about it, register a scheduled task on Windows:

```powershell
.\contrib\Register-LibrisSync.ps1               # every 6 hours; -Hours changes it
.\contrib\Register-LibrisSync.ps1 -Remove
```

It runs the installed `librisw` (the console-less build of `libris`, so no window flashes up and the task reports sync's real exit code) while you're logged on and waits for the first run to finish so it can show how it went. Each run appends what it said, and its exit code, to `%LOCALAPPDATA%\libris\sync.log`. The task only runs while you're logged on because sync signs in with your `az login`, which Windows can only unlock for your own logon. Refresh the installed `libris` after an upgrade (`uv tool install 'libris[sync]' --force`), or the task keeps running the old one. Keep `[sync]` in that command: a reinstall keeps only the extras it names, and one without it leaves every later run failing with "The sync extra is not installed". If the same install serves other parts of Libris, name them all, as in `'libris[sync,server]'`.

### 15. Ask Claude or Gemini about the Library

The hosted Libris server lets Claude and Gemini answer from the remote Library: "have I read Mistborn?", "what am I reading?", or "look up Piranesi". It answers from what the last `libris sync` pushed, so sync first. Adding a book from here is queued rather than written: the assistant says the book was queued, and the next `libris sync` adds it to the Shelf and pushes it, so it can be found remotely after that sync. If the Shelf already holds the book by then, sync adds no second note and sets whatever the queued add named, such as its status, on the one it holds. Changing a book is queued the same way, and changes only the fields the assistant named: "I finished Oathbringer" marks it Read and dates it the day you said so, and leaves everything else on the note alone. If the Shelf no longer holds that book when sync runs - deleted, say - or a value is one the Library no longer accepts, sync rejects the change, names it in its output and writes nothing; a book merged into another since is followed to the note it was merged into.

Because sync usually runs unattended, it also keeps a note called `Libris sync.md` in the folder that holds your Book Notes folder (beside the Shelf, not in it, so it is never taken for a book). Obsidian Sync carries it to your phone. Each rejected change is a task there, naming the book, what was asked for, where it came from and why it was rejected. Sync never retries a rejection: if you still want the change, make it on the Book Note yourself, then tick the task, and the next sync stops listing it. Changes that are only waiting for the Shelf - a locked note, frontmatter that won't parse - are listed too, without a box, and leave the note once they apply. When nothing is outstanding, the note says so. Sync only replaces a `Libris sync.md` it wrote itself, so a note of your own with that name is left alone. It writes no note at all if your Book Notes sit at the root of the Vault, because beside them would be outside the Vault: keep them in a folder. Either way the push still runs, and sync says why and exits non-zero.

Get the server's URL from `terraform -chdir=infra output -raw mcp_url`, then add it as a custom connector:

- **Claude**: **Customize → Connectors → Add custom connector** on Free, Pro or Max. On Team or Enterprise, an Owner adds it under **Organization settings → Connectors**. When asked about the OAuth client, choose **Register automatically**, and leave the client ID and secret empty.
- **Gemini**: **Settings → Personal Intelligence → Connected Apps → + Custom** at gemini.google.com, with the same URL. It registers itself, so there is no client ID or secret to enter. It needs a personal Google account in the US.

Either one sends you to sign in with Google, and only the account the server was deployed for gets in. Connect while the server is awake (open its `/healthz` first): it sleeps when idle, takes about 30 seconds to wake, and Claude gives up on a connection after 10. Deploying the server, and finding that account's ID, is covered in [infra/README.md](infra/README.md#first-deployment). After the first deployment, every merge to `main` redeploys it.

### 16. Move the Shelf into an OSK vault

A one-time move of every Book Note from the Exocortex shape into an Obsidian Starter Kit vault's (ADR 0038). It writes a converted copy of each note into a new folder, keeping its filename, and never touches the old one.

```bash
libris migrate osk --from "path/to/Book List" --to "path/to/OSK/30 Areas/32 Literature notes/32.03 Book notes"
```

That is a dry run: it writes nothing, and reports how many notes it would write, how many fields it renames, every clean-up it would make (a `0` rating cleared, `Low` becoming `50 - Low`, the old `Book` tag dropped, and the rest), and every note it refuses and why. A note naming two series is refused; fix it by hand and run again. Add `--apply` to write. Before writing anything it reads each converted note back and compares it with the original, and any difference stops the run with nothing written. Running it again changes nothing, and a note already in `--to` that differs from the conversion - edited since, say - is left alone and named.

## Browser extension

Clip the book on an Amazon or Goodreads page straight into your Library. The extension talks to a
small daemon on your own machine, so the duplicate check runs against the live vault and a book
you add is a file that exists by the time the popup says so.

### 1. Install the daemon

The web stack is optional, so it ships as an extra:

```bash
uv sync --extra server            # in this repo
uv tool install 'libris[server]'  # anywhere else
```

Then start it and take note of the token:

```bash
libris serve
libris serve --show-token
```

It binds `127.0.0.1` only, and refuses any other interface unless you pass `--allow-remote`. A
bearer token is the only thing guarding your vault, so that refusal is deliberate.

### 2. Load the extension

1. Open `edge://extensions` (or `chrome://extensions`)
2. Turn on **Developer mode**
3. **Load unpacked**, and choose the `extension/` directory

There is no build step. The extension is plain JavaScript with no dependencies, so what you load
is what is in the repository.

### 3. Connect it

Open the extension's options page, paste the token from `libris serve --show-token`, and press
**Save and test**. The default server URL is `http://127.0.0.1:8787`.

If you change the URL — a different port, or a remote Libris later — the browser will ask for
permission for that address the first time. That prompt is expected: the extension ships with
permission for the default daemon only, and asks for anything else when you point it there.

### Using it

Open a book page and click the Libris icon. The extension reads the page, asks Google Books, and
shows you the matches. Pick one, set the status, how you read it and the rating, and add it.

- **Amazon** and **Goodreads** have scrapers that read identifiers directly.
- **Anywhere else** falls back to Open Graph and JSON-LD metadata, so most bookshop sites work.
- If a book is already in your vault, you are told before you fill anything in, and nothing is
  overwritten.
- If your vault holds something with a similar title, it is shown to you rather than guessed at.
  Confirming that it is the same book skips the write; nothing is merged.
- If Google Books finds nothing, you can correct the title and search again, or add the book
  unenriched and let `libris autoenrich` fill it in later.

The extension only reads a page when you click its icon. It holds no permission for Amazon,
Goodreads, or anywhere else, which is also why it cannot tell you a page is a book page before
you click.

### Keeping the daemon running

The extension needs the daemon up. On Windows, register it to start at logon:

```powershell
.\contrib\Register-LibrisDaemon.ps1
```

That creates a scheduled task, starts it, checks that the daemon actually answers, and prints
the token. `-Remove` undoes it, and `-Port` matches a non-default port.

On macOS a `launchd` user agent in `~/Library/LaunchAgents` does the same job, and on Linux a
user-level `systemd` unit with `WantedBy=default.target`. Both need the absolute path to
`libris` and the argument `serve`. Files for them are deliberately not shipped: nobody here can
run them, and an untested plist that is subtly wrong is worse than a paragraph telling you what
it needs to contain.

### Troubleshooting

The popup names the problem rather than reporting a generic failure:

| What you see | What it means |
| --- | --- |
| Grant access to … on the options page | The server URL is not one the browser has let the extension reach. Press **Save and test** in options and accept the prompt. |
| Libris isn't answering | The daemon is not running, or the URL points somewhere else. Start it with `libris serve`. |
| No Shelf is configured | The daemon is up but has no vault. Run `libris config --vault <path>`. |
| That token doesn't match | The daemon is up and reachable, but the token is stale. Run `libris serve --show-token` and paste it again. |
| Google Books couldn't be reached | The lookup failed upstream. Nothing was written; try again. |
| This doesn't look like a book page | The page yielded no title and no identifier. This is not a lookup failure — you are probably not on a book's page. |

## Talking to Libris from an agent

Libris ships an MCP server, so an assistant can search your Library and move books through the
reading cycle by talking to it. "What am I reading?", "add the new Sanderson", "I finished
Oathbringer, four stars" — all of that, without you opening Obsidian.

It reaches a book's catalogue fields only. It cannot read or write the notes you have written
about a book: those stay in Obsidian, by design.

### 1. Install it

The MCP stack is optional, so it ships as an extra:

```bash
uv sync --extra mcp            # in this repo
uv tool install 'libris[mcp]'  # anywhere else
```

You need a Shelf configured, the same one the CLI uses:

```bash
libris config --vault "/path/to/your/Book List"
```

### 2. Register it with your client

The server speaks over stdio, so the client starts it for you — you never run `libris mcp`
yourself. In Claude Code:

```bash
claude mcp add libris -- uv run --directory /path/to/libris libris mcp
```

Or, in an `mcp.json` (Claude Desktop, VS Code, and most other clients):

```json
{
  "mcpServers": {
    "libris": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/libris", "libris", "mcp"]
    }
  }
}
```

**Use the `uv run --directory` form while developing.** `libris` on your PATH is a `uv tool`
snapshot that goes stale silently, and a server registered once and started daily is where a
stale snapshot hides longest. If you would rather register the installed command, run
`uv tool install 'libris[mcp]' --force` after every change and use `libris` with no arguments
before `mcp`. That install keeps only the extras it names, so if the scheduled sync runs the
same command, name both: `'libris[mcp,sync]'`.

### The tools

| Tool | What it does |
| --- | --- |
| `search_library` | Finds books you already have. Takes words that identify a book, an optional status, and a limit. Omit the query to list by status alone. |
| `find_book` | Looks a book up in Google Books, to add it. This searches the outside world, not your Library. |
| `add_book` | Adds a book by the Google Books id `find_book` returned, with its status, priority, rating, how it was read (`consumed_via`), dates, who recommended it (`referred_by`) and tags. Through the hosted server an add is queued until sync, so a rating or referral goes here rather than in a later `update_book`. |
| `update_book` | Sets a book's status, priority, rating, how it was read (`consumed_via`), dates or who recommended it (`referred_by`), and adds or removes tags by name (`add_tags`, `remove_tags`). Tags are never set whole, so a tag you added in Obsidian stays unless a call names it. |

There is deliberately no tool that reads a note's body, and none that writes one.

### What to expect

**The first call is slow.** Libris parses your whole Shelf on the first question and keeps it
after that — about 16 seconds against a 3,000-note vault, then about 60 milliseconds for
everything afterwards. Connecting is quick; it is the first *question* that pauses. See
[#94](https://github.com/tjsullivan1/libris/issues/94).

**Search hands back everything plausible rather than picking.** Ask about a book you do not own
and you may get a handful of loosely related titles rather than nothing, because a search that
guesses confidently and guesses wrong is the failure mode Libris refuses. Read the titles.

**Adding stops when you might already have the book.** If your Library holds something with a
similar title by the same author, nothing is written — you are shown the near matches and asked.
Say it is a different book and it goes ahead. This is stricter than the browser extension on
purpose: there, a person is already looking at the near matches when they press the button.

A book Google Books lists with no author cannot be checked, because comparing its title against
every author on your Shelf is mostly noise. It is written, and the answer says the check did not
run, so the assistant can tell you rather than implying nothing resembled it.

**Marking a book Read dates it today**, unless you say otherwise, and the answer tells you it
did. If you finished it last Tuesday, say so and it will be corrected — but only while you are
still in the conversation, because a stamped date is indistinguishable from a stated one
afterwards.

Adding a book you have already finished works the same way: say when, and the date goes in with
the add. Otherwise it is dated the day you asked. Through the hosted server that is the day you
asked, not the day `libris sync` applied it, and an add that turns out to be a book you already
have keeps whatever date that note carries.

**Nothing can be cleared.** Fields can be set but not emptied, so "drop the priority on that
one" has no answer yet. Refusing was the safer way to be wrong: an assistant that sends an empty
value for "leave this alone" would otherwise erase a field nobody mentioned.

### Troubleshooting

| What you see | What it means |
| --- | --- |
| No Shelf is configured | The server is running but has no vault. Run `libris config --vault <path>`. |
| Google Books has no volume '…' | The id was not one `find_book` returned. Ask it again rather than composing an id. |
| Google Books could not be reached | The lookup failed upstream, and nothing was written. It also answers this for a badly-shaped id, because that is what the API returns. |
| The mcp extra is not installed | `uv sync --extra mcp`, or `uv tool install 'libris[mcp]'` outside this repo. |
| The server never connects | Check the command runs on its own: `uv run --directory /path/to/libris libris mcp` should sit there waiting for input rather than exiting. |

## Schema

A Book Note is a Markdown file whose frontmatter carries nineteen modelled fields, in four
groups. The groups are not decoration — they are how `note_format.py` orders them, so a note
written today and a note migrated from 2019 come out the same (ADR 0005).

### Identity

| Field | |
| --- | --- |
| `libris_id` | What identifies this note, and the only thing that does. A ULID, minted from `date_added` so the Shelf sorts in the order it was acquired. It survives a rename and a merge — a note merged away leaves its id on the survivor's `superseded_ids`, so a reference to it still resolves (ADR 0001, ADR 0014). |
| `title` | The book's title. Libris owns this field; enrichment may fill it, a reader may correct it. |
| `authors` | Always a **list**, even for one author. Some notes write an author as a wikilink to their own note, which is preserved — unwrapping it would delete an edge in the graph. |

### Bibliographic

Filled from Google Books, and describing the edition rather than the reading.

| Field | |
| --- | --- |
| `isbn` | Text, not a number, however it is written. `978-1440629570`, `161145736X` and an unquoted `9781643665504` are all read as the same kind of thing. |
| `pages` | |
| `published_on` | |
| `google_books_id` | The volume this note was enriched from. |
| `cover` | |
| `categories` | A **list**, or a bare string for a single category — 187 notes on this Shelf are written that way. |
| `franchise` | The one series the book belongs to. |

### Reading

The reader's own fields. A merge stops and asks about these, and takes the keeper's value
silently for everything else — two different ratings means somebody rated the same book twice,
and only they can say which stands (ADR 0018).

| Field | |
| --- | --- |
| `status` | One of **To Read**, **To Read Again**, **Reading**, **On Hold**, **Read**, **Abandoned**, **Reference**: OSK's (ADR 0038). Reading stamps `date_started`; Read and Abandoned stamp `date_finished`. |
| `priority` | One of **10 - Top**, **20 - Very High**, **30 - High**, **40 - Medium**, **50 - Low**, **60 - Very Low**, **99 - TBD**. A new book is **99 - TBD**: untriaged, a value rather than an absence. |
| `rating` | |
| `consumed_via` | How the book was read: a **list**, each one of **Physical**, **Ebook**, **Audiobook** (ADR 0017, ADR 0038). |
| `tags` | A **list**. A bare string reads as its comma-separated tags. Every note also carries OSK's type tags, which Libris writes itself and never reports. The MCP tools add and remove tags by name rather than setting them whole. |
| `referred_by` | Who suggested it. |

### Dates

| Field | |
| --- | --- |
| `date_added` | Also the source of the `libris_id` timestamp. |
| `date_started` | Filled when a book becomes **Reading**, or is added as Reading, if it is empty. |
| `date_finished` | Filled when a book becomes **Read**, or is added as Read, if it is empty. |

Both are only ever filled when empty, so re-marking a dated book leaves the original date
alone. A re-read is not something the Library models. Both are written `YYYY-MM-DD`, and any
other shape is refused rather than written as given. `libris import` stamps neither: a whole
library imported as Read on one day would all claim to have been finished that day.

### Not modelled, but written

`superseded_ids` appears only on a note that has absorbed another in a merge. It is
deliberately outside the nineteen: adding it to the canonical shape would write
`superseded_ids: null` into every note on the Shelf to say nothing.

`distinct_from` appears only on a note someone has recorded as a different book from another,
with `libris distinct`. It holds the other note's Libris ID, and it's written on both notes, so
`libris duplicates` stops offering the pair (ADR 0034). It stays outside the nineteen for the
same reason.

Fields Libris does not model — ones a plugin added, `aliases` and the like — are preserved
untouched by every write path.

> This list is checked against `note_format.MODELLED_FIELDS` by a test, because the previous
> version of it was retyped by hand and drifted: it named `author`, `published_date` and
> `thumbnail`, none of which exist, and omitted seven that do. Those three names were not
> only wrong here — the same names in the code made every auto-enrich query title-only, and
> reported 152 notes as unenriched when 5 were.
