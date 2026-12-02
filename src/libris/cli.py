import contextlib
import ipaddress
import json
import re
import sys
import time
import traceback
from pathlib import Path

import typer

from . import installed_version
from .api import GoogleBooksClient
from .config import (
    COSMOS_ENDPOINT_KEY,
    VaultNotConfigured,
    ensure_server_token,
    get_cosmos_endpoint,
    get_obsidian_vault_root,
    get_vault_path,
    is_vault_configured,
    set_book_vault_path,
    set_config,
)
from .cosmos_store import (
    BOOKS,
    WORD_COUNTS,
    Container,
    CountsNotRebuilt,
    DeletionsRefused,
    PushReport,
    SyncInProgress,
    SyncRefused,
    connect_container,
    push_shelf,
    shelf_looks_missing,
)
from .importer import SUPPORTED_FORMATS, run_import
from .intents import INTENTS, IntentReport, apply_pending
from .markdown import (
    EXCLUDED_GOOGLE_BOOKS_IDS,
    BookNote,
    FrontmatterUnreadable,
    NoteChanged,
    NoteNameTaken,
    NoteWriteFailed,
    RenameResult,
    ensure_frontmatter_fields,
    find_duplicate_candidates,
    find_duplicates,
    find_settled_candidates,
    list_books,
    note_fingerprint,
    read_frontmatter,
    read_note_with_fingerprint,
    read_shelf_notes,
    rename_book_file,
    rewrite_note,
    split_frontmatter,
    update_frontmatter_from_book,
    verify_note_unchanged,
)
from .matching import (
    best_match,
    build_search_query,
    metadata_score,
    normalize_for_match,
    titles_match,
)
from .merge import (
    check_auto_merge,
    delete_secondary_file,
    get_primary_book,
    merge_two_books,
    write_merged_book,
)
from .migrate import (
    apply_migration,
    plan_format_migration,
    plan_isbn_migration,
    plan_migration,
)
from .note_format import (
    MODELLED_FIELDS,
    STATUS_VALUES,
    InvalidFieldValue,
    escape_template_syntax,
    load_book_frontmatter,
    normalize_field_value,
    render_book_note,
    validate_field_value,
)
from .service import (
    LOST_CHARACTER,
    BookNotFound,
    EncodingDamage,
    EncodingRepair,
    FieldRepair,
    IdCollision,
    IsbnAgreement,
    NotTwoNotes,
    Outcome,
    ShelfExport,
    ShelfUnreadable,
    accept_correction,
    add_book,
    apply_decisions,
    apply_encoding_repair,
    could_not_access,
    csv_view,
    export_notes,
    failed_note_name,
    inspect_shelf,
    propose_encoding_repair,
    record_two_books,
    update_book,
    update_note,
)

# Windows consoles and redirected output default to cp1252, which cannot encode
# 39 of this Shelf's filenames - they carry U+FFFD where an accent was lost. A
# command that dies while printing a book's name is never the right answer, so
# output is UTF-8 and unencodable characters are replaced rather than fatal.
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if _reconfigure is not None:
        try:
            _reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):  # a stream that cannot be reconfigured
            pass


app = typer.Typer()


def _show_version(value: bool) -> None:
    """Print the installed version and stop, before any command runs."""
    if value:
        typer.echo(installed_version())
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_show_version,
        is_eager=True,
        help="Print the installed version and exit.",
    ),
) -> None:
    """Track the books you have read, are reading, or mean to read."""


def _require_vault_path() -> Path:
    """Get the Shelf, or stop the command with an explanation.

    Library code raises and the CLI reports, per `AGENTS.md`. Every command
    that touches the Shelf needs the same three lines, so they live here rather
    than at each of the eleven call sites.

    Returns:
        The resolved path to the configured Shelf.

    Raises:
        typer.Exit: With code 1 when no Shelf is configured.
    """
    try:
        vault_path = get_vault_path()
    except VaultNotConfigured:
        typer.echo("No Shelf is configured, so there is nothing to read or write.")
        typer.echo("Set one with: libris config --vault <path>")
        raise typer.Exit(code=1) from None

    # Configured is not the same as present. A Shelf that has been moved,
    # renamed or deleted since it was set otherwise reaches whichever scan the
    # command runs first and ends in a traceback naming `os.scandir`. Checked
    # here because it is the one gate every command already passes through.
    if not vault_path.is_dir():
        typer.echo(f"The Shelf is not there: {vault_path}")
        typer.echo("Set one with: libris config --vault <path>")
        raise typer.Exit(code=1)

    return vault_path


_RENAME_SKIP_MESSAGES = {
    "missing_title": "missing title in frontmatter",
    "missing_author": "missing author in frontmatter",
    "invalid_frontmatter": "invalid or missing frontmatter",
    "already_canonical": None,  # not an error
}


def _format_rename_skip(filename: str, result: RenameResult) -> str | None:
    """Return a user-facing message for a skipped rename, or None if already canonical."""
    if result.status == "collision":
        return f"Skipped rename for {filename}: target already exists: {result.detail}"
    msg = _RENAME_SKIP_MESSAGES.get(result.status)
    if msg is None:
        return None
    return f"Skipped rename for {filename}: {msg}"


def _unlinked_lines(result: RenameResult, old_stem: str) -> list[str]:
    """Name the notes a rename could not update the links in, one line each.

    Args:
        result: A rename that happened.
        old_stem: The note's old filename, without its extension.

    Returns:
        One line per note whose link could not be updated, per note that could
        not be read to find out, and per note the attempt may have damaged;
        none when every link was updated.
    """
    return (
        [
            f"{path.name} still links to {old_stem} - it could not be written, "
            "so that link needs fixing by hand."
            for path in result.unlinked
        ]
        + [
            f"{path.name} could not be read, so whether it links to {old_stem} "
            "is not known - check it once it can be opened."
            for path in result.unchecked
        ]
        + [
            f"{path.name} may be damaged - updating its link to {old_stem} "
            "failed partway and could not be undone. Check it, or restore it "
            "from a backup."
            for path in result.damaged
        ]
    )


def _books_on_the_shelf(vault_path: Path) -> list[Path]:
    """The Book Notes on the Shelf, or a clean explanation that it is not there.

    `list_books` scans the directory, so a Shelf that has been moved, renamed or
    deleted since it was configured makes it raise. Every command here begins by
    listing the Shelf, and without this each one ends in a traceback naming
    `os.scandir` rather than saying the vault is gone - which is what `enrich`
    used to say, and stopped saying when its own `File not found` check was
    replaced.

    Args:
        vault_path: The configured Shelf.

    Returns:
        Every Markdown file on it.

    Raises:
        typer.Exit: With code 1 when the Shelf cannot be listed.
    """
    try:
        return list_books(vault_path)
    except OSError:
        typer.echo(f"The Shelf is not there: {vault_path}")
        typer.echo("Set one with: libris config --vault <path>")
        raise typer.Exit(code=1) from None


def _note_on_the_shelf(vault_path: Path, name: str, books: list[Path]) -> Path:
    """Resolve a chosen filename to a Book Note, refusing anything that is not one.

    `questionary.autocomplete` offers completions but returns whatever was
    typed, so a name that is not on the Shelf reaches the caller. Joining that
    to the Shelf is not merely a typo away from a confusing error: `..` walks
    out of the vault, and an absolute path replaces it outright -
    `Path(shelf) / "D:/elsewhere/README.md"` is `D:/elsewhere/README.md`. A
    mistyped answer could therefore have had Libris write into a file that is
    not a Book Note at all.

    Checked against the names the Shelf actually holds rather than by
    normalising the path and testing where it landed. A list of what is allowed
    cannot be walked out of, and needs no reasoning about how a platform
    resolves `..`.

    Args:
        vault_path: The Shelf.
        name: The filename chosen or typed.
        books: The Book Notes on the Shelf.

    Returns:
        The path to that note.

    Raises:
        typer.Exit: With code 1 when the name is not a note on the Shelf.
    """
    if name not in {book.name for book in books}:
        typer.echo(f"No Book Note called {name!r} is on the Shelf.")
        raise typer.Exit(code=1)

    chosen = vault_path / name

    # Membership says the *name* is on the Shelf; it says nothing about where
    # the file leads. `list_books` uses `entry.is_file()`, which follows a
    # symlink, so an in-vault `Book.md` pointing at a file elsewhere is on the
    # Shelf by name while every write to it lands outside the vault. The two
    # checks cover different things and neither replaces the other.
    try:
        inside = chosen.resolve().is_relative_to(vault_path.resolve())
    except OSError:
        inside = False
    if not inside:
        typer.echo(
            f"{name} leads outside the Shelf, so nothing was written to it. "
            "A Book Note has to be a file in the vault, not a link to one."
        )
        raise typer.Exit(code=1)

    return chosen


@app.command()
def status(
    book: str | None = typer.Argument(
        None, help="Filename of the Book Note, e.g. 'Dune - Frank Herbert.md'"
    ),
    libris_id: str | None = typer.Option(
        None, "--id", help="Libris ID of the book, instead of a filename"
    ),
    to: str | None = typer.Option(
        None, "--set", "-s", help="The status to set, instead of being asked for it"
    ),
) -> None:
    """Update the status of a book in your vault.

    Asks which book and which status when neither is named. Name the book - by
    filename, or by `--id` - and pass `--set`, and it writes without asking,
    which is what lets a script or a shortcut reach it (#43).
    """
    if book is not None and libris_id is not None:
        # Two ways of naming a book can name two different books, and choosing
        # between them would be a guess about what was meant (ADR 0003).
        typer.echo("Name a book by filename or by --id, not both.")
        raise typer.Exit(code=1)

    # Checked before the Shelf is read, as `add` checks before its search: a
    # value the Library does not define is refused without first parsing every
    # note to find the one it was meant for.
    if to is not None:
        try:
            validate_field_value("status", to)
        except InvalidFieldValue as exc:
            typer.echo(str(exc))
            raise typer.Exit(code=1) from None

    vault_path = _require_vault_path()
    selected_file: Path | None = None

    # An id is resolved through the index, which also answers for an identity a
    # merge has since absorbed (ADR 0014). Nothing on that path needs the Shelf
    # listed, so it is not listed - which is most of what makes a scripted call
    # quick.
    if libris_id is None:
        books = _books_on_the_shelf(vault_path)

        if not books:
            typer.echo("No books found in vault.")
            return

        chosen_name = book
        if chosen_name is None:
            # Imported here rather than at the top of the command: a scripted
            # call names its book and its status, and should not pay for the
            # prompt stack it never reaches (#106).
            import questionary

            # Autocomplete rather than a list to scroll, as `clean` and `enrich`
            # already use. A flat select of 3,063 filenames is not something
            # anyone can find a book in (#43).
            chosen_name = questionary.autocomplete(
                "Select a book to update:",
                choices=[p.name for p in books],
                match_middle=True,
            ).ask()

            if not chosen_name:
                return

        selected_file = _note_on_the_shelf(vault_path, chosen_name, books)

    new_status = to
    if new_status is None:
        import questionary

        # Offered from the Library's own vocabulary rather than a list kept
        # here. This prompt used to offer "Finished", which no note has ever
        # held, and omit a value the Library allowed; since validation landed,
        # choosing it raised.
        new_status = questionary.select(
            "New status:", choices=list(STATUS_VALUES)
        ).ask()

        if not new_status:
            return

    # Through the service layer, so this Surface and the MCP tools cannot
    # disagree about what setting a status means (ADR 0008). They did: marking
    # a book Reading through MCP stamped `date_started` and doing it here did
    # not, so the same act left two different notes depending on where it was
    # done (#97).
    try:
        if selected_file is not None:
            # By path rather than by identity when a file is in hand: resolving
            # it by id parsed the whole Shelf to find a note this command
            # already held - and when two notes claimed one id (#75), found the
            # other of them (#125).
            result = update_note(selected_file, {"status": new_status})
        else:
            result = update_book(vault_path, libris_id, {"status": new_status})
    except FrontmatterUnreadable as exc:
        typer.echo(f"{exc} Nothing was written to it.")
        raise typer.Exit(code=1) from None
    except (InvalidFieldValue, BookNotFound) as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None
    except ShelfUnreadable as exc:
        typer.echo(f"{exc} Nothing was written.")
        raise typer.Exit(code=1) from None
    except OSError as exc:
        # There, but locked or denied: a message, where it was a traceback
        # (#167). A note that is gone is a `BookNotFound` by now.
        typer.echo(f"{could_not_access(exc, 'The note')}. Nothing was written to it.")
        raise typer.Exit(code=1) from None
    except NoteWriteFailed as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None

    typer.echo(f"Updated: {result.note.path.name} -> {new_status}")

    # A stamped date is indistinguishable from a stated one afterwards, so the
    # reader is told now, while they can still say it was last Tuesday
    # (ADR 0024). Said on a scripted run too, where its output is the only
    # place anyone would see it.
    for field_name, value in result.derived.items():
        typer.echo(f"  Also set {field_name}: {value}")


@app.command(name="list")
def list_cmd(
    timing: bool = typer.Option(
        False, "--timing", help="Print scan timing for list operation"
    ),
):
    """List all books in your vault."""
    vault_path = _require_vault_path()
    start = time.perf_counter() if timing else None
    books = _books_on_the_shelf(vault_path)
    elapsed = (time.perf_counter() - start) if timing and start is not None else None

    if not books:
        typer.echo("No books found in vault.")
        return

    for p in books:
        # Only read the first 1KB - enough for status extraction from frontmatter
        try:
            with open(p, "r", encoding="utf-8") as f:
                head = f.read(1024)
            status_match = re.search(r"status:\s*(.*)", head)
            status = status_match.group(1).strip() if status_match else "Unknown"
        except Exception:
            status = "Error"
        typer.echo(f"- {p.name} [{status}]")

    if elapsed is not None:
        typer.echo(f"Scan time: {elapsed * 1000:.2f} ms")


@app.command()
def search(
    query: str = typer.Argument(..., help="Search term"),
    author: bool = typer.Option(False, "--author", "-a", help="Search by author"),
    title: bool = typer.Option(False, "--title", "-t", help="Search by title"),
    isbn: bool = typer.Option(False, "--isbn", "-i", help="Search by ISBN"),
):
    """Search for books by author, title, or ISBN and display results."""
    if author:
        search_query = f"inauthor:{query}"
    elif title:
        search_query = f"intitle:{query}"
    elif isbn:
        search_query = f"isbn:{query}"
    else:
        search_query = query

    client = GoogleBooksClient()
    books = client.search(search_query)

    if not books:
        typer.echo("No books found.")
        return

    typer.echo(f"Found {len(books)} result(s):\n")
    for book in books:
        authors_str = ", ".join(book.authors) if book.authors else "Unknown"
        typer.echo(f"  Title:     {book.title}")
        typer.echo(f"  Author(s): {authors_str}")
        if book.isbn:
            typer.echo(f"  ISBN:      {book.isbn}")
        if book.published_on:
            typer.echo(f"  Published: {book.published_on}")
        if book.pages:
            typer.echo(f"  Pages:     {book.pages}")
        typer.echo()


@app.command()
def add(
    query: str = typer.Argument(..., help="Title, author, or ISBN to search for"),
    status: str = typer.Option("To Read", "--status", "-s", help="Reading status"),
    medium: list[str] = typer.Option(
        None,
        "--consumed-via",
        "-c",
        help="How you read this book; repeat for more than one "
        "(Physical, Ebook, Audiobook)",
    ),
    rating: int | None = typer.Option(
        None, "--rating", "-r", help="Rating (1-5)", min=1, max=5
    ),
    referred_by: str | None = typer.Option(
        None, "--referred-by", help="Who recommended this book"
    ),
    tags: str | None = typer.Option(
        None, "--tags", help="Tags, comma-separated (OSK's type tags are always added)"
    ),
    date_started: str | None = typer.Option(
        None, "--date-started", help="Date started reading (YYYY-MM-DD)"
    ),
    date_finished: str | None = typer.Option(
        None, "--date-finished", help="Date finished reading (YYYY-MM-DD)"
    ),
):
    """Search for a book and add it to your Obsidian vault."""
    # Checked before the search, so an invalid status is not reported after a
    # network round trip and a book picker.
    try:
        validate_field_value("status", status)
        if medium:
            validate_field_value(
                "consumed_via",
                normalize_field_value("consumed_via", list(medium)),
            )
        validate_field_value("date_started", date_started)
        validate_field_value("date_finished", date_finished)
    except InvalidFieldValue as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None

    client = GoogleBooksClient()
    books = client.search(query)

    if not books:
        typer.echo("No books found.")
        return

    choices = [f"{book.title} by {', '.join(book.authors)}" for book in books]
    import questionary

    selected_choice = questionary.select("Select a book to add:", choices=choices).ask()

    if not selected_choice:
        return

    book_index = choices.index(selected_choice)
    selected_book = books[book_index]

    vault_path = _require_vault_path()
    if not vault_path.exists():
        typer.echo(f"Vault path does not exist: {vault_path}")
        return

    # Build overrides from CLI options
    overrides = {"status": status}
    if medium:
        overrides["consumed_via"] = list(medium)
    if rating is not None:
        overrides["rating"] = rating
    if referred_by is not None:
        overrides["referred_by"] = referred_by
    if tags is not None:
        overrides["tags"] = tags
    if date_started is not None:
        overrides["date_started"] = date_started
    if date_finished is not None:
        overrides["date_finished"] = date_finished

    # Through the service, as every other Surface adds (ADR 0008). This called
    # `create_book_note` directly, so it skipped the duplicate check and wrote
    # over a note the Shelf already held, the reader's writing with it (#169).
    try:
        # Asked to stop on a Near Match, so the reader sees it before anything
        # is written: a person is here to answer, unlike the extension's caller
        # by the time it presses Add (ADR 0026).
        result = add_book(
            vault_path, selected_book, overrides=overrides, stop_on_near_match=True
        )
        if result.outcome is Outcome.NEEDS_CONFIRMATION:
            typer.echo("The Library holds notes that might be this book:")
            for note in result.near_matches:
                typer.echo(f"  {note.path.name}")
            if not questionary.confirm(
                "Add it as a different book?", default=False
            ).ask():
                typer.echo("Nothing was added.")
                return
            result = add_book(vault_path, selected_book, overrides=overrides)
    except ValueError as exc:
        # InvalidFieldValue subclasses ValueError, so this covers a value the
        # Library does not define and a field it has no place for.
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None
    except (ShelfUnreadable, NoteNameTaken) as exc:
        typer.echo(f"{exc} Nothing was added.")
        raise typer.Exit(code=1) from None
    except OSError as exc:
        typer.echo(f"{could_not_access(exc, 'The new note')}. Nothing was added.")
        raise typer.Exit(code=1) from None
    except NoteWriteFailed as exc:
        # Not "nothing was added": a partial note may be on the Shelf.
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None

    if result.outcome is Outcome.ALREADY_PRESENT:
        typer.echo(f"Already on the Shelf: {result.path}")
        return
    typer.echo(f"Added: {result.path}")
    # ADR 0024: a stamped date reads as a stated one once it is in the note.
    for name, value in result.derived.items():
        typer.echo(f"Set {name} to {value}; edit the note if that is not the day.")


@app.command()
def config(
    vault_path: str | None = typer.Option(None, "--vault", help="Set the vault path"),
    obsidian_vault: str | None = typer.Option(
        None,
        "--obsidian-vault",
        help="Set the Obsidian vault root path (for wikilink updates)",
    ),
    api_key: str | None = typer.Option(
        None, "--api-key", help="Set the Google Books API key"
    ),
    cosmos_endpoint: str | None = typer.Option(
        None,
        "--cosmos-endpoint",
        help="Set the Cosmos account `libris sync` pushes to",
    ),
) -> None:
    """Configure libris settings."""
    if vault_path:
        p = Path(vault_path).expanduser().resolve()
        if not p.exists():
            typer.echo(f"Warning: Path {p} does not exist. Creating it...")
            p.mkdir(parents=True, exist_ok=True)
        set_book_vault_path(p)
        typer.echo(f"Vault path set to: {p}")

    if obsidian_vault:
        p = Path(obsidian_vault).expanduser().resolve()
        if not p.exists():
            typer.echo(f"Warning: Path {p} does not exist.")
            raise typer.Exit(code=1)
        if not p.is_dir():
            typer.echo(f"Error: Obsidian vault root must be a directory: {p}")
            raise typer.Exit(code=1)
        set_config("obsidian_vault_root", str(p))
        typer.echo(f"Obsidian vault root set to: {p}")

    if api_key:
        set_config("google_books_api_key", api_key)
        typer.echo("API key set successfully.")

    if cosmos_endpoint:
        set_config(COSMOS_ENDPOINT_KEY, cosmos_endpoint)
        typer.echo(f"Cosmos endpoint set to: {cosmos_endpoint}")

    if not vault_path and not api_key and not obsidian_vault and not cosmos_endpoint:
        from .config import get_api_key

        # `libris config` with no arguments is how a person finds out what is
        # set, so an unset Shelf is what it is here to report, not a failure.
        if is_vault_configured():
            typer.echo(f"Current vault path: {get_vault_path()}")
        else:
            typer.echo("Current vault path: Not set")
        obsidian_root = get_obsidian_vault_root()
        if obsidian_root:
            typer.echo(f"Obsidian vault root: {obsidian_root}")
        key = get_api_key()
        if key:
            typer.echo(f"API key: {'*' * (len(key) - 4)}{key[-4:]}")
        else:
            typer.echo("API key: Not set")
        typer.echo(f"Cosmos endpoint: {get_cosmos_endpoint() or 'Not set'}")


@app.command()
def clean(
    rename: bool = typer.Option(
        False, "--rename", help="Rename file to canonical Title - Author.md format"
    ),
):
    """Select a specific book to clean its frontmatter."""
    import questionary

    vault_path = _require_vault_path()
    books = _books_on_the_shelf(vault_path)

    if not books:
        typer.echo("No books found in vault.")
        return

    choices = [p.name for p in books]
    selected_file_name = questionary.autocomplete(
        "Select a book to clean:",
        choices=choices,
        match_middle=True,
    ).ask()

    if not selected_file_name:
        return

    selected_file = _note_on_the_shelf(vault_path, selected_file_name, books)
    # The whole of the work on the note, repair and rename together. Guarded call
    # by call, the rename ran outside the repair's handler and a note moved
    # between the two ended in a traceback (#128, #131 second review).
    try:
        updated, fm = ensure_frontmatter_fields(selected_file)
        if updated:
            typer.echo(f"Cleaned: {selected_file_name}")
        else:
            typer.echo(f"{selected_file_name} is already up to date or invalid.")

        if rename:
            vault_root = get_obsidian_vault_root() or vault_path
            result = rename_book_file(selected_file, vault_root, frontmatter=fm)
            if result.status == "renamed":
                typer.echo(f"Renamed: {selected_file_name} → {result.new_path.name}")
                for line in _unlinked_lines(result, selected_file.stem):
                    typer.echo(line)
            else:
                msg = _format_rename_skip(selected_file_name, result)
                if msg:
                    typer.echo(msg)
    except FileNotFoundError:
        typer.echo(
            f"{selected_file_name} is gone - moved or removed while it was being "
            "cleaned. Nothing more written."
        )
        raise typer.Exit(code=1) from None
    except NoteChanged:
        # Edited while the repair was worked out. The repair describes text the
        # note no longer holds, so it is refused rather than written over the
        # edit (#132).
        typer.echo(
            f"{selected_file_name} changed while it was being cleaned - saved in "
            "Obsidian, or synced. Nothing written; run it again."
        )
        raise typer.Exit(code=1) from None
    except OSError as exc:
        # There, but locked or denied: a traceback, where a note that is gone
        # was a message (#167).
        typer.echo(
            f"{could_not_access(exc, selected_file_name)}. Nothing more written."
        )
        raise typer.Exit(code=1) from None
    except NoteWriteFailed as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None


@app.command()
def cleanup(
    rename: bool = typer.Option(
        False, "--rename", help="Rename files to canonical Title - Author.md format"
    ),
    auto_enrich: bool = typer.Option(
        False,
        "--auto-enrich",
        help="Automatically enrich from Google Books when title/author is missing (uses first matching result)",
    ),
    limit: int = typer.Option(
        0, "--limit", "-n", help="Stop after N files that needed action (0 = unlimited)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would change without writing anything"
    ),
):
    """Ensure all books in the vault have the correct frontmatter fields."""
    vault_path = _require_vault_path()
    books = _books_on_the_shelf(vault_path)

    if not books:
        typer.echo("No books found in vault.")
        return

    if dry_run and (rename or auto_enrich):
        # Renaming rewrites wikilinks and enrichment writes frontmatter, and
        # neither has a preview mode. A flag that says it writes nothing has to
        # mean it, so the combination is refused rather than half-honoured.
        typer.echo(
            "--dry-run covers frontmatter only. It cannot preview --rename or "
            "--auto-enrich, which write as they go."
        )
        raise typer.Exit(code=1)

    vault_root = get_obsidian_vault_root() or vault_path if rename else None

    updated_count = 0
    renamed_count = 0
    skipped_count = 0
    gone_count = 0
    changed_count = 0
    unopened_count = 0
    damaged: list[str] = []
    action_count = 0
    unmatched_files: list[str] = []
    for i, book_file in enumerate(books, 1):
        if limit > 0 and action_count >= limit:
            typer.echo(f"Limit reached ({limit}). Stopping.")
            break

        limit_status = f" ({action_count} of {limit} limit used)" if limit > 0 else ""
        typer.echo(f"Processing file {i}...{limit_status} {book_file.name}", nl=False)

        file_had_action = False

        try:
            updated, fm = ensure_frontmatter_fields(book_file, dry_run=dry_run)
            if updated:
                updated_count += 1
                file_had_action = True
                typer.echo(f"\n  Updated: {book_file.name}", nl=False)

            if rename:
                result = rename_book_file(book_file, vault_root, frontmatter=fm)

                # Offer to enrich when title or author is missing
                if result.status in ("missing_title", "missing_author"):
                    enriched = False
                    if auto_enrich:
                        typer.echo("")  # newline before enrich output
                        enriched = _enrich_auto(book_file, unmatched_files)
                    else:
                        typer.echo(
                            f"\n  {book_file.name}: {result.status.replace('_', ' ')}"
                        )
                        import questionary

                        if questionary.confirm(
                            f"Enrich {book_file.name} from Google Books?",
                            default=True,
                        ).ask():
                            enriched = _enrich_interactive(book_file)

                    if enriched:
                        # Re-read updated frontmatter and retry rename
                        _, fm = ensure_frontmatter_fields(book_file)
                        result = rename_book_file(book_file, vault_root, frontmatter=fm)

                    file_had_action = True

                if result.status == "renamed":
                    renamed_count += 1
                    file_had_action = True
                    typer.echo(
                        f"\n  Renamed: {book_file.name} → {result.new_path.name}",
                        nl=False,
                    )
                    for line in _unlinked_lines(result, book_file.stem):
                        typer.echo(f"\n  {line}", nl=False)
                elif result.status not in ("already_canonical",):
                    msg = _format_rename_skip(book_file.name, result)
                    if msg:
                        skipped_count += 1
                        file_had_action = True
                        typer.echo(f"\n  {msg}", nl=False)
        except FileNotFoundError:
            # Moved or removed while the sweep reached it - Obsidian renaming it,
            # or a sync client. Reported and passed over, rather than written
            # back into existence or ending the sweep for every other note
            # (#128).
            gone_count += 1
            file_had_action = True
            typer.echo(
                f"\n  {book_file.name} is gone - moved or removed while cleanup "
                "ran. Skipped.",
                nl=False,
            )
        except NoteChanged:
            # Edited between being read and being written. Counted apart from a
            # note that vanished: this one is on the Shelf and newer than the
            # repair worked out for it, so the repair is dropped, not the edit
            # (#132).
            changed_count += 1
            file_had_action = True
            typer.echo(
                f"\n  {book_file.name} changed while cleanup ran - saved in "
                "Obsidian, or synced. Skipped.",
                nl=False,
            )
        except OSError as exc:
            # There, but locked or denied. Caught as gone only, one such note
            # ended the sweep for every note after it (#167).
            unopened_count += 1
            file_had_action = True
            typer.echo(
                f"\n  {could_not_access(exc, book_file.name)}. Nothing more written.",
                nl=False,
            )
        except NoteWriteFailed as exc:
            # Not "skipped": the note may be half-written (#166 review).
            damaged.append(book_file.name)
            file_had_action = True
            typer.echo(f"\n  {exc}", nl=False)

        typer.echo("")  # final newline for this file
        if file_had_action:
            action_count += 1

    typer.echo("")
    if updated_count:
        typer.echo(f"Finished. Updated {updated_count} books.")
    elif not (gone_count or changed_count or unopened_count or damaged):
        typer.echo("All books are already up to date.")
    if changed_count:
        # Said for the same reason a vanished note is: a note whose repair was
        # dropped is not a note already in order (#131 review, #132).
        typer.echo(
            f"{changed_count} note(s) changed while cleanup ran and were left "
            "alone. Run it again to repair them."
        )
    if gone_count:
        # Counted apart from the rename skips, and said: a note that vanished was
        # never repaired, so a run where nothing was updated is not a Shelf
        # already in order (#131 review).
        typer.echo(
            f"{gone_count} note(s) were gone - moved or removed while cleanup ran."
        )
    if unopened_count:
        typer.echo(
            f"{unopened_count} note(s) could not be accessed, so cleanup did not "
            "finish them. The reason is given for each above; fix it and run it "
            "again."
        )
    if damaged:
        typer.echo(
            f"{len(damaged)} note(s) may be damaged - a write failed partway and "
            "could not be undone. Check them, or restore them from a backup:"
        )
        for name in damaged:
            typer.echo(f"  {name}")

    if rename:
        if renamed_count:
            typer.echo(f"Renamed {renamed_count} file(s).")
        elif skipped_count:
            typer.echo(
                f"No files renamed. {skipped_count} file(s) could not be renamed."
            )
        elif not (gone_count or changed_count or unopened_count or damaged):
            # Not when a note vanished, and not when one changed: neither was
            # renamed, so nothing here says its name is canonical (#131 second
            # review, #133 review).
            typer.echo("All files already have canonical names.")

    if unmatched_files:
        typer.echo(
            f"\n--- {len(unmatched_files)} file(s) could not be auto-enriched (no matching result) ---"
        )
        for name in unmatched_files:
            typer.echo(f"  • {name}")


# Thin re-exports of the shared matching helpers (#63). The private names are
# what this module's call sites and tests already use; the implementations live
# in matching.py because every adapter needs them, not just the CLI.
_normalize_for_match = normalize_for_match
_build_search_query = build_search_query
_titles_match = titles_match
_metadata_score = metadata_score
_best_match = best_match


def _enrich_auto(file_path: Path, unmatched_log: list[str]) -> bool:
    """Auto-enrich a file using the first matching Google Books result.

    Searches using the filename stem, checks if the first result's title
    is a fuzzy match. If it matches, applies the enrichment. If not, appends
    the filename to unmatched_log for later reporting.
    """
    query = _build_search_query(file_path.stem)
    if not _normalize_for_match(query):
        unmatched_log.append(file_path.name)
        return False

    client = GoogleBooksClient()
    results = client.search(query)

    if not results:
        unmatched_log.append(file_path.name)
        return False

    first = results[0]
    if _titles_match(file_path.stem, first.title):
        # A note that vanishes here raises FileNotFoundError to the command
        # running it, which reports it once, at the boundary of the note it was
        # working on. Caught here and returned as False, it looked like a book
        # with no match to every caller (#128, #131 second review).
        if update_frontmatter_from_book(file_path, first):
            # The enrichment is written by here. The callout is a second write,
            # so a note edited between the two keeps the enrichment and loses the
            # callout. Said as exactly that: reported as a book that was not
            # enriched, a rerun would pass it over - its fields are filled now -
            # and it would never be tagged for review (#133 review).
            try:
                _append_auto_enrich_note(file_path, first.title, query)
            except NoteChanged:
                typer.echo(
                    f"{file_path.name} changed before the review callout could be "
                    "added, so it is enriched but not tagged for review."
                )
            typer.echo(
                f'Auto-enriched: {file_path.name} → "{first.title}" by {", ".join(first.authors)}'
            )
            return True
        return False
    else:
        unmatched_log.append(file_path.name)
        return False


def _append_auto_enrich_note(
    file_path: Path, matched_title: str, original_query: str
) -> None:
    """Append a note to the document body and add 'review' tag indicating auto-enrichment."""
    from datetime import date

    content, fingerprint = read_note_with_fingerprint(file_path)

    # Add 'review' to the tags in frontmatter
    split = split_frontmatter(content)

    if split is not None:
        data = load_book_frontmatter(split[0])
        if isinstance(data, dict):
            tags = data.get("tags")
            if isinstance(tags, str):
                # Convert string tag to list (lowercase) and add review
                tag_list = [t.strip().lower() for t in tags.split(",") if t.strip()]
                if "review" not in tag_list:
                    tag_list.append("review")
                data["tags"] = tag_list
            elif isinstance(tags, list):
                existing = [t.lower() for t in tags if isinstance(t, str)]
                if "review" not in existing:
                    tags.append("review")
            else:
                data["tags"] = ["review"]
            # The body goes back as it was read, leading newlines and all (#99).
            content = render_book_note(data, split[1], on_disk=split[0])

    # Append the callout note to the body. The matched title is Google's, so it
    # is escaped as a description is (#231).
    note = (
        f"\n\n> [!warning] Auto-enriched ({date.today().isoformat()})\n"
        f"> Title matched automatically from Google Books.\n"
        f'> Query: "{original_query}" → Matched: "{escape_template_syntax(matched_title)}"\n'
        f"> Please verify this is the correct book.\n"
    )
    # Rewritten, never created: the note was read above, and one removed since
    # must not come back to take the callout (#128). One edited since is refused
    # too, rather than losing the edit to a callout about an earlier read (#132).
    rewrite_note(file_path, content.rstrip() + note + "\n", fingerprint)


def _enrich_interactive(file_path: Path, results: list | None = None) -> bool:
    """Run the interactive enrich flow for a single file. Returns True if enriched.

    If *results* is provided the search step is skipped and those results are
    presented directly for selection.
    """
    import questionary

    if results is None:
        default_query = _build_search_query(file_path.stem)
        query = questionary.text(
            f"Search query for Google Books ({file_path.name}):",
            default=default_query,
        ).ask()

        if not query:
            return False

        client = GoogleBooksClient()
        results = client.search(query)

    if not results:
        typer.echo("No results found on Google Books.")
        return False

    _SKIP_CHOICE = "[ Skip this book ]"
    result_choices = [f"{b.title} by {', '.join(b.authors)}" for b in results]
    selected_result = questionary.select(
        "Select the correct match:",
        choices=result_choices + [_SKIP_CHOICE],
    ).ask()

    if not selected_result or selected_result == _SKIP_CHOICE:
        return False

    book = results[result_choices.index(selected_result)]

    # A note that vanishes while the reader chooses raises FileNotFoundError to
    # the command running it. Returned as False, it was counted as a skip by
    # `autoenrich --interactive` and could not be counted as gone by `cleanup
    # --rename` (#131 second review).
    changed = update_frontmatter_from_book(file_path, book)
    if changed:
        typer.echo(f"Enriched: {file_path.name}")
        return True
    else:
        typer.echo(f"{file_path.name} already has all available data.")
        return False


# Fields that are only populated via Google Books enrichment.
_API_SOURCED_FIELDS = (
    "google_books_id",
    "cover",
    "published_on",
    "pages",
)


def _needs_enrichment(fm: dict) -> bool:
    """Return True if the book hasn't been enriched from Google Books yet.

    A book is considered already enriched if *any* API-sourced field has a
    non-empty value — this covers cases where google_books_id was not captured
    but other fields (cover, published_on, etc.) were filled by an
    earlier enrichment.
    """
    return not any(fm.get(f) for f in _API_SOURCED_FIELDS)


def _build_query_from_frontmatter(fm: dict, file_path: Path) -> str:
    """Build a Google Books search query preferring frontmatter over filename."""
    note = BookNote(path=file_path, frontmatter=fm)
    if note.title is None:
        return _build_search_query(file_path.stem)

    parts = [f"intitle:{note.title}"]
    if note.first_author is not None:
        parts.append(f"inauthor:{note.first_author}")
    return " ".join(parts)


@app.command()
def autoenrich(
    interactive: bool = typer.Option(
        False,
        "--interactive",
        "-i",
        help="Prompt user to select when multiple matches are found",
    ),
    limit: int = typer.Option(
        0, "--limit", "-n", help="Stop after N files that needed action (0 = unlimited)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be enriched without making changes"
    ),
):
    """Enrich all books in the vault by filling missing frontmatter from Google Books.

    Iterates every book, searches Google Books, and auto-applies when there is
    a single confident match.  When multiple plausible results are found, use
    --interactive to select the right book; otherwise they are logged for later
    review.
    """
    vault_path = _require_vault_path()
    books = _books_on_the_shelf(vault_path)

    if not books:
        typer.echo("No books found in vault.")
        return

    client = GoogleBooksClient()

    enriched_auto = 0
    enriched_interactive = 0
    skipped = 0
    gone: list[str] = []
    changed_notes: list[str] = []
    unopened: list[str] = []
    damaged: list[str] = []
    needs_interactive: list[str] = []
    unmatched: list[str] = []
    action_count = 0

    for i, book_file in enumerate(books, 1):
        if limit > 0 and action_count >= limit:
            typer.echo(f"Limit reached ({limit}). Stopping.")
            break

        # The whole of the work on one note. Guarded call by call, the first read
        # and the interactive choice each ran outside a handler, so a note moving
        # at either ended the run or was counted as already complete (#128, #131
        # second review).
        try:
            fm = read_frontmatter(book_file)
            if fm is None:
                skipped += 1
                continue

            if not _needs_enrichment(fm):
                skipped += 1
                continue

            query = _build_query_from_frontmatter(fm, book_file)
            typer.echo(f"[{i}/{len(books)}] {book_file.name}", nl=False)

            if dry_run:
                typer.echo(f" — would search: {query}")
                action_count += 1
                continue

            results = client.search(query)

            if not results:
                # Fallback: try ISBN search if available
                isbn = fm.get("isbn")
                if isbn:
                    results = client.search(f"isbn:{isbn}")

            if not results:
                typer.echo(" — no results")
                unmatched.append(book_file.name)
                action_count += 1
                continue

            # Find confident matches via title comparison
            confident = [b for b in results if _titles_match(book_file.stem, b.title)]

            # Auto-apply when there's a single result, or all confident matches
            # share the same title (i.e. different editions of the same book).
            unique_titles = (
                {_normalize_for_match(b.title) for b in confident}
                if confident
                else set()
            )
            if len(results) == 1 or (confident and len(unique_titles) == 1):
                pick = _best_match(confident) if confident else results[0]
                if update_frontmatter_from_book(book_file, pick):
                    typer.echo(f' — auto-enriched → "{pick.title}"')
                    enriched_auto += 1
                else:
                    typer.echo(" — already up to date")
                    skipped += 1
            elif interactive:
                typer.echo("")  # newline before interactive prompt
                if _enrich_interactive(book_file, results=results):
                    enriched_interactive += 1
                else:
                    skipped += 1
            else:
                typer.echo(f" — {len(results)} results, needs interactive selection")
                needs_interactive.append(book_file.name)
        except FileNotFoundError:
            # Moved or removed while the run reached it. Reported and passed over,
            # rather than recreated or ending the run, and counted as gone - not
            # as a book already complete.
            typer.echo(
                f" — {book_file.name} is gone - moved or removed while autoenrich "
                "ran. Skipped."
            )
            gone.append(book_file.name)
            action_count += 1
            continue
        except NoteChanged:
            # Edited while the run worked on it - the interactive flow waits for
            # the reader here. Counted apart from a note that vanished and from a
            # book already complete: this one was never enriched (#132).
            typer.echo(
                f" — {book_file.name} changed while autoenrich ran - saved in "
                "Obsidian, or synced. Skipped."
            )
            changed_notes.append(book_file.name)
            action_count += 1
            continue
        except OSError as exc:
            # There, but locked or denied. Caught as gone only, one such note
            # ended the run for every note after it (#167).
            typer.echo(f" — {could_not_access(exc, book_file.name)}. Skipped.")
            unopened.append(book_file.name)
            action_count += 1
            continue
        except NoteWriteFailed as exc:
            # Not skipped, and not enriched: the note may be half-written (#166
            # review).
            typer.echo(f" — {exc}")
            damaged.append(book_file.name)
            action_count += 1
            continue

        action_count += 1

    # Summary
    typer.echo("")
    if dry_run:
        # A vanished note used an action but was never going to be enriched, so
        # it is not counted as one that would be - and it is said here, because
        # the dry run returns before the full summary (#131 third review).
        would = action_count - len(gone) - len(changed_notes) - len(unopened)
        typer.echo(
            f"Dry run: {would} book(s) would be enriched, {skipped} already complete."
        )
        if gone:
            typer.echo(f"Gone (moved or removed while running): {len(gone)}")
        if changed_notes:
            typer.echo(f"Changed while running, so not enriched: {len(changed_notes)}")
        if unopened:
            typer.echo(f"Could not be accessed: {len(unopened)}")
        return

    typer.echo(f"Enriched (auto): {enriched_auto}")
    if enriched_interactive:
        typer.echo(f"Enriched (interactive): {enriched_interactive}")
    typer.echo(f"Skipped (already complete): {skipped}")
    if gone:
        # Not "already complete": they were never enriched. Summed into the
        # skipped total, a vanished note was reported as a finished one (#131
        # review).
        typer.echo(f"Gone (moved or removed while running): {len(gone)}")
    if changed_notes:
        # Also not "already complete", and not gone either: these notes are on
        # the Shelf, newer than the enrichment worked out for them (#132).
        typer.echo(f"Changed while running, so not enriched: {len(changed_notes)}")
    if unopened:
        # Locked, read-only or denied: on the Shelf and not enriched, which is
        # neither complete nor gone (#167).
        typer.echo(f"Could not be accessed: {len(unopened)}")
    if damaged:
        typer.echo(f"May be damaged: {len(damaged)}")
        for name in damaged:
            typer.echo(f"  • {name}")

    if needs_interactive:
        typer.echo(
            f"\n--- {len(needs_interactive)} book(s) need interactive selection (rerun with --interactive) ---"
        )
        for name in needs_interactive:
            typer.echo(f"  • {name}")

    if unmatched:
        typer.echo(f"\n--- {len(unmatched)} book(s) had no results ---")
        for name in unmatched:
            typer.echo(f"  • {name}")


@app.command()
def enrich(
    filename: str = typer.Argument(
        None, help="Name of the markdown file to enrich (e.g. 'My Book.md')"
    ),
):
    """Search Google Books to fill in missing data for a book."""
    vault_path = _require_vault_path()

    if filename is None:
        books = _books_on_the_shelf(vault_path)
        if not books:
            typer.echo("No books found in vault.")
            return

        choices = [p.name for p in books]
        import questionary

        filename = questionary.autocomplete(
            "Select a book to enrich:",
            choices=choices,
            match_middle=True,
        ).ask()

        if not filename:
            return

    # Covers the name typed at the prompt and the one passed as an argument.
    # The help calls it a filename, not a path, and this is what makes that so.
    selected_file = _note_on_the_shelf(
        vault_path, filename, _books_on_the_shelf(vault_path)
    )

    try:
        _enrich_interactive(selected_file)
    except FileNotFoundError:
        # Moved or removed while the reader chose a match. Said, and a failing
        # exit, as `clean` does - not recreated, and not a traceback (#128, #131
        # second review).
        typer.echo(
            f"{selected_file.name} is gone - moved or removed while it was being "
            "enriched. Nothing written."
        )
        raise typer.Exit(code=1) from None
    except NoteChanged:
        # Edited while the reader chose a match. The enrichment fills fields that
        # were empty when the note was read, and they may not be empty now, so it
        # is refused rather than written over the edit (#132).
        typer.echo(
            f"{selected_file.name} changed while it was being enriched - saved in "
            "Obsidian, or synced. Nothing written; run it again."
        )
        raise typer.Exit(code=1) from None
    except OSError as exc:
        # There, but locked or denied: a message, as a note that is gone is
        # (#167).
        typer.echo(f"{could_not_access(exc, selected_file.name)}. Nothing written.")
        raise typer.Exit(code=1) from None
    except NoteWriteFailed as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None


def _excerpt_damage(value: str, width: int = 36) -> str:
    """Show the neighbourhood of each lost character, not the whole string.

    A damaged author name is short enough to print outright. A damaged
    description callout is not - one on this Shelf runs to 1,900 characters, and
    printing it whole buries the very thing the report exists to show.

    Args:
        value: The damaged string.
        width: How many characters to show either side of each lost character.

    Returns:
        The string itself when it is short, otherwise the windows around each
        lost character, joined by an ellipsis.
    """
    if len(value) <= width * 3:
        return value

    if LOST_CHARACTER not in value:
        # A suggestion from the volume is clean by design, so there is nothing
        # to centre a window on. It indexed the first lost character anyway and
        # ended `libris repair` in an IndexError before the prompt (#129 review).
        return value[: width * 3].rstrip() + "..."

    # Overlapping windows are merged rather than printed twice: the description
    # callout that motivated this holds eight lost characters, several within a
    # few words of each other.
    spans: list[list[int]] = []
    for index, char in enumerate(value):
        if char != LOST_CHARACTER:
            continue
        start = max(0, index - width)
        end = min(len(value), index + width + 1)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = end
        else:
            spans.append([start, end])

    windows = [value[start:end].strip() for start, end in spans]
    lead = "" if spans[0][0] == 0 else "..."
    tail = "" if spans[-1][1] == len(value) else "..."
    return lead + " ... ".join(windows) + tail


def _report_id_collisions(collisions: list[IdCollision]) -> None:
    """Print the Book Notes that claim one Libris ID.

    Args:
        collisions: The collisions from `inspect_shelf`, which runs this check
            and the encoding one over a single pass of the Shelf.
    """
    typer.echo(f"{len(collisions)} Libris ID(s) are claimed by more than one note.\n")
    for collision in collisions:
        typer.echo(f"  {collision.libris_id}")
        for note in collision.notes:
            typer.echo(f"    {note.path.name}")
        # The fact leads and the implication follows it, marked as the
        # heuristic it is. ADR 0003 forbids acting on a guess, not saying what
        # a fact usually means - but a report that only prints "ISBNs match"
        # makes its reader re-derive the consequence every time.
        isbns = sorted({note.isbn for note in collision.notes if note.isbn})
        if collision.isbn_agreement is IsbnAgreement.SAME:
            typer.echo(f"    Both name ISBN {isbns[0]}.")
            typer.echo(
                "      Usually one note copied and edited, where merging is the repair."
            )
        elif collision.isbn_agreement is IsbnAgreement.DIFFERENT:
            typer.echo(f"    They name different ISBNs: {', '.join(isbns)}.")
            typer.echo(
                "      Usually two books that ended up sharing an identity, "
                "where re-minting one id is the repair."
            )
        else:
            # Said as ignorance rather than as disagreement. A note with no ISBN
            # says nothing about which book it is, and printing "different books"
            # here would send someone to re-mint an id for two copies of one.
            typer.echo(
                "    At least one names no ISBN, so nothing here says whether "
                "these are one book. Compare them before choosing."
            )
    typer.echo(
        "\nNothing is merged or re-minted here. Which repair is right depends on "
        "whether these are one book, and only a person can say (ADR 0003)."
    )


def _report_encoding_damage(damaged: list[EncodingDamage], verbose: bool) -> None:
    """Print the notes that have lost a character to a bad decode.

    Args:
        damaged: The lost characters from `inspect_shelf`.
        verbose: Whether to print every damaged string as well as the summary.
    """
    in_place = [note for note in damaged if not note.touches_filename]
    renames = [note for note in damaged if note.touches_filename]
    unidentifiable = [note for note in damaged if note.identifier is None]

    typer.echo(f"{len(damaged)} note(s) have lost a character.\n")

    where: dict[str, int] = {}
    for note in damaged:
        for name in note.fields:
            where[name] = where.get(name, 0) + 1
    for name, count in sorted(where.items(), key=lambda kv: -kv[1]):
        typer.echo(f"  {count:5d}  {name}")

    # Said as what the notes carry, not as what can be fetched with it. Measured
    # against this Shelf, the volumes a note names account for 3 of 57 damaged
    # strings, so "the correct spelling can be fetched" overstated the API by an
    # order of magnitude - `libris repair` takes the spelling from the reader
    # (#78).
    typer.echo(
        f"\n{len(damaged) - len(unidentifiable)} of {len(damaged)} name a volume "
        "or an ISBN, though a volume rarely holds the lost letter. "
        "`libris repair` takes the spelling from you."
    )
    if unidentifiable:
        typer.echo(
            f"{len(unidentifiable)} carry neither a volume id nor an ISBN, so "
            "only a reader can say what the letter was:"
        )
        for note in unidentifiable:
            typer.echo(f"    {note.path.name}")

    typer.echo(
        f"\n{len(in_place)} can be repaired without renaming a file; "
        f"{len(renames)} would need a rename, which rewrites the wikilinks "
        "pointing at them."
    )

    if not verbose:
        typer.echo("\nRe-run with --verbose to see every damaged string.")
        return

    typer.echo("")
    for note in damaged:
        typer.echo(f"{note.path.name}")
        typer.echo(f"  id: {note.identifier or '(none)'}")
        for name, values in note.fields.items():
            for value in values:
                typer.echo(f"  {name}: {_excerpt_damage(value)}")
        typer.echo("")


@app.command()
def doctor(
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show every damaged string, not a summary"
    ),
):
    """Report damage on the Shelf that a person needs to decide about.

    Reads and reports. Nothing is written, and nothing is asked of the network:
    the point is to see the damage before anything proposes a repair for it.

    Three checks so far, each ending in a judgement the Library cannot make:

    Contested identities - two Book Notes claiming one Libris ID (#75). Merging
    is right when they are one book and re-minting is right when they are not,
    and the identity alone does not say which.

    Lost characters - a note carrying the replacement character where an
    accented letter used to be (#78). The letter itself is gone from the file,
    so the correct spelling has to come from the API or from a reader.

    Not UTF-8 - a note saved in another encoding. Its letters are intact, but
    nothing else in Libris can read it until it is saved as UTF-8, and which
    encoding it was written in is not something the file says.
    """
    vault_path = _require_vault_path()

    # One pass for every check. Called separately they each read the Shelf,
    # which meant reading 3,063 files once per check.
    report = inspect_shelf(vault_path)

    if report.is_clean:
        typer.echo("Nothing on the Shelf needs a decision.")
        return

    sections = []
    if report.collisions:
        sections.append(lambda: _report_id_collisions(report.collisions))
    if report.encoding_damage:
        sections.append(
            lambda: _report_encoding_damage(report.encoding_damage, verbose)
        )
    if report.not_utf8:
        sections.append(lambda: _report_not_utf8(report.not_utf8))
    if report.unreadable:
        sections.append(lambda: _report_unreadable(report.unreadable))

    for index, section in enumerate(sections):
        if index:
            typer.echo("")
        section()


def _report_not_utf8(paths: list[Path]) -> None:
    """Print the notes that are not UTF-8 text.

    Args:
        paths: The notes from `inspect_shelf`.
    """
    typer.echo(f"{len(paths)} note(s) are not UTF-8 text.\n")
    for path in paths:
        typer.echo(f"    {path.name}")
    typer.echo(
        "\nTheir letters are intact, but nothing else in Libris can read them: "
        "search passes over them and `libris status` refuses them. Save each as "
        "UTF-8 in an editor that can tell which encoding it was written in - the "
        "file does not say, so Libris does not guess (ADR 0003)."
    )


def _report_unreadable(paths: list[Path]) -> None:
    """Print the notes that could not be read, so were not checked (#167).

    Args:
        paths: The notes from `inspect_shelf`.
    """
    typer.echo(f"{len(paths)} note(s) could not be read, so were not checked.\n")
    for path in paths:
        typer.echo(f"    {path.name}")
    typer.echo(
        "\nSomething stopped each one being read - most often another program "
        "holding it, or its permissions. Fix that and run it again."
    )


_SENTINEL_REASONS = {
    "_not_found_in_google_books_api": "the note records that Google Books has no such book",
    "_not_a_book": "the note records that it is not a book",
}


def _suggestions_for(
    damage: EncodingDamage, client: GoogleBooksClient
) -> tuple[dict[tuple[str, str, int], str], str | None]:
    """Ask the volume a note names what it can offer, and say if it could not.

    Args:
        damage: The note's damage, as reported.
        client: The Google Books client to ask.

    Returns:
        The suggestion for each damaged string the volume accounts for, keyed by
        field, damaged text and occurrence, and a line explaining why there are
        none - which is the usual case. The field, because a title and an author
        can lose the same character in the same place and still be spelled
        differently (#129 review); the occurrence, because two copies of one
        text can be one generated line and one the reader wrote (#129 fourth
        review).
    """
    import httpx

    if damage.identifier is None:
        if damage.google_books_id in EXCLUDED_GOOGLE_BOOKS_IDS:
            # Said as what the note records rather than as a failure - and what
            # each sentinel records, because they are different answers:
            # `_not_found_in_google_books_api` that the book was looked up and
            # Google Books has not got it, `_not_a_book` that it is not a book
            # (#129 fifth review).
            return {}, _SENTINEL_REASONS.get(
                damage.google_books_id, "the note records that it has no volume"
            )
        return {}, "the note names no volume"

    try:
        proposal = propose_encoding_repair(damage, client)
    except httpx.HTTPStatusError as exc:
        # One note's failure is not the run's. The status is named so an outage
        # reads differently from a lookup that will never succeed.
        return {}, f"could not ask Google Books (HTTP {exc.response.status_code})"
    except httpx.RequestError as exc:
        return {}, f"could not reach Google Books ({type(exc).__name__})"

    if proposal is None:
        return {}, "Google Books has no such volume"
    if proposal.is_empty:
        return {}, "the volume says nothing that fits"
    # Keyed by occurrence as well. A proposal names which copy of a text it is
    # for - only the description callout's copy of a line, say, and not the
    # reader's identical quotation above it. Looked up by field and text alone,
    # both prompts took the suggestion, and Enter wrote the blurb over the
    # reader's own words (#129 fourth review).
    return {
        (item.field, item.damaged, item.occurrence): item.proposed
        for item in proposal.fields + proposal.body
    }, None


def _rename_damaged_filenames(damaged: list[EncodingDamage], vault_path: Path) -> None:
    """Rename the notes whose filename still carries a lost character (#78).

    The name comes from the note's own frontmatter, which parts 1 and 2 have
    already repaired, so nothing is asked for a second time. What is asked is
    whether to rename at all: the canonical name carries what the frontmatter
    carries and nothing else, and on the real Shelf 8 of these filenames say
    more than their notes do - an author's dates, an alternative spelling, a
    pen name - which the move does not carry across.

    Args:
        damaged: The notes from `inspect_shelf` whose filename is
            damaged.
        vault_path: The Shelf, used to sweep wikilinks when no wider Obsidian
            vault is configured.
    """
    import questionary

    vault_root = get_obsidian_vault_root() or vault_path
    renamed = left = gone = 0

    for damage in damaged:
        path = damage.path
        typer.echo(f"\n{path.name}")

        try:
            note = BookNote.read(path)
        except FileNotFoundError:
            # Moved or removed between the report and here, as any note may be
            # while a command works through the Shelf (#128).
            typer.echo("  is gone - moved or removed since it was reported. Skipped.")
            gone += 1
            continue
        except OSError as exc:
            # There, but locked or denied. Raised, it ended the renames for
            # every note after it (#167).
            typer.echo(f"  {could_not_access(exc, path.name)}. Left alone.")
            left += 1
            continue

        if note is None:
            # Read through `BookNote` rather than `compute_canonical_filename`,
            # which answers None both for a note nothing can parse and for one
            # that simply has no title. Told apart because what the reader does
            # next differs: repair the frontmatter by hand, or put a title in it.
            # `repair` already draws this distinction when it decides what it can
            # write to, and this branch dropped it (#135 review).
            typer.echo(
                "  has invalid or missing frontmatter, so nothing here can say "
                "what it should be called. Left alone."
            )
            left += 1
            continue

        canonical = note.canonical_filename
        if canonical is None:
            typer.echo("  has no title or author to take a name from. Left alone.")
            left += 1
            continue

        if LOST_CHARACTER in canonical:
            # The frontmatter it reads from is still damaged, so this rename
            # would move the lost character into the new name rather than
            # repair anything.
            typer.echo(
                "  the name it would take still carries the lost character - "
                "repair its frontmatter first. Left alone."
            )
            left += 1
            continue

        if canonical == path.name:
            typer.echo("  already has the name its frontmatter gives it.")
            continue

        typer.echo(f"  -> {canonical}")
        if not questionary.confirm("  rename it?", default=True).ask():
            typer.echo("  Left alone.")
            left += 1
            continue

        try:
            result = rename_book_file(path, vault_root)
        except FileNotFoundError:
            typer.echo("  is gone - moved or removed mid-rename. Nothing renamed.")
            gone += 1
            continue
        except OSError as exc:
            typer.echo(f"  {could_not_access(exc, path.name)}. Nothing renamed.")
            left += 1
            continue

        if result.status == "renamed":
            typer.echo(f"  Renamed to {result.new_path.name}")
            for line in _unlinked_lines(result, path.stem):
                typer.echo(f"  {line}")
            renamed += 1
            continue

        # Collision, or frontmatter that stopped being readable since it was
        # reported. Said in the same words `cleanup --rename` uses for it.
        message = _format_rename_skip(path.name, result)
        typer.echo(f"  {message}" if message else "  Left alone.")
        left += 1

    typer.echo(f"\nRenamed {renamed} note(s); left {left} alone.")
    if gone:
        typer.echo(f"{gone} were gone - moved or removed while renaming.")


@app.command()
def repair(
    limit: int = typer.Option(
        0,
        "--limit",
        min=0,
        help="Stop after considering this many notes (0 for all)",
    ),
    rename: bool = typer.Option(
        False,
        "--rename",
        help="Also rename notes whose filename lost a character (rewrites wikilinks)",
    ),
) -> None:
    """Put back characters lost to a bad decode, one string at a time (#78).

    The letter is gone from the file, so someone has to supply it. Measured
    against the real Shelf, the volumes Libris can ask account for 3 of 57
    damaged strings - the rest are plain to a reader (`Po Ch?-i` is Po Chü-i)
    and to nothing else. So this shows each damaged string and takes the
    correction from you, offering the volume's answer as the default in the few
    cases it fits.

    An empty answer leaves that string alone. Nothing is written that still
    carries a replacement character, and nothing is written without your typing
    it: guessing at an author's name is the silent wrongness ADR 0003 refuses.

    Filenames are left alone unless you pass --rename, which gives each note the
    name its frontmatter says it should have and points the wikilinks at it. It
    asks per note, and it refuses a note whose frontmatter is still damaged,
    because the name it would write would carry the lost character too.

    The rename takes the spelling from the frontmatter rather than asking again,
    so a filename ends up saying exactly what the note says. Where the filename
    carries more than the frontmatter does - an author's dates, an alternative
    spelling - that extra text is not carried across, which is why it shows the
    new name and waits for an answer (#78).
    """
    import questionary

    vault_path = _require_vault_path()
    # Through `inspect_shelf` rather than `find_encoding_damage`, which has no
    # way to say a note could not be read: a locked note with damage in it was
    # left out, and the Shelf reported as having none (#168 review).
    report = inspect_shelf(vault_path)
    damaged = report.encoding_damage
    if report.unreadable:
        typer.echo(
            f"{len(report.unreadable)} note(s) could not be read, so were not "
            "checked for lost characters:"
        )
        for path in report.unreadable:
            typer.echo(f"  {path.name}")
        typer.echo("")
    if not damaged:
        typer.echo(
            "No note it could read has lost a character."
            if report.unreadable
            else "No note has lost a character."
        )
        return

    in_place = [note for note in damaged if note.repairable_in_place]
    typer.echo(
        f"{len(damaged)} note(s) have lost a character; {len(in_place)} have "
        "damage outside the filename, which is what this repairs.\n"
    )

    client = GoogleBooksClient()
    repaired = untouched = 0
    damaged_writes: list[str] = []

    for damage in in_place[: limit or None]:
        typer.echo(f"{damage.path.name}")

        if not damage.writable:
            # The whole note: nothing can be written to one whose frontmatter is
            # missing or will not parse, so prompting for any of it took answers
            # that were then thrown away. Asked of the report rather than read
            # off one marker, because a note with no frontmatter carries no
            # marker at all (#129 second and third reviews).
            typer.echo(
                "  it has no frontmatter a repair can write to, so it needs "
                "repairing by hand. Left alone.\n"
            )
            untouched += 1
            continue

        promptable = {
            name: values for name, values in damage.fields.items() if name != "filename"
        }
        if not promptable:
            typer.echo("  Nothing here can be written. Left alone.\n")
            untouched += 1
            continue

        suggestions, why_not = _suggestions_for(damage, client)
        if why_not:
            typer.echo(f"  {why_not}; the spelling has to come from you.")

        fields: list[FieldRepair] = []
        body: list[FieldRepair] = []
        for name, values in promptable.items():
            # Counted before the prompt, so a skipped string still takes its
            # place and a later twin's answer lands on that twin.
            seen: dict[str, int] = {}
            for value in values:
                occurrence = seen.get(value, 0)
                seen[value] = occurrence + 1
                suggested = suggestions.get((name, value, occurrence))
                typer.echo(f"  {name}: {_excerpt_damage(value)}")
                if suggested:
                    typer.echo(f"    the volume says: {_excerpt_damage(suggested)}")

                default = suggested or value
                while True:
                    typed = questionary.text(
                        "    corrected (empty to leave it):",
                        default=default,
                    ).ask()
                    answer = (typed or "").strip()
                    corrected = accept_correction(value, answer)
                    # Accepted, skipped with an empty answer, or left as offered -
                    # the original string, or after a refusal the answer that came
                    # back prefilled: all final. Only an answer that changed what
                    # was offered and still carries a lost character is asked
                    # again. Compared with the original string alone, Enter on a
                    # prefilled refused answer was refused for ever (#130 review).
                    if (
                        corrected is not None
                        or not answer
                        or answer in (value, default.strip())
                    ):
                        break
                    # Refused, then asked again with the reader's own answer
                    # filled in, so only the missed letter needs fixing. Refused
                    # silently, a half-fixed `Benito P?rez Galdos` was reported
                    # "left alone" as though skipped, and read as a command that
                    # did not work (user report).
                    typer.echo(
                        "    still has a lost character: "
                        f"{_excerpt_damage(answer)} - fix it, or answer empty "
                        "to leave it."
                    )
                    default = answer

                if corrected is None:
                    continue
                repair_item = FieldRepair(name, value, corrected, occurrence)
                (body if name == "body" else fields).append(repair_item)

        if not fields and not body:
            typer.echo("  Left alone. Nothing written.\n")
            untouched += 1
            continue

        try:
            applied = apply_encoding_repair(
                EncodingRepair(damage=damage, fields=fields, body=body)
            )
        except (BookNotFound, FrontmatterUnreadable) as exc:
            typer.echo(f"  {exc} Nothing was written to it.\n")
            untouched += 1
            continue
        except OSError as exc:
            # There, but locked or denied. Raised, it ended the repair for every
            # note after it, answers already typed included (#167).
            typer.echo(
                f"  {could_not_access(exc, damage.path.name)}. "
                "Nothing was written to it.\n"
            )
            untouched += 1
            continue
        except NoteWriteFailed as exc:
            # Neither repaired nor left alone: it may be half-written (#166
            # review).
            typer.echo(f"  {exc}\n")
            damaged_writes.append(damage.path.name)
            continue

        if not applied:
            # Counted as repaired, this reported a write that never happened
            # (#129 review).
            typer.echo(
                "  Nothing written: the note no longer holds what was reported.\n"
            )
            untouched += 1
            continue

        # What was written, not what was asked: an answer for a string fixed by
        # hand since the report was built changes nothing (#129 second review).
        typer.echo(f"  Repaired {applied} string(s).\n")
        repaired += 1

    typer.echo(f"Repaired {repaired} note(s); left {untouched} alone.")
    if damaged_writes:
        typer.echo(
            f"{len(damaged_writes)} may be damaged - a write failed partway and "
            "could not be undone. Check them, or restore them from a backup:"
        )
        for name in damaged_writes:
            typer.echo(f"  {name}")
    renames = [note for note in damaged if note.touches_filename]
    if not renames:
        return

    if rename:
        typer.echo(
            f"\n{len(renames)} have damage in the filename. Renaming rewrites the "
            "wikilinks pointing at a note, so each is shown before it is asked:"
        )
        _rename_damaged_filenames(renames, vault_path)
        return

    typer.echo(
        f"{len(renames)} still have damage in the filename. Renaming rewrites "
        "the wikilinks pointing at a note, so it is not done unless asked for - "
        "re-run with --rename to do it now:"
    )
    # Named, not only counted: #78 asks for the notes wanting a rename to be
    # recorded, and a count cannot be acted on (#129 fifth review).
    for note in renames:
        typer.echo(f"  {note.path.name}")


@app.command()
def export(
    # Named for what it is, so the parameter cannot be mistaken for the field
    # once called `format` (ADR 0038). The flag the user types is unchanged.
    output_format: str = typer.Option(
        "json", "--format", "-f", help="json (lossless) or csv (a spreadsheet view)"
    ),
    out: str | None = typer.Option(
        None, "--out", help="Write to this file instead of printing it"
    ),
    no_bodies: bool = typer.Option(
        False, "--no-bodies", help="Leave each note's own writing out of the JSON"
    ),
) -> None:
    """Write the Library out as JSON or CSV (#12).

    JSON is the lossless shape: every field a note carries, and its body unless
    you pass --no-bodies. CSV is a view for a spreadsheet - the fields the
    Library models, one column each - and never carries a body, because a
    spreadsheet of someone's reading notes is not what it is for.

    Dates are written as ISO-8601 strings in both. The same field holds a date
    object on some notes and a string on others, depending on who wrote it, and
    an export has to settle on one (#143).
    """
    # Imported here rather than at the top: only this command needs them, and
    # every command pays for what `cli` imports before Typer has chosen one
    # (#106).
    import csv
    import io

    chosen = output_format.strip().lower()
    if chosen not in ("json", "csv"):
        # Named rather than defaulted quietly: an export that silently wrote
        # something other than what was asked for is worse than no export.
        typer.echo(f"No such format: {output_format!r}. Use json or csv.")
        raise typer.Exit(code=1)

    vault_path = _require_vault_path()

    if chosen == "json":
        export = export_notes(vault_path, include_bodies=not no_bodies)
        rendered = json.dumps(export.rows, indent=2, ensure_ascii=False)
    else:
        # Bodies are not fetched here, and that is about cost rather than
        # safety: `csv_view` keeps only the modelled fields, so a body would
        # not reach the output anyway. What it saves is the *second* read of
        # each note - parsing the frontmatter already reads every file once -
        # measured at 8 reads against 4 for a four-note Shelf (#144 review).
        export = export_notes(vault_path, include_bodies=False)
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(MODELLED_FIELDS))
        writer.writeheader()
        writer.writerows(csv_view(export.rows))
        rendered = buffer.getvalue()

    if out:
        out_path = Path(out).expanduser()
        # newline="" rather than `write_text`, which leaves newline=None and
        # translates every "\n" to os.linesep on the way out. `csv` has already
        # written its own "\r\n", so that second translation produced "\r\r\n"
        # and a blank line between every record - 6,148 lines for 3,073 books.
        # `csv.DictReader` skips those blanks and reports the file as fine,
        # which is how it survived a parser-based test; a spreadsheet shows
        # them. The same translation is why `markdown._encode_with_newline`
        # exists (#100).
        with out_path.open("w", encoding="utf-8", newline="") as handle:
            handle.write(rendered)
            # JSON has no terminator of its own, so a file written from it ends
            # mid-line while the same JSON printed to the terminal ends with
            # one. The same request through two routes should not produce two
            # different files - the argument that settled the CSV ending, and
            # it applies here too (#144 review). CSV needs nothing: `csv`
            # terminates its last record itself.
            if chosen == "json":
                handle.write("\n")
        typer.echo(f"{len(export.rows)} note(s) written to {out_path}")
        _report_export_gaps(export)
        return

    if chosen == "csv":
        # Handed over as bytes, which `click.echo` writes to the binary stream
        # untranslated. As text, stdout translates every "\n" it is given, and
        # `csv` has already written "\r\n" - so its terminators came out doubled
        # (#144 review). Rewriting "\r\n" to "\n" first fixed the terminators
        # but also rewrote any line break inside a quoted cell, and on Linux,
        # where nothing translates it back, changed the value. As bytes there
        # is nothing to fix: the terminal gets exactly what --out writes, on
        # every platform. No newline is added - `csv` ended its last record.
        typer.echo(rendered.encode("utf-8"), nl=False)
    else:
        # JSON escapes its line breaks inside strings, so a text stream's
        # translation touches only the layout, and ends with the newline a text
        # stream should.
        typer.echo(rendered)
    _report_export_gaps(export)


def _report_export_gaps(export: ShelfExport) -> None:
    """Name anything an export could not carry, on stderr.

    An export is offered as a backup, so one missing a note or a body has to say
    so rather than pass for complete. Written to stderr so that it never lands
    inside the JSON or CSV on stdout, which is the export itself.

    Args:
        export: What `export_notes` returned.
    """
    if export.unreadable:
        typer.echo(
            f"{len(export.unreadable)} file(s) could not be read as a Book Note "
            f"and are not in this export: {', '.join(export.unreadable)}",
            err=True,
        )
    if export.bodies_unread:
        typer.echo(
            f"{len(export.bodies_unread)} note(s) exported without their body, "
            f"which could not be read back: {', '.join(export.bodies_unread)}",
            err=True,
        )


@app.command()
def duplicates():
    """Find and report duplicate books in the vault."""
    vault_path = _require_vault_path()

    # Parsed once, then handed to both. Each of these read the whole Shelf
    # itself, and `find_duplicate_candidates` called `find_duplicates` again
    # inside, so this command made three passes over 3,073 notes to answer one
    # question - 85% of its time, by cProfile (#107).
    notes = read_shelf_notes(vault_path)
    by_path = {note.path: note for note in notes}
    groups = find_duplicates(vault_path, notes)

    if not groups:
        typer.echo("No duplicates found.")
    else:
        typer.echo(f"Found {len(groups)} group(s) of duplicates:\n")
    for i, group in enumerate(groups, 1):
        typer.echo(f"Group {i}:")
        for path in group:
            # From the notes already parsed above, not read again. Parsing each
            # reported duplicate a second time here meant the one-pass claim
            # held only on a Shelf with no duplicates to report - which is the
            # Shelf it was measured on (#139 review).
            note = by_path.get(path)
            fm = note.frontmatter if note is not None else read_frontmatter(path)
            isbn = fm.get("isbn") if fm else None
            gid = fm.get("google_books_id") if fm else None
            details = []
            if isbn:
                details.append(f"ISBN: {isbn}")
            if gid:
                details.append(f"Google ID: {gid}")
            detail_str = f" ({', '.join(details)})" if details else ""
            typer.echo(f"  - {path.name}{detail_str}")
        typer.echo()

    candidates = find_duplicate_candidates(vault_path, notes)
    if candidates:
        typer.echo(f"\n{len(candidates)} duplicate candidate(s) need a person:")
        typer.echo(
            "  One title contains the other, which is a judgement rather than a "
            "fact.\n  Nothing here is merged without an answer."
        )
        for first, second in candidates:
            typer.echo(f"\n  {first.title}")
            typer.echo(f"  {second.title}")
            typer.echo(f"    {first.path.name}")
            typer.echo(f"    {second.path.name}")
        typer.echo(
            '\n  Two different books? Record it and it will not be offered again:\n  libris distinct "<first note>.md" "<second note>.md"'
        )

    # Said rather than left silent: a report that stops naming a pair reads the
    # same whether someone settled it or it was never found (#142).
    settled = find_settled_candidates(vault_path, notes)
    if settled:
        typer.echo(
            f"\n{len(settled)} pair(s) recorded as two books are not offered again."
        )


@app.command()
def distinct(
    first: str = typer.Argument(
        ..., help="Filename of one Book Note, e.g. 'Dune - Frank Herbert.md'"
    ),
    second: str = typer.Argument(..., help="Filename of the other Book Note"),
) -> None:
    """Record that two Book Notes are different books.

    `libris duplicates` offers pairs whose titles look like one book with a
    subtitle, and some are two books - a companion volume, a sequel. Recording
    the answer writes each note's Libris ID into the other's `distinct_from`,
    so the pair is not offered again, after a rename or a merge (#142).
    """
    vault_path = _require_vault_path()
    books = _books_on_the_shelf(vault_path)
    paths = [_note_on_the_shelf(vault_path, name, books) for name in (first, second)]

    try:
        notes = [BookNote.read(path) for path in paths]
    except FileNotFoundError as exc:
        typer.echo(f"{Path(exc.filename or '').name} is gone. Nothing recorded.")
        raise typer.Exit(code=1) from None
    except OSError as exc:
        # Locked or unreadable by permissions, which is a message rather than a
        # traceback (#164 review).
        typer.echo(
            f"{Path(exc.filename or '').name} could not be read "
            f"({exc.strerror or exc}). Nothing recorded."
        )
        raise typer.Exit(code=1) from None
    for path, note in zip(paths, notes):
        if note is None:
            typer.echo(f"{path.name} has no readable frontmatter. Nothing recorded.")
            raise typer.Exit(code=1)

    try:
        record = record_two_books(notes[0], notes[1])
    except NotTwoNotes as exc:
        typer.echo(f"{exc} Nothing recorded.")
        raise typer.Exit(code=1) from None
    except (NoteChanged, FrontmatterUnreadable) as exc:
        typer.echo(f"{exc} Nothing recorded.")
        raise typer.Exit(code=1) from None
    except FileNotFoundError:
        typer.echo(f"{paths[0].name} is gone. Nothing recorded.")
        raise typer.Exit(code=1) from None
    except OSError as exc:
        typer.echo(
            f"{paths[0].name} could not be written ({exc.strerror or exc}). "
            "Nothing recorded."
        )
        raise typer.Exit(code=1) from None
    except NoteWriteFailed as exc:
        # Not "nothing recorded": the note may be half-written (#166 review).
        typer.echo(str(exc))
        raise typer.Exit(code=1) from None

    if not record.written:
        typer.echo(f"Already recorded: {first} and {second} are two books.")
        return
    typer.echo(f"Recorded: {first} and {second} are two books.")
    if record.one_sided:
        typer.echo(
            f"  {record.one_sided}. The pair is still settled - {paths[0].name} "
            "records it - but only that note says so."
        )


@app.command()
def merge(
    auto: bool = typer.Option(
        False,
        "--auto",
        help="Auto-merge duplicates when ISBN and Google ID match (no conflicts)",
    ),
    decisions: str | None = typer.Option(
        None,
        "--decisions",
        help="Apply an exported duplicate review (JSON) instead of prompting",
    ),
    allow_conflicts: bool = typer.Option(
        False,
        "--allow-conflicts",
        help="With --decisions, merge even when the reader's own values disagree",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="With --decisions, report what would happen and write nothing",
    ),
):
    """Merge duplicate books in the vault.

    Without --auto: Interactive mode where you choose which books to merge.
    With --auto: Automatically merge books when ISBN + Google ID match and no metadata conflicts exist.
    """
    vault_path = _require_vault_path()

    if decisions is not None:
        _merge_from_decisions(vault_path, Path(decisions), allow_conflicts, dry_run)
        return
    groups = find_duplicates(vault_path)

    if not groups:
        typer.echo("No duplicates found.")
        return

    # Below the two early returns, so `--decisions` and a Shelf with no
    # duplicates never load the prompt stack. Above the loop rather than beside
    # the two `confirm` calls inside it, which are in a branch per group.
    import questionary

    total_merged = 0

    for group_idx, group in enumerate(groups, 1):
        typer.echo(f"\n{'=' * 60}")
        typer.echo(f"Duplicate Group {group_idx} ({len(group)} books)")
        typer.echo(f"{'=' * 60}")

        # Showing the group and choosing its primary both read its notes, so they
        # are guarded as one step: a note vanishing here skips the group with
        # nothing merged, rather than ending the command. Each pair below guards
        # its own merge (#128, #131 second review).
        try:
            # Display group members
            for path in group:
                fm = read_frontmatter(path)
                title = fm.get("title", "Unknown") if fm else "Unknown"
                status = fm.get("status", "Unknown") if fm else "Unknown"
                isbn = fm.get("isbn") if fm else None
                gid = fm.get("google_books_id") if fm else None
                details = [f"Status: {status}"]
                if isbn:
                    details.append(f"ISBN: {isbn}")
                if gid:
                    details.append(f"Google ID: {gid}")
                typer.echo(f"  {path.name}")
                typer.echo(f"    {title} | {' | '.join(details)}")

            if len(group) < 2:
                continue

            # Pick the most complete book as primary; merge others into it
            primary = get_primary_book(group[0], group[1])
            for candidate in group[2:]:
                primary = get_primary_book(primary, candidate)
            secondaries = [p for p in group if p != primary]
        except FileNotFoundError:
            typer.echo(
                "  A note of this group is gone - moved or removed while merge ran. "
                "Group skipped; nothing merged."
            )
            continue
        except OSError as exc:
            # There, but locked or denied. Outside the per-pair handler, so it
            # ended the command before any later group was merged (#165).
            typer.echo(
                f"  {failed_note_name(exc, 'A note of this group')} could not be read "
                f"({exc.strerror or exc}). Group skipped; nothing merged."
            )
            continue

        typer.echo(f"\n  Primary (keeper): {primary.name}")

        for secondary in secondaries:
            typer.echo(f"\n  Merging {secondary.name} into {primary.name}...")

            try:
                # Taken before the merge reads the pair, and per secondary: the
                # primary is rewritten by each merge in turn, so one fingerprint
                # for the group would refuse every merge after the first (#132).
                # The secondary is fingerprinted too - it is deleted at the end
                # of this, and a deletion destroys an edit rather than
                # overwriting it (#133 review).
                primary_fingerprint = note_fingerprint(primary)
                secondary_fingerprint = note_fingerprint(secondary)

                if auto:
                    can_merge, reason, merge_result = check_auto_merge(
                        primary, secondary
                    )
                    if not can_merge:
                        typer.echo(f"    Skipped: {reason}")
                        continue

                    merged_fm, merged_body, _ = merge_result
                    if _write_merge(
                        primary,
                        secondary,
                        merged_fm,
                        merged_body,
                        primary_fingerprint,
                        secondary_fingerprint,
                    ):
                        typer.echo("    Auto-merged successfully")
                        total_merged += 1
                else:
                    merged_fm, merged_body, conflicts = merge_two_books(
                        primary, secondary, allow_conflicts=False
                    )

                    if conflicts:
                        typer.echo("    Conflicts detected:")
                        for conflict in conflicts:
                            typer.echo(
                                f"      {conflict.field}: '{conflict.primary_value}' vs '{conflict.secondary_value}'"
                            )
                        confirm = questionary.confirm(
                            "    Proceed with merge (keeping primary's conflicting values)?",
                            default=False,
                        ).ask()
                        if not confirm:
                            typer.echo("    Skipped by user")
                            continue

                        merged_fm, merged_body, _ = merge_two_books(
                            primary, secondary, allow_conflicts=True
                        )
                    else:
                        confirm = questionary.confirm(
                            f"    No conflicts. Merge {secondary.name} into {primary.name}?",
                            default=True,
                        ).ask()
                        if not confirm:
                            typer.echo("    Skipped by user")
                            continue

                    if _write_merge(
                        primary,
                        secondary,
                        merged_fm,
                        merged_body,
                        primary_fingerprint,
                        secondary_fingerprint,
                    ):
                        typer.echo("    Merged successfully")
                        total_merged += 1
            except FileNotFoundError:
                # A note of the pair moved or was removed before the merge was
                # read. The write and the delete handle their own vanished notes
                # in `_write_merge`, so reaching here means nothing was written
                # (#128, #131 review).
                typer.echo(
                    f"    {primary.name} or {secondary.name} is gone - moved or "
                    "removed before the merge was read. Nothing merged; nothing "
                    "deleted."
                )
                continue
            except OSError as exc:
                # Locked or denied before the merge was read - `_write_merge`
                # handles its own - so nothing was written. Said, rather than
                # left to the bare "Error:" below (#165).
                typer.echo(
                    f"    {failed_note_name(exc, 'A note of the pair')} could not be "
                    f"read ({exc.strerror or exc}). Nothing merged; nothing deleted."
                )
                continue
            except NoteWriteFailed:
                # `_write_merge` said what happened. The primary may be damaged,
                # so nothing more of this group is merged into it (#166 second
                # review).
                typer.echo(
                    f"  {primary.name} may be damaged, so the rest of this group "
                    "was left alone."
                )
                break
            except Exception as e:
                typer.echo(f"    Error: {e}")
                continue

    typer.echo(f"\nMerge complete: {total_merged} duplicate(s) merged")


def _write_merge(
    primary: Path,
    secondary: Path,
    merged_fm: dict,
    merged_body: str,
    expected_sha256: str | None = None,
    secondary_sha256: str | None = None,
) -> bool:
    """Write a merged note, then delete its secondary, reporting a note gone.

    The write and the delete are handled apart, because a note vanishing at each
    means something different. One handler caught both, and so called a merge
    whose secondary was already gone "nothing merged" when the merged note had
    been written (#131 review).

    Args:
        primary: The note the merge keeps.
        secondary: The note merged into it, deleted once the merge is written.
        merged_fm: The merged frontmatter.
        merged_body: The merged body.
        expected_sha256: The primary's fingerprint when the merge read it. A
            primary edited since - the reader answers a conflict prompt in that
            gap - is left alone and its secondary kept (#132).
        secondary_sha256: The secondary's fingerprint when the merge read it.
            Checked before anything is written, so a secondary edited in that
            same gap ends the merge rather than being deleted with writing the
            merged note never saw (#133 review).

    Returns:
        True when the merged note was written, including when the secondary was
        not where it was by the time it was to be deleted - which it reports as
        not deleted, since it may have been moved. False when the primary was
        gone, so nothing was written and nothing deleted.

    Raises:
        NoteWriteFailed: If writing the primary failed partway and it could not
            be put back. Reported here; the caller must merge nothing more into
            it.
    """
    if secondary_sha256 is not None:
        try:
            verify_note_unchanged(secondary, secondary_sha256)
        except NoteChanged:
            # Checked before the write, so this ends the merge with both notes as
            # they stand, rather than after the primary has been rewritten.
            typer.echo(
                f"    {secondary.name} changed while the merge was being decided. "
                "Nothing merged; nothing deleted."
            )
            return False
        except FileNotFoundError:
            # Gone after the merge read it, not before. Left to the command's
            # own handler, this was reported as gone "before the merge was
            # read", which is untrue and says nothing about what was written
            # (#133 review).
            typer.echo(
                f"    {secondary.name} is gone - moved or removed while the merge "
                "was being decided. Nothing merged; nothing deleted."
            )
            return False
        except OSError as exc:
            typer.echo(
                f"    {secondary.name} could not be read ({exc.strerror or exc}). "
                "Nothing merged; nothing deleted."
            )
            return False
    try:
        write_merged_book(
            primary,
            merged_fm,
            merged_body,
            expected_sha256,
            secondary_path=secondary,
        )
    except FileNotFoundError:
        # Moved or removed after the merge was worked out. The write refuses
        # rather than recreating it, and the secondary is kept (#128).
        typer.echo(
            f"    {primary.name} is gone - moved or removed mid-merge. "
            "Nothing merged; nothing deleted."
        )
        return False
    except NoteChanged:
        # Edited after the merge read it. The merged text was worked out from
        # what the note said before the edit, so writing it would discard the
        # edit - and delete the secondary in exchange for it (#132).
        typer.echo(
            f"    {primary.name} changed while the merge was being decided. "
            "Nothing merged; nothing deleted."
        )
        return False
    except OSError as exc:
        # Read-only or locked, or failed partway and was put back: either way
        # the primary is as it was. A bare "Error:" said nothing of what was
        # left (#165).
        typer.echo(
            f"    {primary.name} could not be written ({exc.strerror or exc}). "
            "Nothing merged; nothing deleted."
        )
        return False
    except NoteWriteFailed as exc:
        # Failed partway and could not be put back. The secondary is kept, so
        # what it said survives (#166 review). Raised on, not returned as False:
        # False lets the group go on merging into this primary (#166 second
        # review).
        typer.echo(f"    {exc} {secondary.name} was kept; the merge did not complete.")
        raise
    try:
        delete_secondary_file(secondary, secondary_sha256)
    except NoteChanged:
        # Edited between the check above and this instant. The merged note is
        # written, so the merge happened, but the secondary now holds writing the
        # merge never saw: it is kept rather than deleted (#133 review).
        typer.echo(
            f"    Merged into {primary.name}, but {secondary.name} changed just "
            "before it was deleted, so it was kept. Its newer writing is not in "
            "the merged note - `libris doctor` will show the pair."
        )
    except FileNotFoundError:
        # The merged note is written, so this merge is done - but a missing path
        # cannot tell a deleted secondary from a moved one. A moved copy is still
        # on the Shelf, carrying the merged note's identity, so it is not
        # reported as gone (#131 second review).
        typer.echo(
            f"    Merged into {primary.name}, but {secondary.name} was not where it "
            "was, so it was not deleted. If it was moved rather than removed, a "
            "copy remains - `libris doctor` will show it."
        )
    except OSError as exc:
        # Locked or read-only. The merged note is written, so the merge happened
        # and counts; reported as a bare "Error:", it counted nothing (#165).
        typer.echo(
            f"    Merged into {primary.name}, but {secondary.name} could not be "
            f"deleted ({exc.strerror or exc}), so it was kept - `libris doctor` "
            "will show the pair."
        )
    return True


_DECISION_LABELS = {
    "merged": "Merged",
    "would_merge": "Would merge",
    "recorded": "Two books",
    "would_record": "Would record as two books",
    "skipped": "Left alone",
    "conflicted": "Needs you",
    "drifted": "Moved on",
}


def _merge_from_decisions(
    vault_path: Path, path: Path, allow_conflicts: bool, dry_run: bool = False
) -> None:
    """Apply a duplicate review exported from the review page."""
    if not path.exists():
        typer.echo(f"No such decisions file: {path}")
        raise typer.Exit(code=1)

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        typer.echo(f"Could not read {path.name}: {exc}")
        raise typer.Exit(code=1) from None

    records = payload.get("decisions") if isinstance(payload, dict) else payload
    if not isinstance(records, list):
        typer.echo(f"{path.name} holds no decisions.")
        raise typer.Exit(code=1)

    verb = "Planning" if dry_run else "Applying"
    typer.echo(f"{verb} {len(records)} decision(s) for {vault_path}...")
    outcomes = apply_decisions(
        vault_path, records, allow_conflicts=allow_conflicts, dry_run=dry_run
    )

    counts: dict[str, int] = {}
    for outcome in outcomes:
        status = outcome.status.value
        counts[status] = counts.get(status, 0) + 1
        if status != "skipped":
            typer.echo(f"  {_DECISION_LABELS[status]}: {outcome.detail}")

    typer.echo("")
    for status in (
        "merged",
        "would_merge",
        "recorded",
        "would_record",
        "conflicted",
        "drifted",
        "skipped",
    ):
        if counts.get(status):
            typer.echo(f"  {_DECISION_LABELS[status]}: {counts[status]}")

    if dry_run and (counts.get("would_merge") or counts.get("would_record")):
        typer.echo("\nDry run. Nothing written. Re-run without --dry-run to apply.")

    if counts.get("conflicted"):
        typer.echo(
            "\nA pair that needs you disagrees about something only you can settle -"
            "\na rating, a status, when you read it. Merge those with `libris merge`."
        )


@app.command(name="import")
def import_cmd(
    file: str = typer.Argument(..., help="Path to the import file (JSON or CSV)"),
    fmt: str | None = typer.Option(
        None, "--format", "-f", help=f"Import format ({', '.join(SUPPORTED_FORMATS)})"
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Actually create/update notes (default is dry-run)"
    ),
    limit: int = typer.Option(
        0, "--limit", "-n", help="Process only the first N entries (0 = all)"
    ),
):
    """Import books from a JSON or CSV file into your vault.

    By default, runs in dry-run mode showing what would happen.
    Use --apply to actually create and update notes.
    """
    file_path = Path(file).expanduser().resolve()
    if not file_path.exists():
        typer.echo(f"File not found: {file_path}")
        raise typer.Exit(code=1)

    vault_path = _require_vault_path()
    if not vault_path.exists():
        typer.echo(f"Vault path does not exist: {vault_path}")
        raise typer.Exit(code=1)

    try:
        result = run_import(
            file_path, vault_path, apply=apply, format_name=fmt, limit=limit
        )
    except (ValueError, OSError) as e:
        # A note that cannot be written is reported per book in the summary
        # below, not here: earlier books may already be written (#170).
        typer.echo(f"Error: {e}")
        raise typer.Exit(code=1)

    mode_label = "Import" if apply else "Dry run"
    typer.echo(f"\n{mode_label} complete:")
    typer.echo(
        f"  {len(result.new_books)} new book(s) {'added' if apply else 'would be added'}"
    )
    typer.echo(
        f"  {len(result.updated_books)} existing book(s) {'updated' if apply else 'would be updated'}"
    )
    typer.echo(
        f"  {len(result.skipped_books)} duplicate(s) already up-to-date (skipped)"
    )

    if result.new_books:
        preview_count = min(len(result.new_books), 20)
        typer.echo(
            f"\n{'Added' if apply else 'New'} books (showing {preview_count} of {len(result.new_books)}):"
        )
        for book in result.new_books[:preview_count]:
            authors_str = ", ".join(book.authors)
            typer.echo(f"  + {book.title} by {authors_str}")
        if len(result.new_books) > preview_count:
            typer.echo(f"  ... and {len(result.new_books) - preview_count} more")

    if result.updated_books:
        typer.echo(f"\n{'Updated' if apply else 'Would update'}:")
        for book, path, updates in result.updated_books:
            update_desc = ", ".join(updates)
            typer.echo(f"  ~ {path.name} ({update_desc})")

    if result.unapplied_books:
        # Due an update and not given it - unparseable, gone, or not accessible.
        # Said apart from the up-to-date duplicates, which they are not (#168
        # review).
        typer.echo(
            f"\nCould not be updated ({len(result.unapplied_books)}) - unreadable "
            "frontmatter, moved, or not accessible:"
        )
        for _book, path in result.unapplied_books:
            typer.echo(f"  ! {path.name}")

    if result.damaged_books:
        typer.echo(
            f"\nMay be damaged ({len(result.damaged_books)}) - a write failed "
            "partway and could not be undone. Check them, or restore them from a "
            "backup:"
        )
        for _book, path in result.damaged_books:
            typer.echo(f"  ! {path.name}")

    if result.uncreated_books:
        # Kept out of the "added" count: an import goes on past a note it could
        # not create, and says which (#170).
        typer.echo(f"\nCould not be added ({len(result.uncreated_books)}):")
        for book, reason in result.uncreated_books:
            typer.echo(f"  ! {book.title} by {', '.join(book.authors)} - {reason}")

    if result.unreadable_notes:
        # The duplicate check could not see these, so nothing new was created:
        # any book it found no match for may be one of them (#168 review).
        typer.echo(
            f"\n{len(result.unreadable_notes)} note(s) on the Shelf could not be "
            "read, so could not be checked for a match:"
        )
        for path in result.unreadable_notes:
            typer.echo(f"  ! {path.name}")

    if result.unparseable_notes:
        # A note whose frontmatter an edit broke may be any of the books
        # matched against nothing, just as an unreadable one may (#212).
        typer.echo(
            f"\n{len(result.unparseable_notes)} file(s) on the Shelf have "
            "frontmatter that will not parse, so could not be checked for a match:"
        )
        for path in result.unparseable_notes:
            typer.echo(f"  ! {path.name}")

    if result.held_books:
        typer.echo(
            f"{len(result.held_books)} book(s) matched no note and were not "
            f"{'added' if apply else 'counted as new'} - each may be one of "
            "those notes. Fix them and run the import again:"
        )
        for book in result.held_books:
            typer.echo(f"  ? {book.title} by {', '.join(book.authors)}")

    if not apply and (result.new_books or result.updated_books):
        typer.echo("\nRun with --apply to execute these changes.")


@app.command()
def migrate(
    apply: bool = typer.Option(
        False, "--apply", help="Write the changes (a dry run by default)"
    ),
    limit: int = typer.Option(
        3, "--limit", "-n", help="How many diffs to print (0 for all)"
    ),
    out: str | None = typer.Option(
        None, "--out", help="Write the full diff to this file for review"
    ),
    formats: bool = typer.Option(
        False,
        "--formats",
        help="Migrate only the format field, leaving every other field alone",
    ),
    isbn: bool = typer.Option(
        False,
        "--isbn",
        help="Restore the leading zero on a short ISBN, leaving every other field alone",
    ),
):
    """Migrate the Shelf to the canonical Book Note shape.

    A dry run by default: summarises what would change, prints a sample of
    diffs, and writes nothing. Review the diff before using --apply.
    """
    vault_path = _require_vault_path()
    if not vault_path.exists():
        typer.echo(f"Shelf does not exist: {vault_path}")
        raise typer.Exit(code=1)

    typer.echo(f"Planning migration for {vault_path}...")
    if formats and isbn:
        typer.echo("Choose one of --formats or --isbn; they migrate different fields.")
        raise typer.Exit(code=1)

    if isbn:
        plans = plan_isbn_migration(vault_path)
    elif formats:
        plans = plan_format_migration(vault_path)
    else:
        plans = plan_migration(vault_path)
    changing = [plan for plan in plans if plan.changed]

    change_counts: dict[str, int] = {}
    for plan in plans:
        for change in plan.changes:
            label = change.split(";")[0]
            change_counts[label] = change_counts.get(label, 0) + 1

    typer.echo(f"\n{len(plans)} notes planned, {len(changing)} would change.\n")
    for label, count in sorted(change_counts.items(), key=lambda kv: -kv[1]):
        typer.echo(f"  {count:5d}  {label}")

    flagged = [plan for plan in plans if plan.warnings]
    if flagged:
        typer.echo(f"\n{len(flagged)} notes need a look:")
        for plan in flagged[:20]:
            typer.echo(f"  {plan.path.name}: {'; '.join(plan.warnings)}")

    if out:
        out_path = Path(out).expanduser()
        out_path.write_text("".join(plan.diff() for plan in changing), encoding="utf-8")
        typer.echo(f"\nFull diff written to {out_path}")

    shown = changing if limit == 0 else changing[:limit]
    for plan in shown:
        typer.echo("")
        typer.echo(plan.diff())

    if not apply:
        typer.echo(
            f"\nDry run. Nothing written. Re-run with --apply to migrate "
            f"{len(changing)} notes."
        )
        return

    if not flagged and not changing:
        typer.echo("Nothing to do.")
        return

    import questionary

    confirm = questionary.confirm(
        f"Rewrite {len(changing)} notes in {vault_path}?", default=False
    ).ask()
    if not confirm:
        typer.echo("Cancelled. Nothing written.")
        return

    outcome = apply_migration(plans)
    typer.echo(f"Migrated {outcome.written} notes.")
    if outcome.gone:
        # Planned, then moved or removed before the migration reached them. Not
        # recreated from their plans, and said, rather than left for the reader
        # to find by counting (#128).
        typer.echo(
            f"{outcome.gone} could not be written: moved or removed while migrating."
        )
    if outcome.changed:
        # Edited between being planned and being written - the reader was shown
        # the diffs and the migration waited here, which is exactly when an
        # Obsidian save or a sync lands. Their plans describe text those notes no
        # longer hold, so they are left alone and named apart from the notes that
        # left the Shelf (#132).
        typer.echo(
            f"{outcome.changed} changed since they were planned and were left "
            "alone. Re-run the migration to plan them again."
        )
    if outcome.unopened:
        # Locked, read-only or denied. Named, since each needs something done
        # to it outside Libris before a re-run can reach it (#167).
        typer.echo(
            f"{len(outcome.unopened)} could not be read or written, and were "
            "left as they were:"
        )
        for path in outcome.unopened:
            typer.echo(f"  {path.name}")
    if outcome.damaged:
        typer.echo(
            f"{len(outcome.damaged)} may be damaged - a write failed partway and "
            "could not be undone. Check them, or restore them from a backup:"
        )
        for path in outcome.damaged:
            typer.echo(f"  {path.name}")


if __name__ == "__main__":
    app()


# Names that mean this machine but are not addresses. Everything else is
# decided by the address itself, so the whole 127.0.0.0/8 range and ::1 count.
_LOOPBACK_HOSTNAMES = frozenset({"localhost"})


def _is_loopback(host: str) -> bool:
    """Check whether a host binds this machine only.

    Binding anything else exposes the Shelf to the network with only a bearer
    token in front of it, so the CLI refuses it without an explicit flag. The
    check is done on the parsed address rather than an allowlist of literals,
    so 127.0.0.2 is correctly treated as loopback and does not push someone
    towards --allow-remote to do something safe.

    Args:
        host: The interface the daemon was asked to bind.

    Returns:
        True if the host reaches only this machine.
    """
    if host.lower() in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Interface to bind."),
    port: int = typer.Option(8787, "--port", help="Port to listen on."),
    show_token: bool = typer.Option(
        False,
        "--show-token",
        help="Print the bearer token the extension needs, and exit.",
    ),
    reload: bool = typer.Option(
        False, "--reload", help="Restart on source changes, for development."
    ),
    allow_remote: bool = typer.Option(
        False, "--allow-remote", help="Allow binding an interface other than loopback."
    ),
) -> None:
    """Run the local daemon that the browser extension talks to."""
    if show_token:
        typer.echo(ensure_server_token())
        return

    if not _is_loopback(host) and not allow_remote:
        typer.echo(
            f"Refusing to bind {host}: a bearer token is the only thing guarding the Shelf."
        )
        typer.echo(
            "Pass --allow-remote if you intend to expose it beyond this machine."
        )
        raise typer.Exit(1)

    try:
        from . import server
    except ImportError:
        typer.echo("The server extra is not installed, so `libris serve` cannot run.")
        typer.echo("Install it with: uv sync --extra server")
        typer.echo("or, outside this repo: uv tool install 'libris[server]'")
        raise typer.Exit(1) from None

    if not is_vault_configured():
        # Checked here rather than left to _require_vault_path so the message
        # names the daemon's problem: it has nothing to serve. #55 starts it
        # from a scheduled task, where nobody is watching for a traceback.
        typer.echo("No Shelf is configured, so the daemon has nothing to serve.")
        typer.echo("Set one with: libris config --vault <path>")
        raise typer.Exit(1)

    ensure_server_token()
    typer.echo(f"Libris daemon listening on http://{host}:{port}")
    typer.echo("Run `libris serve --show-token` for the token the extension needs.")
    server.run(host=host, port=port, reload=reload)


def _report_left_out(report: PushReport) -> None:
    """Name every note a push could not send, so none is missed in silence."""
    if report.without_id:
        typer.echo(f"\n{len(report.without_id)} note(s) have no Libris ID:")
        for path in report.without_id:
            typer.echo(f"  {path.name}")
        typer.echo("  `libris migrate` gives each one.")
    if report.unreadable:
        typer.echo(f"\n{len(report.unreadable)} note(s) could not be read:")
        for path in report.unreadable:
            typer.echo(f"  {path.name}")
    if report.unparseable:
        typer.echo(
            f"\n{len(report.unparseable)} file(s) have frontmatter that will not parse:"
        )
        for path in report.unparseable:
            typer.echo(f"  {path.name}")
    if report.not_storable:
        typer.echo(
            f"\n{len(report.not_storable)} note(s) Cosmos cannot hold as written:"
        )
        for path, reason in report.not_storable:
            typer.echo(f"  {path.name}: {reason}")


@app.command()
def sync(
    endpoint: str | None = typer.Option(
        None,
        "--endpoint",
        envvar="LIBRIS_COSMOS_ENDPOINT",
        help="The Cosmos account to push to. Defaults to `libris config`'s.",
    ),
    database: str = typer.Option(
        "libris", "--database", envvar="LIBRIS_COSMOS_DATABASE"
    ),
    allow_deletions: bool = typer.Option(
        False,
        "--allow-deletions",
        help="Delete however many notes left the Shelf, rather than stopping "
        "at a number that looks like a missing drive.",
    ),
    log: Path | None = typer.Option(
        None,
        "--log",
        help="Append everything this run says to a file instead of the console, "
        "for a run nobody is watching.",
    ),
) -> None:
    """Push the Shelf to the remote Library in Cosmos.

    Pushes the Book Notes that changed since the last sync, deletes the remote
    copy of any that left the Shelf, and rebuilds the word counts searches are
    weighed by. Signs in as whoever `DefaultAzureCredential` finds - `az login`
    on a PC. Exits non-zero if anything was left out, so an unattended run is
    noticed.
    """
    if log is None:
        _sync(endpoint, database, allow_deletions)
        return
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as out:
        out.write(f"\n== libris sync {time.strftime('%Y-%m-%d %H:%M:%S')} ==\n")
        out.flush()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                _sync(endpoint, database, allow_deletions)
            except typer.Exit as stop:
                out.write(f"Exit {stop.exit_code}.\n")
                raise
            except Exception:
                # A crash nobody is watching for has to land in the log, or the
                # task just reports a failure code and the reason is lost.
                traceback.print_exc(file=out)
                out.write("Exit 1 (crashed).\n")
                raise
        out.write("Exit 0.\n")


def _sync(endpoint: str | None, database: str, allow_deletions: bool) -> None:
    try:
        from azure.core.exceptions import AzureError
    except ImportError:
        typer.echo("The sync extra is not installed, so `libris sync` cannot run.")
        typer.echo("Install it with: uv sync --extra sync")
        typer.echo("or, outside this repo: uv tool install 'libris[sync]'")
        raise typer.Exit(1) from None

    endpoint = endpoint or get_cosmos_endpoint()
    if not endpoint:
        typer.echo("No Cosmos endpoint is set. Set one with:")
        typer.echo(
            "  libris config --cosmos-endpoint https://<account>.documents.azure.com"
        )
        raise typer.Exit(1)
    vault_path = _require_vault_path()

    try:
        books, counts, queued = connect_container(
            endpoint, database, BOOKS, WORD_COUNTS, INTENTS
        )
        # The account and database together: the state recorded for one says
        # nothing about what another holds.
        target = f"{endpoint}#{database}"
        # Intents first, so a note one writes goes up in this same sync - but
        # never into a Shelf that looks like a missing drive, where the note
        # would vanish when the drive came back and its Intent never be tried
        # again (#211 review). They wait, and the push below refuses and says
        # why. Asked to delete regardless, the person has said the Shelf is
        # really there.
        if not allow_deletions and shelf_looks_missing(
            vault_path, books, target=target
        ):
            typer.echo("Nothing queued remotely was applied: the next sync tries.")
            intents = None
        else:
            intents = _apply_intents(vault_path, queued)
        # Before the push, so a push that refuses still leaves the note saying
        # what did not apply - and never instead of the push (ADR 0013).
        note_written = intents is None or _update_sync_note(vault_path, queued, intents)
        report = push_shelf(
            vault_path,
            books,
            counts,
            target=target,
            allow_mass_deletion=allow_deletions,
        )
    except SyncRefused as refused:
        _report_id_collisions(refused.collisions)
        typer.echo(
            "\nNothing was pushed. The remote would keep one note per Libris ID, "
            "so it would hold fewer books than the Shelf (ADR 0033)."
        )
        raise typer.Exit(1) from None
    except DeletionsRefused as refused:
        if refused.scanned_empty:
            typer.echo(
                f"The Shelf at {vault_path} holds none of the notes the remote "
                "Library holds."
            )
        typer.echo(
            f"Sync would delete {refused.deleting} of the {refused.held} notes "
            "the remote Library holds, which looks more like a missing or "
            "half-synced drive than books you removed."
        )
        typer.echo("Nothing was pushed or deleted.")
        typer.echo("If they really are gone, run: libris sync --allow-deletions")
        raise typer.Exit(1) from None
    except SyncInProgress:
        typer.echo("Another `libris sync` is running on this PC. Nothing was pushed.")
        typer.echo("It finishes the job; run this again afterwards if you need to.")
        raise typer.Exit(1) from None
    except CountsNotRebuilt as error:
        typer.echo(f"The notes were pushed, but the word counts were not: {error}")
        typer.echo("Remote searches rank against the old counts until a sync succeeds.")
        raise typer.Exit(1) from None
    except AzureError as error:
        typer.echo(f"Cosmos refused the sync: {error}")
        raise typer.Exit(1) from None

    if report.repushed_all:
        typer.echo(
            "Words are split differently since the last sync, so every note "
            "the Shelf could send was pushed again."
        )
        if not report.complete:
            # Some documents were kept rather than replaced, so the old split
            # version stands and the re-push is not finished (#195 review).
            typer.echo(
                "The re-push is not finished: the notes named below keep their "
                "old copies, and the next sync tries again."
            )
    typer.echo(
        f"Pushed {report.pushed} note(s) to Cosmos; {report.unchanged} unchanged, "
        f"{report.deleted} deleted."
    )
    if (
        report.without_id
        or report.unreadable
        or report.unparseable
        or report.not_storable
    ):
        _report_left_out(report)
        # Not "cannot find": a note pushed before it became unreadable or
        # unstorable keeps its last copy remotely (#195 review).
        typer.echo(
            "\nUntil these are pushed, the remote Library holds either nothing "
            "for them or the copy from the last sync that sent them."
        )
    if report.deletions_held:
        typer.echo(
            f"\n{report.deletions_held} note(s) have left the Shelf but were not "
            "deleted from the remote: a note that could not be read or parsed "
            "might be one of them. The next sync that reads every note deletes "
            "them."
        )
    if (
        not report.complete
        or not note_written
        or (intents is not None and intents.waiting)
    ):
        raise typer.Exit(1)


def _apply_intents(vault_path: Path, container: Container) -> IntentReport | None:
    """Apply what remote Surfaces queued, and say what became of it.

    None when the account has no `intents` container: one deployed before
    remote writes existed. The push still runs, since nothing can have queued.
    """
    from azure.core.exceptions import AzureError

    try:
        report = apply_pending(vault_path, container)
    except AzureError as error:
        if getattr(error, "status_code", None) != 404:
            raise
        typer.echo(
            "The remote Library has no intents container, so nothing queued "
            "remotely was applied. `terraform apply` in infra/ creates it."
        )
        return None

    for settled in report.applied:
        done = "Updated" if settled.kind == "update" else "Added"
        typer.echo(f"{done} {settled.title} ({settled.libris_id}), queued remotely.")
    for settled in report.absorbed:
        typer.echo(
            f"Already held: {settled.title} ({settled.libris_id}); the queued "
            "add was absorbed."
        )
    if report.rejected:
        typer.echo(f"\n{len(report.rejected)} queued change(s) were rejected:")
        for settled in report.rejected:
            typer.echo(f"  {settled.title}: {settled.reason}")
    if report.waiting:
        typer.echo(
            f"\n{len(report.waiting)} queued change(s) could not be applied yet, "
            "and the next sync tries again:"
        )
        for settled in report.waiting:
            typer.echo(f"  {settled.title}: {settled.reason}")
    return report


def _update_sync_note(
    vault_path: Path, container: Container, report: IntentReport
) -> bool:
    """Rewrite the note beside the Shelf; False when it could not be (#178).

    A note that could not be written is reported and the push goes ahead: the
    rejections are still on the remote, and the next sync writes them.
    """
    from azure.core.exceptions import AzureError

    from .sync_note import NoteRefused, update_note

    try:
        note = update_note(vault_path, container, report)
    except (NoteRefused, OSError, AzureError) as error:
        typer.echo(f"\nThe note listing what did not apply was not updated: {error}")
        return False
    if note.acknowledged:
        typer.echo(
            f"{len(note.acknowledged)} rejected change(s) ticked in {note.path.name} "
            "were acknowledged."
        )
    if note.changed_while_writing:
        # Not "listed": the note holds what the last sync wrote, not this one's
        # rejections. Not written, as far as the exit code goes (#219 review).
        typer.echo(
            f"\n{note.path.name} changed while sync was writing it, so it was "
            f"left as it is. {note.rejected} rejected change(s) will be listed "
            "there by the next sync."
        )
        return False
    if note.rejected:
        typer.echo(f"{note.rejected} rejected change(s) are listed in {note.path}.")
    return True


@app.command()
def mcp() -> None:
    """Run the MCP server an agent drives, over stdio.

    Speaks JSON-RPC on stdin and stdout, so it is started by an MCP client
    rather than by hand. Register it with:

        uv run --directory <repo> libris mcp

    which always runs the working tree - `libris` on PATH is a `uv tool`
    snapshot that goes stale silently, and a server registered once and spawned
    daily is where that hides longest.
    """
    try:
        from . import mcp_server
    except ImportError:
        # Written to stderr: stdout is the protocol channel, and a stray line on
        # it corrupts the first message rather than being seen by anyone.
        typer.echo(
            "The mcp extra is not installed, so `libris mcp` cannot run.", err=True
        )
        typer.echo("Install it with: uv sync --extra mcp", err=True)
        typer.echo("or, outside this repo: uv tool install 'libris[mcp]'", err=True)
        raise typer.Exit(1) from None

    if not is_vault_configured():
        # Unlike `libris serve`, this starts anyway. An MCP client shows a server
        # that exited as a connection failure and puts the reason on a stderr
        # nobody reads, so the tools report the problem instead - to the person
        # who can fix it, in the conversation where it came up.
        typer.echo(
            "No Shelf is configured; the tools will say so until one is set.",
            err=True,
        )

    mcp_server.run()
