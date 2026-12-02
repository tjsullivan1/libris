import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from libris.api import BookCandidate
from libris.cli import app
from libris.config import set_config
from libris.importer import (
    ImportBook,
    _apply_updates,
    normalize_for_match,
    parse_audible_json,
    run_import,
)

runner = CliRunner()


def _write_book(vault: Path, name: str, **frontmatter_fields) -> Path:
    """Helper to write a minimal book note with given frontmatter fields."""
    lines = ["---"]
    for key, val in frontmatter_fields.items():
        if isinstance(val, list):
            lines.append(f"{key}:")
            for item in val:
                lines.append(f"- {item}")
        elif val is None:
            lines.append(f"{key}: null")
        else:
            lines.append(f"{key}: {val}")
    lines.append("---\n")
    p = vault / name
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def _write_audible_json(path: Path, entries: list[dict]) -> Path:
    """Helper to write a JSON file with Audible-format entries."""
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


# --- normalize_for_match tests ---


def test_normalize_for_match_basic():
    assert normalize_for_match("Hello, World!") == "hello world"


def test_normalize_for_match_extra_whitespace():
    assert normalize_for_match("  foo   bar  ") == "foo bar"


def test_normalize_for_match_punctuation():
    assert normalize_for_match("It's a Test: Book #1") == "it s a test book 1"


# --- parse_audible_json tests ---


def test_parse_audible_json_basic(tmp_path):
    data = [
        {
            "title": "The Great Book",
            "author": "Jane Smith",
            "narrator": "John Doe",
            "franchise": "",
            "length": "8h 30m",
            "finished": "Yes",
            "progress": "Finished",
        },
        {
            "title": "Another Book",
            "author": "Bob Jones, Alice Lee",
            "narrator": "Someone",
            "franchise": "Series A , Book 1",
            "length": "4h",
            "finished": "No",
            "progress": "",
        },
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)
    books = parse_audible_json(json_file)

    assert len(books) == 2

    assert books[0].title == "The Great Book"
    assert books[0].authors == ["Jane Smith"]
    assert books[0].status == "Read"
    # A list since ADR 0017: the reader may have a book in more than one medium.
    assert books[0].consumed_via == ["Audiobook"]
    assert books[0].source_format == "audible-json"

    assert books[1].title == "Another Book"
    assert books[1].authors == ["Bob Jones", "Alice Lee"]
    assert books[1].status == "To Read"


def test_parse_audible_json_skips_empty_title(tmp_path):
    data = [
        {"title": "", "author": "Someone", "finished": "No"},
        {"title": "Valid Book", "author": "Author", "finished": "No"},
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)
    books = parse_audible_json(json_file)
    assert len(books) == 1
    assert books[0].title == "Valid Book"


def test_parse_audible_json_empty_author(tmp_path):
    data = [{"title": "No Author Book", "author": "", "finished": "No"}]
    json_file = _write_audible_json(tmp_path / "library.json", data)
    books = parse_audible_json(json_file)
    assert len(books) == 1
    assert books[0].authors == ["Unknown Author"]


def test_parse_audible_json_invalid_format(tmp_path):
    json_file = tmp_path / "bad.json"
    json_file.write_text('{"not": "an array"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Expected a JSON array"):
        parse_audible_json(json_file)


def test_parse_audible_json_empty_array(tmp_path):
    json_file = _write_audible_json(tmp_path / "library.json", [])
    books = parse_audible_json(json_file)
    assert books == []


# --- run_import / duplicate detection tests ---


def test_import_new_books_dry_run(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    data = [
        {"title": "Book One", "author": "Author A", "finished": "No"},
        {"title": "Book Two", "author": "Author B", "finished": "Yes"},
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=False)
    assert len(result.new_books) == 2
    assert len(result.updated_books) == 0
    assert len(result.skipped_books) == 0
    # Dry run: no files created
    assert list(vault.glob("*.md")) == []


def test_import_new_books_apply(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    data = [
        {"title": "Book One", "author": "Author A", "finished": "No"},
        {"title": "Book Two", "author": "Author B", "finished": "Yes"},
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=True)
    assert len(result.new_books) == 2

    md_files = list(vault.glob("*.md"))
    assert len(md_files) == 2

    # Check that the status is set correctly
    for f in md_files:
        content = f.read_text(encoding="utf-8")
        if "Book One" in content:
            assert "status: To Read" in content
            assert "consumed_via:\n  - Audiobook" in content
        elif "Book Two" in content:
            assert "status: Read" in content
            assert "consumed_via:\n  - Audiobook" in content


def test_import_detects_duplicates(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    # Pre-existing book in vault
    _write_book(
        vault,
        "Existing Book - Author A.md",
        title="Existing Book",
        authors=["Author A"],
        status="Read",
        consumed_via=["Audiobook"],
    )

    data = [
        {"title": "Existing Book", "author": "Author A", "finished": "Yes"},
        {"title": "New Book", "author": "Author B", "finished": "No"},
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=False)
    assert len(result.new_books) == 1
    assert len(result.skipped_books) == 1
    assert result.skipped_books[0].title == "Existing Book"


def test_import_updates_status_on_duplicate(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    # Existing book with "To Read" status
    existing = _write_book(
        vault,
        "My Book - Author A.md",
        title="My Book",
        authors=["Author A"],
        status="To Read",
        consumed_via=None,
    )

    data = [{"title": "My Book", "author": "Author A", "finished": "Yes"}]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=True)
    assert len(result.updated_books) == 1
    assert "status" in result.updated_books[0][2]

    content = existing.read_text(encoding="utf-8")
    assert "status: Read" in content


def test_import_updates_format_on_duplicate(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    # Existing book with no format
    existing = _write_book(
        vault,
        "My Book - Author A.md",
        title="My Book",
        authors=["Author A"],
        status="Read",
        consumed_via=None,
    )

    data = [{"title": "My Book", "author": "Author A", "finished": "Yes"}]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=True)
    assert len(result.updated_books) == 1
    assert "consumed_via" in result.updated_books[0][2]

    content = existing.read_text(encoding="utf-8")
    assert "consumed_via:\n  - Audiobook" in content


def test_import_updates_format_when_field_missing(tmp_path):
    """Test that format update works when the format field is completely missing from frontmatter."""
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    # Create a book note without a format field at all
    existing = vault / "My Book - Author A.md"
    existing.write_text(
        "---\ntitle: My Book\nauthors:\n- Author A\nstatus: Read\n---\n",
        encoding="utf-8",
    )

    data = [{"title": "My Book", "author": "Author A", "finished": "Yes"}]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=True)
    assert len(result.updated_books) == 1
    assert "consumed_via" in result.updated_books[0][2]

    content = existing.read_text(encoding="utf-8")
    assert "consumed_via:\n  - Audiobook" in content


def test_import_updates_both_status_and_format(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    existing = _write_book(
        vault,
        "My Book - Author A.md",
        title="My Book",
        authors=["Author A"],
        status="To Read",
        consumed_via=None,
    )

    data = [{"title": "My Book", "author": "Author A", "finished": "Yes"}]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=True)
    assert len(result.updated_books) == 1
    updates = result.updated_books[0][2]
    assert "status" in updates
    assert "consumed_via" in updates

    content = existing.read_text(encoding="utf-8")
    assert "status: Read" in content
    assert "consumed_via:\n  - Audiobook" in content


def test_import_skips_up_to_date_duplicate(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    _write_book(
        vault,
        "My Book - Author A.md",
        title="My Book",
        authors=["Author A"],
        status="Read",
        consumed_via=["Audiobook"],
    )

    data = [{"title": "My Book", "author": "Author A", "finished": "Yes"}]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=False)
    assert len(result.skipped_books) == 1
    assert len(result.updated_books) == 0
    assert len(result.new_books) == 0


def test_import_limit(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    data = [
        {"title": f"Book {i}", "author": f"Author {i}", "finished": "No"}
        for i in range(10)
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=False, limit=3)
    assert len(result.new_books) == 3


def test_import_case_insensitive_duplicate(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    _write_book(
        vault,
        "The Great Book - Jane Smith.md",
        title="The Great Book",
        authors=["Jane Smith"],
        status="Read",
        consumed_via=["Audiobook"],
    )

    # Same book with different casing
    data = [{"title": "the great book", "author": "jane smith", "finished": "Yes"}]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = run_import(json_file, vault, apply=False)
    assert len(result.skipped_books) == 1
    assert len(result.new_books) == 0


def _three_new_books(tmp_path: Path) -> tuple[Path, Path]:
    """A vault and an import of three books, none of them on the Shelf."""
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))
    json_file = _write_audible_json(
        tmp_path / "library.json",
        [
            {"title": "Book One", "author": "Author A", "finished": "No"},
            {"title": "Book Two", "author": "Author B", "finished": "No"},
            {"title": "Book Three", "author": "Author C", "finished": "No"},
        ],
    )
    return vault, json_file


def test_import_goes_on_past_a_new_note_that_cannot_be_created(tmp_path, lock_note):
    # Given an import of three new books, the second of which the Shelf refuses
    vault, json_file = _three_new_books(tmp_path)
    lock_note(vault / "Book Two - Author B.md", writes=True)

    # When the import is applied
    result = run_import(json_file, vault, apply=True)

    # Then the books either side of it are still created (#170)
    assert (vault / "Book One - Author A.md").exists()
    assert (vault / "Book Three - Author C.md").exists()
    assert not (vault / "Book Two - Author B.md").exists()
    # And the refused book is reported as not created, not as added
    assert [b.title for b in result.new_books] == ["Book One", "Book Three"]
    assert [b.title for b, _ in result.uncreated_books] == ["Book Two"]
    assert "Permission denied" in result.uncreated_books[0][1]


def test_import_goes_on_past_a_name_already_taken_by_another_file(tmp_path):
    # Given an import whose second book's filename is held by a file the
    # duplicate check does not match - its frontmatter names a different book
    vault, json_file = _three_new_books(tmp_path)
    taken = _write_book(vault, "Book Two - Author B.md", title="Something Else")
    before = taken.read_bytes()

    # When the import is applied
    result = run_import(json_file, vault, apply=True)

    # Then that file is left exactly as it was, and the import goes on (#169, #170)
    assert taken.read_bytes() == before
    assert (vault / "Book Three - Author C.md").exists()
    assert [b.title for b in result.new_books] == ["Book One", "Book Three"]
    assert [b.title for b, _ in result.uncreated_books] == ["Book Two"]
    assert "already on the Shelf" in result.uncreated_books[0][1]


def test_import_goes_on_past_a_new_note_left_partly_written(tmp_path, monkeypatch):
    # Given an import whose second new note fails partway and cannot be removed
    from libris.importer import create_book_note as real_create
    from libris.markdown import NoteWriteFailed

    vault, json_file = _three_new_books(tmp_path)

    def _second_fails(book, vault_path, **kwargs):
        if book.title == "Book Two":
            raise NoteWriteFailed(
                vault_path / "Book Two - Author B.md",
                OSError(28, "No space left on device"),
                created=True,
            )
        return real_create(book, vault_path, **kwargs)

    monkeypatch.setattr("libris.importer.create_book_note", _second_fails)

    # When the import is applied
    result = run_import(json_file, vault, apply=True)

    # Then the import goes on, and the book is named with what may be left of it
    assert (vault / "Book Three - Author C.md").exists()
    assert [b.title for b in result.new_books] == ["Book One", "Book Three"]
    assert [b.title for b, _ in result.uncreated_books] == ["Book Two"]
    assert "partial note" in result.uncreated_books[0][1]


# --- CLI tests ---


def test_cli_import_dry_run(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    data = [
        {"title": "CLI Book", "author": "CLI Author", "finished": "No"},
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = runner.invoke(app, ["import", str(json_file)])
    assert result.exit_code == 0
    assert "Dry run complete" in result.output
    assert "1 new book(s) would be added" in result.output
    assert "Run with --apply" in result.output
    # No files created
    assert list(vault.glob("*.md")) == []


def test_cli_import_apply(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    data = [
        {"title": "CLI Book", "author": "CLI Author", "finished": "Yes"},
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = runner.invoke(app, ["import", str(json_file), "--apply"])
    assert result.exit_code == 0
    assert "Import complete" in result.output
    assert "1 new book(s) added" in result.output
    assert len(list(vault.glob("*.md"))) == 1


def test_cli_import_reports_a_new_note_left_partly_written(tmp_path, monkeypatch):
    # Given an import whose second new note fails partway and cannot be removed
    from libris.importer import create_book_note as real_create
    from libris.markdown import NoteWriteFailed

    vault, json_file = _three_new_books(tmp_path)

    def _second_fails(book, vault_path, **kwargs):
        if book.title == "Book Two":
            raise NoteWriteFailed(
                vault_path / "Book Two - Author B.md",
                OSError(28, "No space left on device"),
                created=True,
            )
        return real_create(book, vault_path, **kwargs)

    monkeypatch.setattr("libris.importer.create_book_note", _second_fails)

    # When the import is applied
    result = runner.invoke(app, ["import", str(json_file), "--apply"])

    # Then the summary is printed, counting only the books actually added
    assert result.exit_code == 0
    assert "Traceback" not in result.output
    assert "2 new book(s) added" in result.output
    # And the failed book is listed apart, named as possibly partial (#193
    # review, #170)
    failed = result.output.split("Could not be added (1):", 1)[1]
    assert "Book Two by Author B" in failed
    assert "Book Two - Author B.md" in failed
    assert "partial note" in failed


def test_cli_import_lists_a_book_the_shelf_refused(tmp_path, lock_note):
    # Given an import of three new books, the second of which the Shelf refuses
    vault, json_file = _three_new_books(tmp_path)
    lock_note(vault / "Book Two - Author B.md", writes=True)

    # When the import is applied
    result = runner.invoke(app, ["import", str(json_file), "--apply"])

    # Then the work done either side of it is reported (#170)
    assert result.exit_code == 0
    assert "2 new book(s) added" in result.output
    added = result.output.split("Added books", 1)[1].split("Could not be added", 1)[0]
    assert "Book One" in added
    assert "Book Three" in added
    assert "Book Two" not in added
    failed = result.output.split("Could not be added (1):", 1)[1]
    assert "Book Two by Author B - Permission denied" in failed


def test_cli_import_file_not_found(tmp_path):
    result = runner.invoke(app, ["import", str(tmp_path / "nonexistent.json")])
    assert result.exit_code == 1
    assert "File not found" in result.output


def test_cli_import_with_limit(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    data = [
        {"title": f"Book {i}", "author": f"Author {i}", "finished": "No"}
        for i in range(10)
    ]
    json_file = _write_audible_json(tmp_path / "library.json", data)

    result = runner.invoke(app, ["import", str(json_file), "--limit", "3"])
    assert result.exit_code == 0
    assert "3 new book(s) would be added" in result.output


def test_cli_import_unknown_format(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    set_config("book_vault", str(vault))

    csv_file = tmp_path / "data.csv"
    csv_file.write_text("title,author\nFoo,Bar\n", encoding="utf-8")

    result = runner.invoke(app, ["import", str(csv_file)])
    assert result.exit_code == 1
    assert "Cannot detect format" in result.output


def test_apply_updates_leaves_unparseable_frontmatter_alone(tmp_path):
    # Given a note whose frontmatter is not valid YAML
    path = tmp_path / "Broken.md"
    original = "---\ntitle: [unclosed\nconsumed_via: null\n---\n\n# Broken\n"
    path.write_text(original, encoding="utf-8")

    book = ImportBook(
        candidate=BookCandidate(title="Broken", authors=["Someone"]),
        status="Read",
        consumed_via=["Audiobook"],
    )

    # When an import tries to update its format
    applied = _apply_updates(path, book, ["consumed_via"])

    # Then nothing is written: a line-level substitution would write a Python
    # repr and strand existing block items, turning a note we cannot parse into
    # one nobody can
    assert applied is False
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("updates", [["status"], ["consumed_via"]])
def test_apply_updates_skips_a_note_moved_since_the_shelf_was_scanned(
    tmp_path, updates
):
    # Given a note the import matched, then renamed or moved before its update
    gone = tmp_path / "Dune - Frank Herbert.md"
    book = ImportBook(
        candidate=BookCandidate(title="Dune", authors=["Frank Herbert"]),
        status="Read",
        consumed_via=["Audiobook"],
    )

    # When the update is applied
    applied = _apply_updates(gone, book, updates)

    # Then that book is skipped rather than the whole import stopping on a
    # FileNotFoundError (#127 review), and nothing is created in its place
    assert applied is False
    assert list(tmp_path.glob("*.md")) == []


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows refuses to remove a file another handle holds open",
)
def test_apply_updates_skips_a_note_removed_between_its_read_and_write(
    tmp_path, monkeypatch
):
    # Given a note removed after its status update has read it, before the write.
    # The YAML is rendered in exactly that gap, with the note held open.
    import yaml

    from libris.markdown import create_book_note

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )
    real_dump = yaml.dump

    def _removed_while_rendering(*args, **kwargs):
        path.unlink(missing_ok=True)
        return real_dump(*args, **kwargs)

    monkeypatch.setattr(yaml, "dump", _removed_while_rendering)
    book = ImportBook(
        candidate=BookCandidate(title="Dune", authors=["Frank Herbert"]),
        status="Read",
    )

    # When its status is applied
    applied = _apply_updates(path, book, ["status"])

    # Then it is skipped, and not recreated
    assert applied is False
    assert list(tmp_path.glob("*.md")) == []


def test_apply_updates_writes_status_and_format_together(tmp_path, monkeypatch):
    # Given a note due both a status and a format, the ordinary import case, and
    # a count of every write that reaches a note
    from libris import importer, markdown
    from libris.markdown import create_book_note, read_frontmatter

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )
    writes = []
    real_through = markdown._write_through
    monkeypatch.setattr(
        markdown,
        "_write_through",
        lambda *args: (writes.append("rewrite"), real_through(*args))[1],
    )
    real_create_note = markdown.create_note
    monkeypatch.setattr(
        importer,
        "create_note",
        lambda *args: (writes.append("create_note"), real_create_note(*args))[1],
        raising=False,
    )
    book = ImportBook(
        candidate=BookCandidate(title="Dune", authors=["Frank Herbert"]),
        status="Read",
        consumed_via=["Audiobook"],
    )

    # When both are applied
    applied = _apply_updates(path, book, ["status", "consumed_via"])

    # Then they land in one write. Two writes meant a note that moved or became
    # unreadable between them kept its new status while the import reported it
    # skipped - a partial update described as none (#127 review).
    assert applied is True
    assert writes == ["rewrite"]
    frontmatter = read_frontmatter(path)
    assert frontmatter["status"] == "Read"
    assert frontmatter["consumed_via"] == ["Audiobook"]


@pytest.mark.parametrize(
    "updates", [["status"], ["consumed_via"], ["status", "consumed_via"]]
)
def test_apply_updates_skips_a_note_that_is_not_utf8(tmp_path, updates):
    # Given a note the import matched, saved as Latin-1
    path = tmp_path / "Dune - Frank Herbert.md"
    path.write_bytes(
        "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nstatus: To Read\n"
        "consumed_via: null\n---\n\nSøren says hello.\n".encode("latin-1")
    )
    before = path.read_bytes()
    book = ImportBook(
        candidate=BookCandidate(title="Dune", authors=["Frank Herbert"]),
        status="Read",
        consumed_via=["Audiobook"],
    )

    # When its updates are applied
    applied = _apply_updates(path, book, updates)

    # Then the book is skipped rather than the import stopping on a
    # UnicodeDecodeError (#127 review), and the note is untouched
    assert applied is False
    assert path.read_bytes() == before


def test_importing_a_finished_book_does_not_stamp_todays_date(tmp_path):
    # Given a Shelf holding a book not yet marked Read
    from libris.api import BookCandidate
    from libris.importer import ImportBook, _apply_updates
    from libris.markdown import create_book_note, read_frontmatter

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )

    # When an import says it was finished - years ago, as an Audible export does
    _apply_updates(
        path,
        ImportBook(
            candidate=BookCandidate(title="Dune", authors=["Frank Herbert"]),
            status="Read",
        ),
        ["status"],
    )

    # Then no date_finished is invented. The importer stays on
    # update_book_status rather than service.update_book for exactly this
    # reason: update_book stamps today when a book becomes Read, which is right
    # for a person saying so now and a falsehood about a book finished in 2019.
    # Switching this path would otherwise have left the suite green (#97).
    frontmatter = read_frontmatter(path)
    assert frontmatter["status"] == "Read"
    assert not frontmatter.get("date_finished")
