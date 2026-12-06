import os
import sys
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from statistics import median

import pytest

from libris.api import BookCandidate
from libris.markdown import (
    compute_canonical_filename,
    create_book_note,
    list_books,
    read_frontmatter,
    rename_book_file,
    sanitize_filename,
    standardize_title,
    update_frontmatter_from_book,
    update_wikilinks_in_vault,
)
from libris.note_format import mint_libris_id


def test_sanitize_filename():
    assert sanitize_filename("Title: With Colon") == "Title With Colon"
    assert sanitize_filename("Title / With / Slash") == "Title With Slash"


def test_create_book_note(tmp_path):
    book = BookCandidate(
        title="Test Book",
        authors=["Author One"],
        isbn="1234567890",
        pages=100,
        published_on="2023",
        google_books_id="xyz",
        cover="http://example.com/thumb.jpg",
        categories=["Test"],
        description="A test description",
    )

    file_path = create_book_note(book, tmp_path)
    assert file_path.exists()
    assert "Test Book - Author One.md" in file_path.name

    content = file_path.read_text()
    assert "title: Test Book" in content
    assert "authors:\n  - Author One" in content
    assert "> [!abstract]- Description" in content
    assert "> A test description" in content


def test_create_book_note_never_replaces_a_file_under_its_name(tmp_path):
    # Given a note already at the name a new one would take
    from libris.markdown import NoteNameTaken

    book = BookCandidate(title="Dune", authors=["Frank Herbert"])
    taken = tmp_path / "Dune - Frank Herbert.md"
    taken.write_text("---\ntitle: Dune\n---\n\nMy own notes.\n", encoding="utf-8")
    before = taken.read_bytes()

    # When a note is created for the book anyway, as a caller that skipped the
    # duplicate check would
    with pytest.raises(NoteNameTaken) as raised:
        create_book_note(book, tmp_path)

    # Then the file is untouched, and the refusal names it. It was replaced,
    # and the reader's writing with it (#169).
    assert taken.read_bytes() == before
    assert taken.name in str(raised.value)
    assert isinstance(raised.value, FileExistsError)


def _fill_disk_while_creating(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    meanwhile: Callable[[], None] = lambda: None,
) -> None:
    """Make the next create of `path` fail partway, as a full disk does.

    Args:
        monkeypatch: The test's monkeypatch fixture.
        path: The note whose write fails.
        meanwhile: Run after part of the note is written and before the failure
            is raised, for what another process does in that gap.
    """
    real_open = Path.open

    class _FullDisk:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

        def fileno(self):
            return self._handle.fileno()

        def flush(self):
            self._handle.flush()

        def write(self, data):
            self._handle.write(data[:5])
            self._handle.flush()
            meanwhile()
            raise OSError(28, "No space left on device")

    def _open(self, mode="r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        return _FullDisk(handle) if self == path and "x" in mode else handle

    monkeypatch.setattr(Path, "open", _open)


def test_create_note_leaves_no_partial_note_when_the_write_fails(tmp_path, monkeypatch):
    # Given a disk that fills while the new note is written
    from libris.markdown import create_note

    path = tmp_path / "Dune - Frank Herbert.md"
    _fill_disk_while_creating(monkeypatch, path)

    # When the note is created
    with pytest.raises(OSError):
        create_note(path, "---\ntitle: Dune\n---\n\nBody.\n")

    # Then nothing is left at its name: a truncated note would read as a damaged
    # one, and would take the name the next attempt needs
    assert not path.exists()


def test_a_failed_create_that_cannot_be_undone_says_the_note_may_be_partial(
    tmp_path, monkeypatch, lock_note
):
    # Given a disk that fills while the new note is written, and a sync client
    # that locks the note the moment it is closed
    from libris.markdown import NoteWriteFailed, create_note

    path = tmp_path / "Dune - Frank Herbert.md"
    lock_note(path, deletes=True)
    _fill_disk_while_creating(monkeypatch, path)

    # When the note is created
    with pytest.raises(NoteWriteFailed) as raised:
        create_note(path, "---\ntitle: Dune\n---\n\nBody.\n")

    # Then the failure says a partial note may be there, under its name, rather
    # than passing for an OSError every Surface reports as "nothing was added"
    # (#193 review)
    assert path.exists()
    assert raised.value.path == path
    assert path.name in str(raised.value)
    assert "partial note" in str(raised.value)
    assert not isinstance(raised.value, OSError)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows refuses to rename a file another handle holds open",
)
def test_a_failed_create_never_removes_a_note_put_at_its_name_meanwhile(
    tmp_path, monkeypatch
):
    # Given a sync client that moves the half-written note aside and puts its
    # own note at the name, while the disk fills
    from libris.markdown import NoteWriteFailed, create_note

    path = tmp_path / "Dune - Frank Herbert.md"
    conflict = tmp_path / "Dune (conflict).md"

    def _sync_client_swaps_it():
        path.rename(conflict)
        path.write_text("My own notes.\n", encoding="utf-8")

    _fill_disk_while_creating(monkeypatch, path, meanwhile=_sync_client_swaps_it)

    # When the create fails
    with pytest.raises(NoteWriteFailed) as raised:
        create_note(path, "---\ntitle: Dune\n---\n\nBody.\n")

    # Then the note now at the name is not the one cleaned up (#193 review). An
    # unconditional removal deleted it.
    assert path.read_text(encoding="utf-8") == "My own notes.\n"
    # And the partial copy, moved aside, is not passed off as nothing written:
    # an OSError here reached every Surface as "Nothing was added"
    assert conflict.exists()
    assert "another name" in str(raised.value)


def test_create_book_note_with_overrides(tmp_path):
    """Test that overrides dict sets frontmatter fields."""
    book = BookCandidate(
        title="Override Book",
        authors=["Author Two"],
        isbn="0987654321",
        pages=200,
        published_on="2024",
        google_books_id="abc",
        cover=None,
        categories=["Fiction"],
        description=None,
    )

    # Given overrides for format, rating, and referred_by
    overrides = {
        "consumed_via": "Audiobook",
        "rating": 4,
        "referred_by": "A Friend",
    }

    # When creating a book note with overrides
    file_path = create_book_note(book, tmp_path, overrides=overrides)

    # Then the overrides appear in frontmatter
    content = file_path.read_text(encoding="utf-8")
    assert "consumed_via:\n  - Audiobook" in content
    assert "rating: ★★★★☆" in content
    assert "referred_by: A Friend" in content


def test_create_book_note_overrides_status(tmp_path):
    """Test that status in overrides takes precedence over the status parameter."""
    book = BookCandidate(
        title="Status Book",
        authors=["Author Three"],
        isbn="1111111111",
        pages=150,
        published_on="2025",
        google_books_id="def",
        cover=None,
        categories=[],
        description=None,
    )

    # Given status override that differs from default
    overrides = {"status": "Reading"}

    # When creating with default status but an override
    file_path = create_book_note(book, tmp_path, status="To Read", overrides=overrides)

    # Then the override wins
    content = file_path.read_text()
    assert "status: Reading" in content


def test_create_book_note_invalid_override_raises(tmp_path):
    """Test that an unknown override key raises ValueError."""
    import pytest

    book = BookCandidate(
        title="Bad Override",
        authors=["Author Four"],
        isbn="2222222222",
        pages=50,
        published_on="2020",
        google_books_id="ghi",
        cover=None,
        categories=[],
        description=None,
    )

    # When passing an invalid frontmatter key
    # Then a ValueError is raised
    with pytest.raises(ValueError, match="Unknown frontmatter field"):
        create_book_note(book, tmp_path, overrides={"nonexistent_field": "value"})


def test_update_book_status(tmp_path):
    file_path = tmp_path / "test.md"
    file_path.write_text("---\ntitle: Test\nstatus: To Read\n---\n")

    from libris.markdown import update_book_status

    update_book_status(file_path, "Reading")

    content = file_path.read_text()
    assert "status: Reading" in content
    assert "status: To Read" not in content


def test_update_book_status_leaves_the_body_alone(tmp_path):
    # Given a Book Note whose body quotes the word the frontmatter key uses -
    # a reader writing about the book, which is what a note is for
    file_path = tmp_path / "body_says_status.md"
    file_path.write_text(
        """---
title: Test
status: To Read
---

## Notes
The narrator's status: unreliable, and gloriously so.
Compare status: the sequel, which drops the device.
""",
        encoding="utf-8",
    )

    # When the status is updated
    from libris.markdown import update_book_status

    update_book_status(file_path, "Reading")

    # Then the frontmatter carries the new status and the reader's own
    # sentences survive verbatim
    content = file_path.read_text(encoding="utf-8")
    assert read_frontmatter(file_path)["status"] == "Reading"
    assert "The narrator's status: unreliable, and gloriously so." in content
    assert "Compare status: the sequel, which drops the device." in content


def test_update_book_status_refuses_a_note_it_cannot_parse(tmp_path):
    # Given a file with no frontmatter block at all
    import pytest

    file_path = tmp_path / "no_frontmatter.md"
    original = "Just a body, mentioning status: somewhere.\n"
    file_path.write_text(original, encoding="utf-8")

    # When its status is updated
    # Then it is refused rather than rewritten - this is the write path for one
    # field, not the place to rebuild a broken note
    from libris.markdown import FrontmatterUnreadable, update_book_status

    with pytest.raises(FrontmatterUnreadable):
        update_book_status(file_path, "Reading")
    assert file_path.read_text(encoding="utf-8") == original


def test_rewriting_a_note_that_is_not_there_creates_nothing(tmp_path):
    # Given a path where no note is
    from libris.markdown import rewrite_note

    gone = tmp_path / "Dune - Frank Herbert.md"

    # When it is rewritten
    # Then it refuses rather than creating it. A rewrite changes a note that
    # exists; bringing one into being is a different act (#127 review).
    with pytest.raises(FileNotFoundError):
        rewrite_note(gone, "---\ntitle: Dune\n---\n")
    assert not gone.exists()


def test_rewriting_a_note_keeps_its_line_endings_and_drops_the_old_tail(tmp_path):
    # Given a CRLF note longer than what replaces it
    from libris.markdown import rewrite_note

    path = tmp_path / "Dune.md"
    path.write_bytes(b"---\r\ntitle: Dune\r\n---\r\n\r\nA long body that will go.\r\n")

    # When it is rewritten with shorter text written in LF
    rewrite_note(path, "---\ntitle: Dune\n---\n")

    # Then the note's own ending is kept and nothing of the old text survives.
    # Writing in place over a longer file leaves its tail unless it is cut off.
    assert path.read_bytes() == b"---\r\ntitle: Dune\r\n---\r\n"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows refuses to remove a file another handle holds open",
)
def test_a_note_removed_while_it_is_rewritten_is_reported_not_written(
    tmp_path, monkeypatch
):
    # Given a note that is unlinked while the rewrite holds it open, which POSIX
    # permits - the bytes then go to a file no name reaches
    from libris import markdown

    path = tmp_path / "Dune.md"
    path.write_bytes(b"---\ntitle: Dune\n---\n")
    real = markdown.os.path.samestat

    def _removed_once_checked(first, second):
        # After the check that the path still names the open file, and before
        # the write: the one instant that check cannot see.
        same = real(first, second)
        path.unlink()
        return same

    monkeypatch.setattr(markdown.os.path, "samestat", _removed_once_checked)

    # When it is rewritten
    # Then the write is reported as reaching nothing, rather than as a success
    # nobody can ever read back - and the note is not recreated
    with pytest.raises(FileNotFoundError):
        markdown.rewrite_note(path, "---\ntitle: Dune\nstatus: Read\n---\n")
    assert not path.exists()


# Line endings are asserted on bytes throughout. `read_text` applies universal
# newline translation, so a test that reads a note back as text cannot tell CRLF
# from LF and would pass against the bug it is meant to pin (#100).
_CRLF_NOTE = (
    b"---\r\ntitle: A Book\r\nstatus: To Read\r\nlibris_id: lb-2026-0001\r\n---\r\n"
    b"\r\n# A Book\r\n\r\nSome thoughts.\r\n"
)
_LF_NOTE = _CRLF_NOTE.replace(b"\r\n", b"\n")


def _endings(raw: bytes) -> tuple[int, int]:
    """Count (CRLF, bare LF) in a note's bytes."""
    crlf = raw.count(b"\r\n")
    return crlf, raw.count(b"\n") - crlf


@pytest.mark.parametrize(
    "note,expected",
    [(_CRLF_NOTE, "crlf"), (_LF_NOTE, "lf")],
    ids=["crlf-note", "lf-note"],
)
def test_a_write_keeps_the_line_endings_the_note_already_had(tmp_path, note, expected):
    # Given a note stored with one kind of line ending
    from libris.markdown import (
        ensure_frontmatter_fields,
        set_frontmatter_fields,
        update_book_status,
    )

    for name, write in [
        ("set_frontmatter", lambda p: set_frontmatter_fields(p, {"status": "Reading"})),
        ("update_status", lambda p: update_book_status(p, "Reading")),
        ("repair_pass", ensure_frontmatter_fields),
    ]:
        path = tmp_path / f"{expected}_{name}.md"
        path.write_bytes(note)

        # When libris writes to it
        write(path)

        # Then it still uses the endings it arrived with, whatever the platform
        crlf, bare_lf = _endings(path.read_bytes())
        if expected == "crlf":
            assert bare_lf == 0, f"{name} introduced bare LF into a CRLF note"
            assert crlf > 0
        else:
            assert crlf == 0, f"{name} converted an LF note to CRLF"
            assert bare_lf > 0


def test_a_created_note_uses_obsidians_line_ending_on_every_platform(tmp_path):
    # Given no note yet - and, on Windows, a platform whose own ending is CRLF
    from libris.markdown import create_note

    path = tmp_path / "new.md"

    # When Libris creates one
    create_note(path, "---\ntitle: A Book\n---\n\n# A Book\n")

    # Then it is written in LF, as Obsidian would save it, so its first save
    # there changes nothing (#255)
    crlf, bare_lf = _endings(path.read_bytes())
    assert crlf == 0
    assert bare_lf > 0


def test_a_note_with_no_line_in_it_is_rewritten_in_obsidians_line_ending(tmp_path):
    # Given a note holding no line ending to keep
    from libris.markdown import note_newline

    path = tmp_path / "empty.md"
    path.write_bytes(b"")

    # When Libris asks which ending to write it with
    # Then it is Obsidian's, not the platform's (#255)
    assert note_newline(path) == "\n"


def test_create_note_never_doubles_a_carriage_return(tmp_path):
    # Given content that already carries CRLF itself - the shape that produced
    # \r\r\n across 1,345 notes when the platform added its own translation on
    # top (see migrate.plan_format_note_migration)
    from libris.markdown import create_note

    path = tmp_path / "crlf.md"

    # When a note is created from it
    create_note(path, "---\r\ntitle: A Book\r\n---\r\n\r\nBody.\r\n")

    # Then no line ends in two carriage returns, and every line ends one way
    raw = path.read_bytes()
    assert b"\r\r" not in raw
    assert raw.count(b"\r\n") in (0, raw.count(b"\n"))


# A body whose first element is an indented code block - four spaces is how
# Markdown marks one without a fence, so losing them turns the first line into a
# paragraph and leaves the rest as code (#99).
_INDENTED_BODY = """
    from libris import shelf
    shelf.index_for(vault)

A note about the snippet above.
"""


def test_ensure_frontmatter_fields_keeps_the_body_indented(tmp_path):
    # Given a note whose body opens with an indented code block, and enough
    # missing fields that the repair pass will rewrite it
    file_path = tmp_path / "indented.md"
    file_path.write_text(
        "---\ntitle: A Book\nstatus: To Read\n---\n" + _INDENTED_BODY,
        encoding="utf-8",
    )

    # When the repair pass runs, as `libris cleanup` runs it over every note
    from libris.markdown import ensure_frontmatter_fields

    updated, _ = ensure_frontmatter_fields(file_path)

    # Then the code block is still a code block
    assert updated
    body = file_path.read_text(encoding="utf-8").split("\n---\n", 1)[1]
    assert body == _INDENTED_BODY


def test_update_frontmatter_from_book_keeps_the_body_indented(tmp_path):
    # Given the same note, missing the fields a candidate would fill
    file_path = tmp_path / "indented_enrich.md"
    file_path.write_text(
        "---\ntitle: A Book\nauthors: null\nisbn: null\n---\n" + _INDENTED_BODY,
        encoding="utf-8",
    )

    # When enrichment fills them from a candidate
    from libris.markdown import update_frontmatter_from_book

    changed = update_frontmatter_from_book(
        file_path,
        BookCandidate(title="A Book", authors=["An Author"], isbn="9780000000001"),
    )

    # Then the reader's code block survives the write
    assert changed
    body = file_path.read_text(encoding="utf-8").split("\n---\n", 1)[1]
    assert body == _INDENTED_BODY


# --- a rewrite never recreates a note removed while it ran (#128) -----------


def _removed_while_rendering(monkeypatch, path):
    """Remove `path` when YAML is rendered - between a rewrite's read and write."""
    import yaml

    real_dump = yaml.dump

    def _dump(*args, **kwargs):
        path.unlink(missing_ok=True)
        return real_dump(*args, **kwargs)

    monkeypatch.setattr(yaml, "dump", _dump)


def test_the_repair_pass_does_not_recreate_a_note_removed_while_it_ran(
    tmp_path, monkeypatch
):
    # Given a note the repair pass will rewrite, removed after it is read -
    # renamed in Obsidian, say, while `libris cleanup` works through the Shelf
    from libris.markdown import ensure_frontmatter_fields

    path = tmp_path / "legacy.md"
    path.write_text("---\ntitle: Legacy\nstatus: To Read\n---\n\n## Notes\n")
    _removed_while_rendering(monkeypatch, path)

    # When the pass runs
    # Then it says the note is gone rather than writing it back under its old
    # name. `write_note` created a missing file, so the old note returned beside
    # the renamed copy and the pass reported success (#128).
    with pytest.raises(FileNotFoundError):
        ensure_frontmatter_fields(path)
    assert not path.exists()


def test_enrichment_does_not_recreate_a_note_removed_while_it_ran(
    tmp_path, monkeypatch
):
    # Given a note enrichment will fill, removed after it is read
    from libris.markdown import update_frontmatter_from_book

    path = tmp_path / "enrich.md"
    path.write_text("---\ntitle: A Book\nisbn: null\n---\n\n## Notes\n")
    _removed_while_rendering(monkeypatch, path)

    # When it is enriched
    # Then it is not recreated (#128)
    with pytest.raises(FileNotFoundError):
        update_frontmatter_from_book(
            path, BookCandidate(title="A Book", authors=[], isbn="9780000000001")
        )
    assert not path.exists()


def test_the_wikilink_sweep_skips_a_linking_note_removed_while_it_ran(
    tmp_path, monkeypatch
):
    # Given two notes linking to a renamed one, the first removed between the
    # sweep reading it and writing it back
    from pathlib import Path as _Path

    from libris.markdown import update_wikilinks_in_vault

    gone = tmp_path / "Gone.md"
    kept = tmp_path / "Kept.md"
    for linking in (gone, kept):
        linking.write_text("See [[Old Name]].\n", encoding="utf-8")

    real_read = _Path.read_text
    real_read_bytes = _Path.read_bytes

    # Hooked on `read_bytes`, which is what the sweep reads through: it hashes
    # the bytes it read so the write can refuse a note edited since (#132).
    # Hooked on `read_text`, this stopped firing and the test passed while
    # removing nothing.
    def _read_then_remove(self, *args, **kwargs):
        raw = real_read_bytes(self, *args, **kwargs)
        if self.name == "Gone.md":
            self.unlink()
        return raw

    monkeypatch.setattr(_Path, "read_bytes", _read_then_remove)

    # When the sweep runs
    updated = update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")

    # Then the vanished note is skipped rather than recreated - it holds no link
    # left to fix - and the sweep goes on to the rest of the vault (#128)
    assert not gone.exists()
    assert updated == 1
    assert real_read(kept, encoding="utf-8") == "See [[New Name]].\n"


def test_ensure_frontmatter_fields(tmp_path):
    file_path = tmp_path / "legacy_book.md"
    file_path.write_text("""---
title: Legacy Book
status: Finished
google_books_id: 123
---

## Notes
Some existing notes here.
""")

    from libris.markdown import ensure_frontmatter_fields

    # Run cleanup
    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text()
    assert "  - type/book\n" in content
    assert "\nconsumed_via:\n" in content
    assert "date_added:" in content
    assert "status: Finished" in content
    assert "Some existing notes here." in content

    # Run again, should not update
    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is False


def test_ensure_frontmatter_fields_adds_title_heading_when_missing(tmp_path):
    file_path = tmp_path / "legacy_book.md"
    file_path.write_text(
        """---
title: Legacy Book
status: Finished
google_books_id: 123
---

## Notes
Some existing notes here.
"""
    )

    from libris.markdown import ensure_frontmatter_fields

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text()
    assert "# Legacy Book\n\n## Notes" in content
    assert "Some existing notes here." in content


def test_ensure_frontmatter_sets_status_read_when_date_finished(tmp_path):
    file_path = tmp_path / "finished_book.md"
    file_path.write_text(
        "---\ntitle: Done Book\nstatus: To Read\ndate_finished: '2025-01-01'\n"
        "google_books_id: abc\n---\n"
    )

    from libris.markdown import ensure_frontmatter_fields

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text()
    assert "status: Read" in content


@pytest.mark.parametrize(
    "status", ["Abandoned", "To Read Again", "Reading", "On Hold", "Reference"]
)
def test_a_finish_date_does_not_overrule_a_status_that_can_carry_one(tmp_path, status):
    # Given a dated note whose status can carry a finish date: Abandoned has its
    # own, a re-read (To Read Again, Reading) keeps the last one (ADR 0038)
    from libris.markdown import ensure_frontmatter_fields

    file_path = tmp_path / "dated.md"
    file_path.write_text(
        f"---\ntitle: Dated Book\nstatus: {status}\ndate_finished: '2025-01-01'\n"
        "google_books_id: abc\n---\n",
        encoding="utf-8",
    )

    # When the note is cleaned
    ensure_frontmatter_fields(file_path)

    # Then its status is left as the person set it
    assert f"status: {status}\n" in file_path.read_text(encoding="utf-8")


def test_ensure_frontmatter_migrates_legacy_author_to_authors_list(tmp_path):
    file_path = tmp_path / "string_author.md"
    file_path.write_text(
        "---\ntitle: Test\nauthor: John Doe\ngoogle_books_id: abc\n---\n"
    )

    from libris.markdown import ensure_frontmatter_fields

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text()
    assert "authors:\n  - John Doe" in content


def test_ensuring_frontmatter_mints_a_missing_libris_id(tmp_path):
    from libris.markdown import ensure_frontmatter_fields

    # Given a note typed straight into Obsidian, with no identity
    file_path = tmp_path / "typed by hand.md"
    file_path.write_text(
        "---\ntitle: Dune\nauthors:\n- Frank Herbert\ndate_added: 2019-03-12\n---\n",
        encoding="utf-8",
    )

    # When its frontmatter is ensured
    updated, data = ensure_frontmatter_fields(file_path)

    # Then it gains an identity, timed from when the book was added
    assert updated is True
    assert len(data["libris_id"]) == 26
    assert data["libris_id"] < mint_libris_id(date(2026, 1, 1))


def test_ensure_frontmatter_fields_tricky_spacing(tmp_path):
    # Test with extra spaces after --- and no newline after second ---
    file_path = tmp_path / "tricky_book.md"
    file_path.write_text(
        "--- \ntitle: Tricky\ngoogle_books_id: 456\n--- \nSome content"
    )

    from libris.markdown import ensure_frontmatter_fields

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text()
    assert "  - type/book\n" in content
    assert "Some content" in content
    # Verify exact format we expect: --- \nYAML\n---\nSome content
    assert content.startswith("---")
    assert "---" in content.split("\n", 1)[1]


def test_ensure_frontmatter_migrates_legacy_fields(tmp_path):
    file_path = tmp_path / "legacy_fields.md"
    file_path.write_text("""---
title: Old Book
status: read
Type Read:
- Audiobook
Rating out of 5: 4
---

## Notes
""")

    from libris.markdown import ensure_frontmatter_fields

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text(encoding="utf-8")
    # Legacy fields should be removed
    assert "Type Read" not in content
    assert "Rating out of 5" not in content
    # Values should be migrated to canonical fields
    assert "consumed_via:" in content
    assert "Audiobook" in content
    assert "rating: ★★★★☆" in content


def test_ensure_frontmatter_migration_does_not_overwrite_existing(tmp_path):
    file_path = tmp_path / "both_fields.md"
    file_path.write_text("""---
title: Both Book
status: read
Type Read:
- Physical
consumed_via: Audiobook
Rating out of 5: 2
rating: 5
---
""")

    from libris.markdown import ensure_frontmatter_fields

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text(encoding="utf-8")
    # Legacy fields removed
    assert "Type Read" not in content
    assert "Rating out of 5" not in content
    # Existing canonical values should be preserved (not overwritten)
    assert "consumed_via:\n  - Audiobook" in content
    assert "rating: ★★★★★" in content


def test_read_frontmatter(tmp_path):
    f = tmp_path / "book.md"
    f.write_text("---\ntitle: Test\nstatus: Reading\n---\nBody\n")
    data = read_frontmatter(f)
    assert data == {"title": "Test", "status": "Reading"}


def test_read_frontmatter_returns_none_for_non_frontmatter(tmp_path):
    f = tmp_path / "plain.md"
    f.write_text("# Just a heading\n")
    assert read_frontmatter(f) is None


def test_update_frontmatter_from_book_fills_nulls(tmp_path):
    f = tmp_path / "book.md"
    f.write_text(
        "---\ntitle: null\nisbn: null\ngoogle_books_id: null\nstatus: Reading\n---\n"
    )

    book = BookCandidate(
        title="Real Title",
        authors=["Author A"],
        isbn="1234567890",
        pages=200,
        published_on="2023",
        google_books_id="gid123",
        cover="http://example.com/thumb.jpg",
        categories=["Fiction"],
        description="A description",
    )

    assert update_frontmatter_from_book(f, book) is True
    data = read_frontmatter(f)
    assert data["title"] == "Real Title"
    assert data["isbn"] == "1234567890"
    assert data["google_books_id"] == "gid123"
    # status was not null so it should be preserved
    assert data["status"] == "Reading"
    # description should be added to the body
    content = f.read_text()
    assert "> [!abstract]- Description" in content
    assert "A description" in content


def test_update_frontmatter_from_book_skips_existing_description(tmp_path):
    f = tmp_path / "book.md"
    f.write_text(
        "---\ntitle: null\n---\n\n> [!abstract]- Description\n> Existing desc\n"
    )

    book = BookCandidate(
        title="Title",
        authors=["A"],
        isbn=None,
        pages=None,
        published_on=None,
        google_books_id=None,
        cover=None,
        categories=[],
        description="New desc",
    )

    update_frontmatter_from_book(f, book)
    content = f.read_text()
    assert content.count("[!abstract]- Description") == 1
    assert "Existing desc" in content
    assert "New desc" not in content


def test_update_frontmatter_from_book_adds_title_heading_when_missing(tmp_path):
    f = tmp_path / "book.md"
    f.write_text("---\ntitle: Test Book\nauthors: null\n---\n\n## Notes\n")

    book = BookCandidate(
        title="Test Book",
        authors=["Author"],
        isbn="123",
        pages=100,
        published_on="2024",
        google_books_id="gid",
        cover=None,
        categories=[],
        description=None,
    )

    assert update_frontmatter_from_book(f, book) is True

    content = f.read_text()
    assert "# Test Book\n\n## Notes" in content


def test_update_frontmatter_from_book_does_not_overwrite(tmp_path):
    f = tmp_path / "book.md"
    f.write_text(
        "---\ntitle: My Title\nauthors:\n- Original\nisbn: '999'\n"
        "pages: 50\npublished_on: '2019'\ngoogle_books_id: existing\n"
        "cover: http://old.jpg\ncategories:\n- Nonfiction\n---\n"
    )

    book = BookCandidate(
        title="Other Title",
        authors=["Author B"],
        isbn="111",
        pages=100,
        published_on="2020",
        google_books_id="other_id",
        cover=None,
        categories=[],
        description=None,
    )

    assert update_frontmatter_from_book(f, book) is False
    data = read_frontmatter(f)
    assert data["title"] == "My Title"
    assert data["google_books_id"] == "existing"


def test_list_books_only_returns_book_notes(tmp_path):
    (tmp_path / "note.md").write_text("# plain note\n")
    (tmp_path / "journal.md").write_text("---\ntitle: Journal\n---\n")

    book1 = tmp_path / "book1.md"
    book1.write_text(
        "---\ntitle: Book One\nstatus: To Read\ngoogle_books_id: abc\n---\n",
        encoding="utf-8",
    )
    book2 = tmp_path / "book2.md"
    book2.write_text(
        "---\nstatus: Reading\ngoogle_books_id: xyz\n---\n",
        encoding="utf-8",
    )

    books = list_books(tmp_path)
    assert set(books) == {
        book1,
        book2,
        tmp_path / "note.md",
        tmp_path / "journal.md",
    }


def test_list_books_leaves_out_the_shelfs_folder_note(tmp_path):
    # Given an OSK-style Shelf: a folder holding its own folder note, a book,
    # and a book whose name only contains the folder's name
    shelf = tmp_path / "32.03 Book notes"
    shelf.mkdir()
    (shelf / "32.03 Book notes.md").write_text(
        "---\ntags:\n  - type/folder_note\n---\n# Book notes\n", encoding="utf-8"
    )
    (shelf / "Dune - Frank Herbert.md").write_text("---\ntitle: Dune\n---\n")
    (shelf / "32.03 Book notes - A Reader.md").write_text("---\ntitle: X\n---\n")

    # When the Shelf is listed
    listed = [path.name for path in list_books(shelf)]

    # Then the folder note is not a Book Note, and the look-alike still is (#261)
    assert listed == ["32.03 Book notes - A Reader.md", "Dune - Frank Herbert.md"]


def test_list_books_orders_the_shelf_itself_rather_than_trusting_the_filesystem(
    tmp_path, monkeypatch
):
    # Given names whose order depends on whether case is ignored: by codepoint
    # "Brains" sorts before "and", because "B" precedes "a"
    names = [
        "b.md",
        "A Thousand Brains.md",
        "a.md",
        "A Thousand and One Nights.md",
    ]
    for name in names:
        (tmp_path / name).write_text("---\ntitle: x\n---\n", encoding="utf-8")

    # And a filesystem handing them back in the reverse of the expected order.
    # NTFS returns them already sorted, so without this the test would pass on
    # Windows with the sort deleted and fail only in CI, where ext4 returns hash
    # order (#144 review)
    real_scandir = os.scandir

    def _reversed(path):
        return sorted(real_scandir(path), key=lambda e: e.name.casefold(), reverse=True)

    monkeypatch.setattr(os, "scandir", _reversed)

    # When the Shelf is listed
    listed = [path.name for path in list_books(tmp_path)]

    # Then the order is the case-folded filename, whatever the filesystem did
    assert listed == [
        "A Thousand and One Nights.md",
        "A Thousand Brains.md",
        "a.md",
        "b.md",
    ]


def test_read_shelf_notes_leaves_out_a_file_it_cannot_open(tmp_path, monkeypatch):
    # Given two notes, one of which is gone by the time it is opened
    from libris.markdown import read_shelf_notes

    kept = tmp_path / "Kept.md"
    kept.write_text("---\ntitle: Kept\n---\n", encoding="utf-8")
    gone = tmp_path / "Gone.md"
    gone.write_text("---\ntitle: Gone\n---\n", encoding="utf-8")
    real_read_text = Path.read_text

    def _vanished(self, *args, **kwargs):
        if self == gone:
            raise FileNotFoundError(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _vanished)

    # When the Shelf is read
    notes = read_shelf_notes(tmp_path)

    # Then the one that could not be opened is left out, as the docstring has
    # always said, rather than raising and taking the command down with it
    assert [note.path.name for note in notes] == ["Kept.md"]


def _legacy_list_books_baseline(vault_path: Path):
    books = []
    for p in vault_path.glob("*.md"):
        try:
            with open(p, "r", encoding="utf-8") as f:
                f.read(1024)
                books.append(p)
        except (OSError, UnicodeDecodeError):
            continue
    return books


def test_list_books_benchmark_against_legacy_read_pattern(tmp_path):
    # Mix many non-book markdown files with book files to simulate a large vault.
    for i in range(700):
        (tmp_path / f"note_{i}.md").write_text("# random note\n" * 4, encoding="utf-8")

    for i in range(300):
        (tmp_path / f"book_{i}.md").write_text(
            "---\ntitle: Book\nstatus: To Read\ngoogle_books_id: id\n---\n",
            encoding="utf-8",
        )

    new_times = []
    old_times = []
    for _ in range(5):
        t0 = time.perf_counter()
        list_books(tmp_path)
        new_times.append(time.perf_counter() - t0)

        t1 = time.perf_counter()
        _legacy_list_books_baseline(tmp_path)
        old_times.append(time.perf_counter() - t1)

    # Runtime can vary by filesystem and cache behavior.
    # Guard against major regressions while still tracking benchmark timings.
    assert median(new_times) <= median(old_times) * 2.0


# --- Title Standardizer Tests ---


def test_standardize_title_basic():
    assert standardize_title("the great gatsby") == "The Great Gatsby"
    assert standardize_title("THE GREAT GATSBY") == "The Great Gatsby"
    assert standardize_title("a tale of two cities") == "A Tale of Two Cities"


def test_standardize_title_preserves_subtitle():
    assert standardize_title("dune: the machine crusade") == "Dune: The Machine Crusade"
    assert (
        standardize_title("clean code: a handbook of agile software craftsmanship")
        == "Clean Code: A Handbook of Agile Software Craftsmanship"
    )


def test_standardize_title_strips_brackets():
    assert standardize_title("Dune [Illustrated]") == "Dune"
    assert standardize_title("Python {Kindle Edition}") == "Python"
    assert (
        standardize_title("The Art of War [Annotated] [Illustrated]")
        == "The Art of War"
    )


def test_standardize_title_collapses_whitespace():
    assert standardize_title("Title  With  Spaces") == "Title With Spaces"
    assert standardize_title("  Extra   Leading  ") == "Extra Leading"


def test_standardize_title_handles_none_and_empty():
    assert standardize_title(None) is None
    assert standardize_title("") == ""


def test_standardize_title_preserves_mixed_case():
    # titlecase preserves words with internal caps
    result = standardize_title("the iPhone revolution")
    assert "iPhone" in result


def test_ensure_frontmatter_standardizes_title(tmp_path):
    from libris.markdown import ensure_frontmatter_fields

    file_path = tmp_path / "caps_book.md"
    file_path.write_text("---\ntitle: THE GREAT GATSBY\ngoogle_books_id: abc\n---\n")

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is True

    content = file_path.read_text()
    assert "title: The Great Gatsby" in content


def test_ensure_frontmatter_no_update_when_title_already_standard(tmp_path):
    from libris.markdown import ensure_frontmatter_fields

    file_path = tmp_path / "good_book.md"
    # Write a file with all fields present and title already standardized
    file_path.write_text(
        "---\nlibris_id: 01JQ8Z3K7M4X2VB9WCN5PDRT6E\n"
        "title: The Great Gatsby\nauthors:\n- F. Scott Fitzgerald\nisbn: '123'\n"
        "pages: 200\npublished_on: '1925'\ngoogle_books_id: abc\n"
        "cover: null\ncategories: null\nfranchise: null\n"
        "status: To Read\npriority: null\nrating: null\nconsumed_via: null\n"
        "tags: Book\nreferred_by: null\n"
        "date_added: null\ndate_started: null\ndate_finished: null\n---\n"
    )

    updated, _ = ensure_frontmatter_fields(file_path)
    assert updated is False


# --- File Rename Tests ---


def test_compute_canonical_filename(tmp_path):
    f = tmp_path / "old name.md"
    f.write_text("---\ntitle: The Great Gatsby\nauthors:\n- F. Scott Fitzgerald\n---\n")
    result = compute_canonical_filename(f)
    assert result == "The Great Gatsby - F. Scott Fitzgerald.md"


def test_compute_canonical_filename_missing_author(tmp_path):
    f = tmp_path / "no_author.md"
    f.write_text("---\ntitle: Solo Title\nauthors: null\n---\n")
    assert compute_canonical_filename(f) is None


def test_compute_canonical_filename_missing_title(tmp_path):
    f = tmp_path / "no_title.md"
    f.write_text("---\ntitle: null\nauthors:\n- Someone\n---\n")
    assert compute_canonical_filename(f) is None


def test_compute_canonical_filename_sanitizes(tmp_path):
    f = tmp_path / "bad.md"
    f.write_text("---\ntitle: 'Title: With Colon'\nauthors:\n- Author\n---\n")
    result = compute_canonical_filename(f)
    assert ":" not in result
    assert result == "Title With Colon - Author.md"


def test_update_wikilinks_basic(tmp_path):
    note = tmp_path / "daily.md"
    note.write_text("I read [[Old Name]] today and loved it.\n")
    count = update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")
    assert count == 1
    assert "[[New Name]]" in note.read_text()
    assert "[[Old Name]]" not in note.read_text()


def test_update_wikilinks_with_alias(tmp_path):
    note = tmp_path / "note.md"
    note.write_text("See [[Old Name|that book]] for details.\n")
    update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")
    assert "[[New Name|that book]]" in note.read_text()


def test_update_wikilinks_with_heading(tmp_path):
    note = tmp_path / "note.md"
    note.write_text("Check [[Old Name#Chapter 1]] for the quote.\n")
    update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")
    assert "[[New Name#Chapter 1]]" in note.read_text()


def test_update_wikilinks_with_block_ref(tmp_path):
    note = tmp_path / "note.md"
    note.write_text("Reference [[Old Name^abc123]] here.\n")
    update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")
    assert "[[New Name^abc123]]" in note.read_text()


def test_update_wikilinks_with_embed(tmp_path):
    note = tmp_path / "note.md"
    note.write_text("Embedding: ![[Old Name]]\n")
    update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")
    assert "![[New Name]]" in note.read_text()


def test_update_wikilinks_skips_hidden_dirs(tmp_path):
    hidden = tmp_path / ".obsidian"
    hidden.mkdir()
    note = hidden / "config.md"
    note.write_text("[[Old Name]] in hidden dir.\n")
    count = update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")
    assert count == 0
    assert "[[Old Name]]" in note.read_text()


def test_update_wikilinks_excludes_target_file(tmp_path):
    target = tmp_path / "Old Name.md"
    target.write_text("Self reference [[Old Name]] should not change.\n")
    count = update_wikilinks_in_vault(tmp_path, "Old Name", "New Name", exclude=target)
    assert count == 0
    assert "[[Old Name]]" in target.read_text()


def test_rename_book_file(tmp_path):
    f = tmp_path / "wrong name.md"
    f.write_text("---\ntitle: Dune\nauthors:\n- Frank Herbert\n---\n")
    result = rename_book_file(f, tmp_path)
    assert result.status == "renamed"
    assert result.new_path.name == "Dune - Frank Herbert.md"
    assert result.new_path.exists()
    assert not f.exists()


def test_rename_book_file_updates_links(tmp_path):
    book = tmp_path / "wrong name.md"
    book.write_text("---\ntitle: Dune\nauthors:\n- Frank Herbert\n---\n")
    note = tmp_path / "reading log.md"
    note.write_text("Currently reading [[wrong name]].\n")

    result = rename_book_file(book, tmp_path)
    assert result.status == "renamed"
    assert result.new_path.name == "Dune - Frank Herbert.md"
    assert "[[Dune - Frank Herbert]]" in note.read_text()


def test_rename_book_file_collision_skips(tmp_path):
    f = tmp_path / "wrong name.md"
    f.write_text("---\ntitle: Dune\nauthors:\n- Frank Herbert\n---\n")
    collision = tmp_path / "Dune - Frank Herbert.md"
    collision.write_text("---\ntitle: Dune\n---\n")

    result = rename_book_file(f, tmp_path)
    assert result.status == "collision"
    assert result.detail == "Dune - Frank Herbert.md"
    assert f.exists()


def test_rename_book_file_already_canonical(tmp_path):
    f = tmp_path / "Dune - Frank Herbert.md"
    f.write_text("---\ntitle: Dune\nauthors:\n- Frank Herbert\n---\n")
    result = rename_book_file(f, tmp_path)
    assert result.status == "already_canonical"


def test_rename_book_file_missing_title(tmp_path):
    f = tmp_path / "some file.md"
    f.write_text("---\ntitle: null\nauthors:\n- Some Author\n---\n")
    result = rename_book_file(f, tmp_path)
    assert result.status == "missing_title"
    assert f.exists()


def test_rename_book_file_missing_author(tmp_path):
    f = tmp_path / "some file.md"
    f.write_text("---\ntitle: Some Title\nauthors: null\n---\n")
    result = rename_book_file(f, tmp_path)
    assert result.status == "missing_author"
    assert f.exists()


def test_rename_book_file_empty_author_list(tmp_path):
    f = tmp_path / "some file.md"
    f.write_text("---\ntitle: Some Title\nauthors: []\n---\n")
    result = rename_book_file(f, tmp_path)
    assert result.status == "missing_author"


def test_rename_book_file_whitespace_title(tmp_path):
    f = tmp_path / "some file.md"
    f.write_text("---\ntitle: '   '\nauthors:\n- Author\n---\n")
    result = rename_book_file(f, tmp_path)
    assert result.status == "missing_title"


# --- a rewrite refuses a note that changed since it was read (#132) ----------


def _note_to_repair(path):
    """A note the repair pass rewrites, with a title it standardises."""
    path.write_text(
        "---\ntitle: dune\nstatus: To Read\n---\n\n## Notes\n", encoding="utf-8"
    )
    return path


def test_a_rewrite_refuses_a_note_that_changed_since_it_was_read(tmp_path):
    # Given a note read, then replaced at the same path - a sync client writing
    # a newer copy, or Obsidian saving an edit
    from libris.markdown import NoteChanged, note_fingerprint, rewrite_note

    path = tmp_path / "Dune.md"
    path.write_text("---\ntitle: Dune\n---\n\n## Notes\n", encoding="utf-8")
    fingerprint = note_fingerprint(path)
    path.write_text(
        "---\ntitle: Dune\n---\n\n## Notes\n\nTyped in Obsidian.\n", encoding="utf-8"
    )

    # When a rewrite worked out from the earlier read is written
    # Then it refuses, and the newer writing survives. `rewrite_note` checks only
    # that a file is there, and the same path is still a file, so the edit was
    # overwritten by content decided before it existed (#132).
    with pytest.raises(NoteChanged):
        rewrite_note(path, "---\ntitle: Dune\nstatus: Read\n---\n", fingerprint)
    assert "Typed in Obsidian." in path.read_text(encoding="utf-8")


def test_a_rewrite_writes_when_the_note_is_the_one_that_was_read(tmp_path):
    # Given a note that has not changed since it was read
    from libris.markdown import note_fingerprint, rewrite_note

    path = tmp_path / "Dune.md"
    path.write_text("---\ntitle: Dune\n---\n", encoding="utf-8")

    # When a rewrite carrying its fingerprint is written
    rewrite_note(path, "---\ntitle: Dune\nstatus: Read\n---\n", note_fingerprint(path))

    # Then it lands: the check refuses a changed note, not every note
    assert "status: Read" in path.read_text(encoding="utf-8")


def test_the_repair_pass_refuses_a_note_edited_while_it_worked(tmp_path, monkeypatch):
    # Given a note edited between the repair pass reading it and writing it back
    from libris import markdown

    path = _note_to_repair(tmp_path / "dune.md")
    real = markdown.standardize_title

    def _edited_meanwhile(title):
        path.write_text(
            "---\ntitle: dune\nstatus: To Read\n---\n\n## Notes\n\nTyped in Obsidian.\n",
            encoding="utf-8",
        )
        return real(title)

    monkeypatch.setattr(markdown, "standardize_title", _edited_meanwhile)

    # When the repair is written
    # Then it refuses, and the reader's writing survives (#132)
    with pytest.raises(markdown.NoteChanged):
        markdown.ensure_frontmatter_fields(path)
    assert "Typed in Obsidian." in path.read_text(encoding="utf-8")


def test_enrichment_refuses_a_note_edited_while_it_worked(tmp_path, monkeypatch):
    # Given a note edited between enrichment reading it and writing it back
    from libris import markdown
    from libris.api import BookCandidate

    path = tmp_path / "Dune.md"
    path.write_text("---\ntitle: Dune\nisbn: null\n---\n\n## Notes\n", encoding="utf-8")
    real = markdown.add_description_callout

    def _edited_meanwhile(body, description):
        path.write_text(
            "---\ntitle: Dune\nisbn: null\n---\n\n## Notes\n\nTyped in Obsidian.\n",
            encoding="utf-8",
        )
        return real(body, description)

    monkeypatch.setattr(markdown, "add_description_callout", _edited_meanwhile)
    candidate = BookCandidate(
        title="Dune",
        authors=["Frank Herbert"],
        isbn="9780441013593",
        description="A desert planet.",
    )

    # When the enrichment is written
    # Then it refuses, and the reader's writing survives (#132)
    with pytest.raises(markdown.NoteChanged):
        markdown.update_frontmatter_from_book(path, candidate)
    assert "Typed in Obsidian." in path.read_text(encoding="utf-8")


def test_the_wikilink_sweep_reapplies_to_a_note_edited_while_it_swept(
    tmp_path, monkeypatch
):
    # Given a linking note edited between the sweep reading it and writing it
    from libris import markdown

    linking = tmp_path / "Linking.md"
    linking.write_text(
        "---\ntitle: Linking\n---\n\nSee [[Old Name]].\n", encoding="utf-8"
    )
    real = markdown.rewrite_note
    seen: list[Path] = []

    def _edited_once(path, content, expected_sha256=None):
        if not seen:
            seen.append(path)
            path.write_text(
                "---\ntitle: Linking\n---\n\nSee [[Old Name]]. Typed in Obsidian.\n",
                encoding="utf-8",
            )
        return real(path, content, expected_sha256)

    monkeypatch.setattr(markdown, "rewrite_note", _edited_once)

    # When the sweep runs
    updated = markdown.update_wikilinks_in_vault(tmp_path, "Old Name", "New Name")

    # Then the link is fixed against the newer text rather than the older text
    # being put back. The replacement is worked out from whatever the note says,
    # so redoing it on the new content is the same answer, not a lost edit (#132).
    text = linking.read_text(encoding="utf-8")
    assert updated == 1
    assert "[[New Name]]" in text
    assert "Typed in Obsidian." in text
