"""Import books from external sources (currently Audible JSON) into the vault."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .api import UNKNOWN_AUTHOR, BookCandidate
from .markdown import (
    BookNote,
    FrontmatterUnreadable,
    NoteNameTaken,
    NoteWriteFailed,
    TemplateSyntaxInMetadata,
    create_book_note,
    list_books,
    set_frontmatter_fields,
)
from .matching import normalize_for_match
from .note_format import validate_field_value


@dataclass
class ImportBook:
    """A book from an import source, paired with how that source says it was read.

    The candidate carries what the source knows about the book; status and how it
    are reading state and travel separately, because they are not metadata about
    the book itself.
    """

    candidate: BookCandidate
    status: str  # "Read", "To Read", "Reading"
    consumed_via: list[str] = field(
        default_factory=list
    )  # see note_format.CONSUMED_VIA_VALUES
    source_format: str = ""

    @property
    def title(self) -> str:
        """The candidate's title."""
        return self.candidate.title

    @property
    def authors(self) -> list[str]:
        """The candidate's authors."""
        return self.candidate.authors


def parse_audible_json(path: Path) -> List[ImportBook]:
    """Parse an Audible library JSON export into ImportBook instances."""
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("Expected a JSON array of book objects")

    books: List[ImportBook] = []
    for entry in data:
        title = entry.get("title", "").strip()
        if not title:
            continue

        author_str = entry.get("author", "").strip()
        authors = (
            [a.strip() for a in author_str.split(",") if a.strip()]
            if author_str
            else [UNKNOWN_AUTHOR]
        )

        finished = entry.get("finished", "").strip().lower() == "yes"
        status = "Read" if finished else "To Read"

        books.append(
            ImportBook(
                candidate=BookCandidate(title=title, authors=authors, source="audible"),
                status=status,
                consumed_via=["Audiobook"],
                source_format="audible-json",
            )
        )

    return books


SUPPORTED_FORMATS = {
    "audible-json": parse_audible_json,
}


def detect_format(path: Path) -> Optional[str]:
    """Auto-detect the import file format based on extension and content."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "audible-json"
    # Future: inspect CSV header for Goodreads vs StoryGraph
    return None


def parse_import_file(
    path: Path, format_name: Optional[str] = None
) -> List[ImportBook]:
    """Parse an import file, auto-detecting format if not specified."""
    if not path.exists():
        raise FileNotFoundError(f"Import file not found: {path}")

    if format_name is None:
        format_name = detect_format(path)

    if format_name is None:
        raise ValueError(
            f"Cannot detect format for {path.name}. "
            f"Use --format with one of: {', '.join(SUPPORTED_FORMATS)}"
        )

    parser = SUPPORTED_FORMATS.get(format_name)
    if parser is None:
        raise ValueError(
            f"Unknown format: {format_name}. Supported: {', '.join(SUPPORTED_FORMATS)}"
        )

    return parser(path)


def _build_vault_index(
    vault_path: Path,
    unreadable: list[Path] | None = None,
    unparseable: list[Path] | None = None,
) -> dict[tuple[str, str], BookNote]:
    """Build an index of Book Notes keyed by normalized (title, first_author).

    Args:
        vault_path: The Shelf to index.
        unreadable: Collects the notes that are on the Shelf but could not be
            read, when given. The index cannot say what they hold, so it is
            incomplete while any are listed (#168 review).
        unparseable: Collects the files that were read but whose frontmatter
            will not parse, when given. Incomplete in the same way: one may be
            a Book Note an edit broke (#212).

    Returns:
        A mapping from normalized title and first author to the Book Note. Notes
        without a title or an author cannot be matched and are left out.
    """
    index: dict[tuple[str, str], BookNote] = {}
    for book_path in list_books(vault_path):
        try:
            note = BookNote.read(book_path)
        except FileNotFoundError:
            # Listed, then gone. Not on the Shelf, so nothing to match against.
            continue
        except OSError:
            # There, but locked or denied. Raised, it ended the import before
            # any book was looked at (#168 review).
            if unreadable is not None:
                unreadable.append(book_path)
            continue
        if note is None:
            if unparseable is not None:
                unparseable.append(book_path)
            continue
        if note.title is None or note.first_author is None:
            continue

        key = (normalize_for_match(note.title), normalize_for_match(note.first_author))
        index[key] = note

    return index


@dataclass
class ImportResult:
    """Tracks the outcome of an import operation."""

    new_books: List[ImportBook] = field(default_factory=list)
    updated_books: List[Tuple[ImportBook, Path, List[str]]] = field(
        default_factory=list
    )
    skipped_books: List[ImportBook] = field(default_factory=list)
    # Due an update that could not be written: unparseable, gone, or not
    # accessible. Counted as skipped, a locked note read as one already up to
    # date (#168 review).
    unapplied_books: List[Tuple[ImportBook, Path]] = field(default_factory=list)
    # Due an update whose write failed partway and could not be put back.
    damaged_books: List[Tuple[ImportBook, Path]] = field(default_factory=list)
    # New books whose note could not be created, each with why. Kept out of
    # `new_books`, which a summary reports as added (#170).
    uncreated_books: List[Tuple[ImportBook, str]] = field(default_factory=list)
    # Notes on the Shelf that could not be read, so could not be matched.
    unreadable_notes: List[Path] = field(default_factory=list)
    # Files on the Shelf whose frontmatter will not parse, so could not be
    # matched either (#212).
    unparseable_notes: List[Path] = field(default_factory=list)
    # Books that matched no note while some notes could not be read or parsed.
    # Any of them may be one of those notes, so none is created: a second note
    # for a Book is the harm a duplicate check exists to prevent (#168 review).
    held_books: List[ImportBook] = field(default_factory=list)


def _check_duplicate(
    book: ImportBook,
    vault_index: dict[tuple[str, str], BookNote],
) -> Optional[Tuple[Path, Dict, List[str]]]:
    """Check if an import book matches an existing vault entry.

    Returns (path, frontmatter, list_of_updates_needed) if a duplicate is
    found that should be updated, or (path, frontmatter, []) if the
    duplicate is already up-to-date. Returns None if no duplicate.
    """
    first_author = book.authors[0] if book.authors else None
    if first_author is None:
        return None

    key = (normalize_for_match(book.title), normalize_for_match(first_author))
    note = vault_index.get(key)
    if note is None:
        return None

    fm = note.frontmatter
    updates: List[str] = []

    existing_status = fm.get("status", "")
    if existing_status == "To Read" and book.status == "Read":
        updates.append("status")

    existing_consumed_via = fm.get("consumed_via")
    if not existing_consumed_via and book.consumed_via:
        updates.append("consumed_via")

    return (note.path, fm, updates)


def _apply_updates(path: Path, book: ImportBook, updates: List[str]) -> bool:
    """Apply field updates to an existing vault note.

    Args:
        path: The Book Note to update.
        book: The imported book carrying the new values.
        updates: Which fields to apply.

    Returns:
        True when the note was updated, False when its frontmatter could not be
        read, it is not UTF-8, or the note was gone by the time it was written -
        in which case nothing was written to it.

    Raises:
        InvalidFieldValue: If the status is not one the Library defines.
    """
    changes: dict[str, object] = {}
    if "status" in updates:
        # Checked before the note is opened, so a bad value refuses the whole
        # update rather than surfacing halfway through it. Status only: an
        # import's consumed_via has never been validated here, and this change is
        # about how the fields land, not which values are allowed.
        validate_field_value("status", book.status)
        changes["status"] = book.status
    if "consumed_via" in updates:
        changes["consumed_via"] = book.consumed_via
    if not changes:
        return True

    # Every field in one write. Status and consumed_via used to be two writes, so a
    # note that moved or became unreadable between them kept the status and was
    # reported as skipped - a partial import described as none (#127 review).
    # `set_frontmatter_fields` also carries the body across untouched (#99) and
    # never recreates a note that has gone.
    try:
        set_frontmatter_fields(path, changes)
    except (FrontmatterUnreadable, OSError):
        # Report the note as untouched rather than guessing at its shape. There
        # is deliberately no regex fallback for broken YAML: consumed_via is a list
        # (ADR 0017), and a line-level substitution would write a Python repr and
        # strand the block items below it, turning a note we could not parse into
        # one nobody can. An import run writes many notes and must not stop on
        # one it cannot read, nor on one moved after the Shelf was scanned, nor
        # on one locked or read-only - `OSError`, which a gone note's
        # `FileNotFoundError` is one kind of (#167).
        return False
    return True


def run_import(
    path: Path,
    vault_path: Path,
    apply: bool = False,
    format_name: Optional[str] = None,
    limit: int = 0,
) -> ImportResult:
    """Run the import process: parse, detect duplicates, optionally write.

    Returns an ImportResult with categorized books regardless of apply mode.
    """
    books = parse_import_file(path, format_name)
    if limit > 0:
        books = books[:limit]

    result = ImportResult()
    vault_index = _build_vault_index(
        vault_path, result.unreadable_notes, result.unparseable_notes
    )

    for book in books:
        dup = _check_duplicate(book, vault_index)

        if dup is None and (result.unreadable_notes or result.unparseable_notes):
            result.held_books.append(book)
        elif dup is None:
            if apply:
                overrides = (
                    {"consumed_via": book.consumed_via} if book.consumed_via else None
                )
                # An import must not stop on one note, as it does not for an
                # update (#168): earlier books are already written, and a run
                # that ends here never reports them (#170). `NoteNameTaken` is
                # an `OSError`; `NoteWriteFailed` is not, and its message says
                # a partial note may be left.
                try:
                    create_book_note(
                        book.candidate,
                        vault_path,
                        status=book.status,
                        overrides=overrides,
                    )
                except (
                    NoteNameTaken,
                    NoteWriteFailed,
                    TemplateSyntaxInMetadata,
                ) as exc:
                    # Their messages say what happened and what to do.
                    result.uncreated_books.append((book, str(exc)))
                    continue
                except OSError as exc:
                    result.uncreated_books.append((book, exc.strerror or str(exc)))
                    continue
            result.new_books.append(book)
        else:
            dup_path, _, updates = dup
            if updates:
                if apply:
                    # Caught here rather than in `_apply_updates`, which answers
                    # only whether the note is untouched: this one may not be,
                    # and an import must not stop on one note (#168 review).
                    try:
                        applied = _apply_updates(dup_path, book, updates)
                    except NoteWriteFailed:
                        result.damaged_books.append((book, dup_path))
                        continue
                    if not applied:
                        result.unapplied_books.append((book, dup_path))
                        continue
                result.updated_books.append((book, dup_path, updates))
            else:
                result.skipped_books.append(book)

    return result
