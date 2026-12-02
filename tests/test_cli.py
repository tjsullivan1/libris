import sys
from datetime import date
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

import libris
from libris import config
from libris.api import BookCandidate
from libris.cli import app

runner = CliRunner()


def test_config_vault_path(tmp_path):
    # Test getting current vault path (should not fail)
    result = runner.invoke(app, ["config"])
    assert result.exit_code == 0
    assert "Current vault path:" in result.output

    # Test setting vault path
    vault_path = tmp_path / "my_vault"
    result = runner.invoke(app, ["config", "--vault", str(vault_path)])
    assert result.exit_code == 0
    assert f"Vault path set to: {vault_path.resolve()}" in result.output
    assert vault_path.exists()

    # Test setting API key
    result = runner.invoke(app, ["config", "--api-key", "my-secret-key"])
    assert result.exit_code == 0
    assert "API key set successfully." in result.output

    # Test getting current config
    result = runner.invoke(app, ["config"])
    assert result.exit_code == 0
    assert "API key: *********-key" in result.output


def test_config_reports_an_unset_vault_rather_than_guessing(tmp_path, monkeypatch):
    # Given no configured Shelf, and a working directory that is not one
    monkeypatch.chdir(tmp_path)

    # When a person runs `libris config` to find out what is set
    result = runner.invoke(app, ["config"])

    # Then it says nothing is, instead of naming the directory it was run from
    assert result.exit_code == 0
    assert "Current vault path: Not set" in result.output
    assert str(tmp_path) not in result.output


def test_a_command_refuses_to_treat_the_working_directory_as_the_shelf(
    tmp_path, monkeypatch
):
    # Given no configured Shelf, and a working directory holding a stray note
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Not A Book Note.md").write_text("# Not a Book Note", encoding="utf-8")

    # When a command that reads the Shelf runs
    result = runner.invoke(app, ["list"])

    # Then it stops and says how to configure one, rather than reporting
    # whatever happened to be in the directory it was launched from (#82)
    assert result.exit_code == 1
    assert "No Shelf is configured" in result.output
    assert "libris config --vault" in result.output


def test_config_vault_path_writes_legacy_and_new_keys(tmp_path):
    from libris.config import get_config_file

    vault_path = tmp_path / "my_vault"
    result = runner.invoke(app, ["config", "--vault", str(vault_path)])

    assert result.exit_code == 0
    config_data = yaml.safe_load(get_config_file().read_text(encoding="utf-8"))
    assert config_data["book_vault"] == str(vault_path.resolve())
    assert config_data["vault_path"] == str(vault_path.resolve())


def test_config_command_reads_legacy_vault_key(tmp_path):
    from libris.config import get_config_file

    legacy_vault = tmp_path / "legacy_vault"
    legacy_vault.mkdir()
    get_config_file().write_text(
        yaml.safe_dump({"vault_path": str(legacy_vault.resolve())}),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["config"])

    assert result.exit_code == 0
    assert f"Current vault path: {legacy_vault.resolve()}" in result.output


def test_cleanup_command(tmp_path):
    # Mock vault path
    vault_path = tmp_path / "my_vault"
    vault_path.mkdir()

    # Create a legacy file
    legacy_file = vault_path / "Legacy.md"
    legacy_file.write_text(
        "---\ntitle: Legacy\nstatus: To Read\ngoogle_books_id: 123\n---\n"
    )

    # Run cleanup via CLI
    # We need to ensure the config uses this vault path
    from libris.config import set_config

    set_config("vault_path", str(vault_path))

    result = runner.invoke(app, ["cleanup"])
    assert result.exit_code == 0
    assert "Updated: Legacy.md" in result.output
    assert "Finished. Updated 1 books." in result.output

    # Verify file content
    content = legacy_file.read_text()
    assert "  - type/book\n" in content

    # Run again
    result = runner.invoke(app, ["cleanup"])
    assert result.exit_code == 0
    assert "All books are already up to date." in result.output


def test_search_command_generic(monkeypatch):
    """Search with no flags performs a generic query."""
    from libris.api import BookCandidate

    mock_books = [
        BookCandidate(
            title="The Great Gatsby",
            authors=["F. Scott Fitzgerald"],
            isbn="1234567890123",
            pages=180,
            published_on="1925",
            google_books_id="abc123",
            cover=None,
            categories=["Classic"],
            description="A novel about Jay Gatsby",
        )
    ]
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search", lambda self, q: mock_books
    )

    result = runner.invoke(app, ["search", "gatsby"])
    assert result.exit_code == 0
    assert "Found 1 result(s):" in result.output
    assert "The Great Gatsby" in result.output
    assert "F. Scott Fitzgerald" in result.output
    assert "1234567890123" in result.output
    assert "1925" in result.output
    assert "180" in result.output


def test_search_command_by_author(monkeypatch):
    """Search with --author prepends inauthor: prefix."""
    from libris.api import BookCandidate

    captured = {}

    def fake_search(self, q):
        captured["query"] = q
        return [
            BookCandidate(
                title="Dune",
                authors=["Frank Herbert"],
                isbn=None,
                pages=412,
                published_on="1965",
                google_books_id="dune1",
                cover=None,
                categories=["Science Fiction"],
                description=None,
            )
        ]

    monkeypatch.setattr("libris.cli.GoogleBooksClient.search", fake_search)

    result = runner.invoke(app, ["search", "--author", "Frank Herbert"])
    assert result.exit_code == 0
    assert captured["query"] == "inauthor:Frank Herbert"
    assert "Dune" in result.output
    assert "Frank Herbert" in result.output


def test_search_command_by_title(monkeypatch):
    """Search with --title prepends intitle: prefix."""
    from libris.api import BookCandidate

    captured = {}

    def fake_search(self, q):
        captured["query"] = q
        return [
            BookCandidate(
                title="Dune",
                authors=["Frank Herbert"],
                isbn=None,
                pages=None,
                published_on=None,
                google_books_id="dune1",
                cover=None,
                categories=[],
                description=None,
            )
        ]

    monkeypatch.setattr("libris.cli.GoogleBooksClient.search", fake_search)

    result = runner.invoke(app, ["search", "--title", "Dune"])
    assert result.exit_code == 0
    assert captured["query"] == "intitle:Dune"
    assert "Dune" in result.output


def test_search_command_by_isbn(monkeypatch):
    """Search with --isbn prepends isbn: prefix."""
    from libris.api import BookCandidate

    captured = {}

    def fake_search(self, q):
        captured["query"] = q
        return [
            BookCandidate(
                title="Dune",
                authors=["Frank Herbert"],
                isbn="9780441013593",
                pages=None,
                published_on=None,
                google_books_id="dune1",
                cover=None,
                categories=[],
                description=None,
            )
        ]

    monkeypatch.setattr("libris.cli.GoogleBooksClient.search", fake_search)

    result = runner.invoke(app, ["search", "--isbn", "9780441013593"])
    assert result.exit_code == 0
    assert captured["query"] == "isbn:9780441013593"
    assert "9780441013593" in result.output


def test_search_command_no_results(monkeypatch):
    """Search returns a helpful message when no books are found."""
    monkeypatch.setattr("libris.cli.GoogleBooksClient.search", lambda self, q: [])

    result = runner.invoke(app, ["search", "xyzzy_no_such_book"])
    assert result.exit_code == 0
    assert "No books found." in result.output


def test_add_command_passes_cli_overrides(monkeypatch, tmp_path):
    # Status is "Read" rather than the "Finished" this test used to pass: the
    # Library defines four statuses and Finished is not one of them (#65). The
    # assertion here is that overrides reach the write, not that any string may
    # be written into a Book Note.
    from libris.api import BookCandidate
    from libris.service import AddResult, Outcome

    mock_books = [
        BookCandidate(
            title="Dune",
            authors=["Frank Herbert"],
            isbn="9780441013593",
            pages=412,
            published_on="1965",
            google_books_id="dune1",
            cover=None,
            categories=["Science Fiction"],
            description=None,
        )
    ]
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search", lambda self, q: mock_books
    )

    choice = "Dune by Frank Herbert"

    class _Selection:
        def ask(self):
            return choice

    monkeypatch.setattr("questionary.select", lambda *args, **kwargs: _Selection())
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)

    captured = {}

    def fake_add_book(vault_path, book, overrides, stop_on_near_match=False):
        captured["book"] = book
        captured["vault_path"] = vault_path
        captured["overrides"] = overrides
        return AddResult("lb-1", vault_path / "Dune.md", Outcome.CREATED)

    monkeypatch.setattr("libris.cli.add_book", fake_add_book)

    result = runner.invoke(
        app,
        [
            "add",
            "dune",
            "--status",
            "Read",
            "--consumed-via",
            "Audiobook",
            "--rating",
            "5",
            "--referred-by",
            "Alice",
            "--tags",
            "Sci-Fi,Classic",
            "--date-started",
            "2026-01-01",
            "--date-finished",
            "2026-01-10",
        ],
    )

    assert result.exit_code == 0
    assert captured["book"] == mock_books[0]
    assert captured["vault_path"] == tmp_path
    assert captured["overrides"] == {
        "status": "Read",
        "consumed_via": ["Audiobook"],
        "rating": 5,
        "referred_by": "Alice",
        "tags": "Sci-Fi,Classic",
        "date_started": "2026-01-01",
        "date_finished": "2026-01-10",
    }
    assert "Added:" in result.output


def test_list_command_timing_flag(tmp_path):
    vault_path = tmp_path / "my_vault"
    vault_path.mkdir()

    # Valid book note (should be listed)
    book_file = vault_path / "Book.md"
    book_file.write_text(
        "---\nstatus: To Read\ngoogle_books_id: 123\n---\n", encoding="utf-8"
    )

    from libris.config import set_config

    set_config("vault_path", str(vault_path))

    result = runner.invoke(app, ["list", "--timing"])
    assert result.exit_code == 0
    assert "- Book.md [To Read]" in result.output
    assert "Scan time:" in result.output


class TestBuildSearchQuery:
    """Tests for _build_search_query helper."""

    def test_title_with_author_separator(self):
        from libris.cli import _build_search_query

        result = _build_search_query(
            "The First Rule of Mastery Stop Worrying about What People Think of You - Michael Gervais"
        )
        assert (
            result
            == "intitle:The First Rule of Mastery Stop Worrying about What People Think of You inauthor:Michael Gervais"
        )

    def test_plain_title_no_separator(self):
        from libris.cli import _build_search_query

        result = _build_search_query("Atomic Habits")
        assert result == "Atomic Habits"

    def test_multiple_separators_splits_on_first(self):
        from libris.cli import _build_search_query

        result = _build_search_query("Title - Subtitle - Author")
        assert result == "intitle:Title inauthor:Subtitle - Author"

    def test_empty_string(self):
        from libris.cli import _build_search_query

        result = _build_search_query("")
        assert result == ""


# --- serve ---


def test_serve_reports_a_missing_server_extra_clearly(monkeypatch):
    # Given libris installed without the server extra. Both the module cache and
    # the attribute on the package have to go: `from . import server` resolves
    # via the parent attribute when a previous test has already imported it.
    monkeypatch.setitem(sys.modules, "fastapi", None)
    monkeypatch.delitem(sys.modules, "libris.server", raising=False)
    monkeypatch.delattr(libris, "server", raising=False)

    # When the daemon is started
    result = runner.invoke(app, ["serve"])

    # Then it says what to install rather than raising an ImportError at the user
    assert result.exit_code != 0
    # Both for a checkout and for the `uv tool` install the README documents;
    # `pip install` would land outside a uv tool's environment and change nothing
    assert "uv sync --extra server" in result.output
    assert "uv tool install 'libris[server]'" in result.output
    assert "Traceback" not in result.output


def test_mcp_reports_a_missing_mcp_extra_clearly(monkeypatch):
    # Given libris installed without the mcp extra, cleared as for `serve` above.
    # Every mcp module, not just the package: `from mcp.server import ...` is
    # answered from a cached `mcp.server` once another test has imported it.
    for name in [m for m in sys.modules if m == "mcp" or m.startswith("mcp.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.delitem(sys.modules, "libris.mcp_server", raising=False)
    monkeypatch.delattr(libris, "mcp_server", raising=False)

    # When the MCP server is started
    result = runner.invoke(app, ["mcp"])

    # Then it says what to install, for a checkout and for a `uv tool` install
    assert result.exit_code == 1
    assert "uv sync --extra mcp" in result.output
    assert "uv tool install 'libris[mcp]'" in result.output
    assert "Traceback" not in result.output


def test_serve_show_token_prints_the_token():
    # Given no token yet configured
    # When the token is asked for
    result = runner.invoke(app, ["serve", "--show-token"])

    # Then it is generated, printed, and the daemon does not start
    assert result.exit_code == 0
    assert config.get_server_token() in result.output


def test_add_refuses_an_unknown_status_before_searching(monkeypatch):
    # Given a search that would fail loudly if it ran
    def _never(*args, **kwargs):
        raise AssertionError("the API was called despite an invalid status")

    monkeypatch.setattr("libris.cli.GoogleBooksClient.search", _never)

    # When a book is added with a status the Library does not define
    result = runner.invoke(app, ["add", "Dune", "--status", "finished"])

    # Then it is refused up front, before the network call and before the user
    # is made to pick a book, and the message says what is allowed
    assert result.exit_code != 0
    assert "finished" in result.output
    assert "To Read" in result.output
    assert "Traceback" not in result.output


def test_add_accepts_more_than_one_format(monkeypatch, tmp_path):
    # Given a book owned on paper and listened to
    from libris.api import BookCandidate
    from libris.service import AddResult, Outcome

    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search",
        lambda self, q: [BookCandidate(title="Changes", authors=["Jim Butcher"])],
    )

    class _Selection:
        def ask(self):
            return "Changes by Jim Butcher"

    monkeypatch.setattr("questionary.select", lambda *a, **k: _Selection())
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)

    captured = {}

    def fake_add_book(vault_path, book, overrides, stop_on_near_match=False):
        captured["overrides"] = overrides
        return AddResult("lb-1", vault_path / "Changes.md", Outcome.CREATED)

    monkeypatch.setattr("libris.cli.add_book", fake_add_book)

    # When both are given
    result = runner.invoke(app, ["add", "Changes", "-c", "Physical", "-c", "Audiobook"])

    # Then the CLI can express everything the field holds (ADR 0017)
    assert result.exit_code == 0
    assert captured["overrides"]["consumed_via"] == ["Physical", "Audiobook"]


def test_add_refuses_an_unknown_format_before_searching(monkeypatch):
    # Given a search that would fail loudly if it ran
    def _never(*args, **kwargs):
        raise AssertionError("the API was called despite an invalid format")

    monkeypatch.setattr("libris.cli.GoogleBooksClient.search", _never)

    # When a book is added with a format the Library does not define
    result = runner.invoke(app, ["add", "Dune", "-c", "kindle"])

    # Then it is refused up front, and the message says what is allowed
    assert result.exit_code != 0
    assert "Physical" in result.output
    assert "Traceback" not in result.output


def test_add_refuses_a_finish_date_that_is_not_a_day_before_searching(monkeypatch):
    # Given a search that would fail loudly if it ran
    def _never(*args, **kwargs):
        raise AssertionError("the API was called despite an invalid date")

    monkeypatch.setattr("libris.cli.GoogleBooksClient.search", _never)

    # When a book is added with a finish date written another way
    result = runner.invoke(
        app, ["add", "Dune", "--status", "Read", "--date-finished", "13/11/2026"]
    )

    # Then it is refused up front, saying the shape a date takes (#214)
    assert result.exit_code != 0
    assert "YYYY-MM-DD" in result.output
    assert "Traceback" not in result.output


def test_add_as_read_says_which_day_it_dated_the_book(monkeypatch, tmp_path):
    # Given a search offering Dune
    _add_finds(monkeypatch, tmp_path, _dune())

    # When it is added as Read, naming no finish date
    result = runner.invoke(app, ["add", "dune", "--status", "Read"])

    # Then the reader is told the date the Library set, since a stamped date
    # reads as a stated one once it is in the note (ADR 0024)
    assert result.exit_code == 0, result.output
    assert f"Set date_finished to {date.today().isoformat()}" in result.output


def _add_finds(
    monkeypatch: pytest.MonkeyPatch,
    vault: Path,
    candidate: BookCandidate,
    confirm: bool | None = None,
) -> list[str]:
    """Point `libris add` at `vault`, with a search that offers only `candidate`.

    Args:
        monkeypatch: The test's monkeypatch fixture.
        vault: The Shelf the command writes into.
        candidate: The one Book Candidate the search returns, and so the one picked.
        confirm: The answer to a Near Match question, or None to fail the test
            if one is asked.

    Returns:
        The questions the command asked through `questionary.confirm`.
    """
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search", lambda self, q: [candidate]
    )
    _choose_first(monkeypatch)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    asked = []

    def _confirm(message, **_kwargs):
        asked.append(message)
        if confirm is None:
            raise AssertionError(f"add asked a question it should not have: {message}")

        class _Answer:
            def ask(self):
                return confirm

        return _Answer()

    monkeypatch.setattr("questionary.confirm", _confirm)
    return asked


def _dune() -> BookCandidate:
    return BookCandidate(
        title="Dune",
        authors=["Frank Herbert"],
        isbn="9780441013593",
        google_books_id="dune1",
    )


def test_add_keeps_the_reader_writing_in_a_note_the_shelf_already_holds(
    monkeypatch, tmp_path
):
    # Given Dune on the Shelf, with the reader's own writing in it
    from libris.markdown import create_book_note

    note = create_book_note(_dune(), tmp_path)
    note.write_text(note.read_text(encoding="utf-8") + "\nMy own notes.\n", "utf-8")
    _add_finds(monkeypatch, tmp_path, _dune())

    # When the same book is added again
    result = runner.invoke(app, ["add", "dune"])

    # Then it is reported as held, and the note is untouched (#169). It was
    # replaced, and the reader's writing with it.
    assert result.exit_code == 0, result.output
    assert "Already on the Shelf" in result.output
    assert note.name in result.output
    assert "My own notes." in note.read_text(encoding="utf-8")
    assert sorted(p.name for p in tmp_path.glob("*.md")) == [note.name]


def test_add_writes_no_second_note_for_a_book_held_under_another_name(
    monkeypatch, tmp_path
):
    # Given Dune on the Shelf under a name the reader chose
    from libris.markdown import create_book_note

    note = create_book_note(_dune(), tmp_path)
    renamed = note.rename(tmp_path / "My copy of Dune.md")
    _add_finds(monkeypatch, tmp_path, _dune())

    # When the same book is added again
    result = runner.invoke(app, ["add", "dune"])

    # Then the held note is named and no second one is written (#169)
    assert result.exit_code == 0, result.output
    assert renamed.name in result.output
    assert sorted(p.name for p in tmp_path.glob("*.md")) == [renamed.name]


def _brass_verdict(title: str) -> BookCandidate:
    return BookCandidate(title=title, authors=["Michael Connelly"])


@pytest.mark.parametrize("answer", [True, False])
def test_add_asks_before_adding_beside_a_near_match(monkeypatch, tmp_path, answer):
    # Given a note whose title might name the same book as the candidate
    from libris.markdown import create_book_note

    held = create_book_note(_brass_verdict("The Brass Verdict"), tmp_path)
    asked = _add_finds(
        monkeypatch, tmp_path, _brass_verdict("The Brass Verdict: A Novel"), answer
    )

    # When the candidate is added, and the reader answers
    result = runner.invoke(app, ["add", "brass verdict"])

    # Then the held note was shown before anything was written, and the answer
    # decided whether a second note exists
    assert result.exit_code == 0, result.output
    assert len(asked) == 1
    assert held.name in result.output
    written = sorted(p.name for p in tmp_path.glob("*.md") if p != held)
    assert len(written) == (1 if answer else 0)


def test_add_writes_nothing_when_shelf_notes_cannot_be_read(
    monkeypatch, tmp_path, lock_note
):
    # Given a note the duplicate check cannot read, which may be this book
    from libris.markdown import create_book_note

    other = create_book_note(_brass_verdict("The Brass Verdict"), tmp_path)
    lock_note(other, reads=True)
    _add_finds(monkeypatch, tmp_path, _dune())

    # When a book is added
    result = runner.invoke(app, ["add", "dune"])

    # Then the unread note is named and nothing is written
    assert result.exit_code == 1
    assert other.name in result.output
    assert "Nothing was" in result.output
    assert "Traceback" not in result.output
    assert sorted(p.name for p in tmp_path.glob("*.md")) == [other.name]


def test_add_never_replaces_a_note_that_holds_another_book_under_its_name(
    monkeypatch, tmp_path
):
    # Given a note at Dune's filename that holds a different book - a near
    # match, so not one the duplicate check can call the same
    taken = tmp_path / "Dune - Frank Herbert.md"
    taken.write_text(
        "---\ntitle: Children of Dune\nauthors:\n  - Frank Herbert\n---\n\n"
        "My own notes.\n",
        encoding="utf-8",
    )
    before = taken.read_bytes()
    _add_finds(monkeypatch, tmp_path, _dune(), confirm=True)

    # When Dune is added, and the reader says it is not that book
    result = runner.invoke(app, ["add", "dune"])

    # Then the name is reported as taken, and the note is untouched
    assert result.exit_code == 1
    assert taken.name in result.output
    assert "Traceback" not in result.output
    assert taken.read_bytes() == before


def test_add_says_a_new_note_may_be_partial_when_its_write_cannot_be_undone(
    monkeypatch, tmp_path
):
    # Given a new note whose write fails partway and cannot be removed
    from libris.markdown import NoteWriteFailed

    def _fails(book, vault_path, **_kwargs):
        raise NoteWriteFailed(
            vault_path / "Dune - Frank Herbert.md",
            OSError(28, "No space left on device"),
            created=True,
        )

    monkeypatch.setattr("libris.service.create_book_note", _fails)
    _add_finds(monkeypatch, tmp_path, _dune())

    # When the book is added
    result = runner.invoke(app, ["add", "dune"])

    # Then the note is named as possibly partial, and the command does not claim
    # nothing was added (#193 review)
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "Dune - Frank Herbert.md" in result.output
    assert "partial note" in result.output
    assert "Nothing was added" not in result.output


def test_cleanup_dry_run_refuses_to_combine_with_rename(tmp_path, monkeypatch):
    # Given a dry run asked to also rename files
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    (tmp_path / "Dune - Frank Herbert.md").write_text(
        "---\ntitle: Dune\nauthors:\n  - Frank Herbert\n---\n\n# Dune\n",
        encoding="utf-8",
    )

    # When cleanup runs
    result = runner.invoke(app, ["cleanup", "--dry-run", "--rename"])

    # Then it refuses, because renaming rewrites wikilinks and has no preview:
    # a flag that says it writes nothing has to mean it
    assert result.exit_code != 0
    assert "--rename" in result.output


def test_version_flag_reports_the_installed_version():
    # Given a build whose version is the only way to tell it from another
    from libris import installed_version

    # When the version is asked for
    result = runner.invoke(app, ["--version"])

    # Then it is printed and nothing else runs
    assert result.exit_code == 0
    assert result.output.strip() == installed_version()


def test_version_is_not_unknown_in_a_normal_install():
    # Given libris installed as a distribution, as it is under test
    from libris import installed_version

    # Then the version is readable. "unknown" means the metadata is missing,
    # which is exactly when a stale install goes unnoticed
    assert installed_version() != "unknown"


def test_the_server_reports_the_same_version():
    # Given the daemon's /health, which also reports a version
    pytest.importorskip("fastapi")
    from libris import installed_version
    from libris.server import libris_version

    # Then it is the same one: two definitions of a version is how two builds
    # come to disagree about which they are
    assert libris_version() == installed_version()


def test_the_status_prompt_offers_what_the_library_defines(monkeypatch, tmp_path):
    # Given a Shelf holding one book
    from libris.api import BookCandidate
    from libris.markdown import create_book_note
    from libris.note_format import STATUS_VALUES

    create_book_note(BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)

    offered = []

    class _Selection:
        def __init__(self, choices):
            self._choices = choices

        def ask(self):
            offered.append(self._choices)
            return self._choices[0]

    monkeypatch.setattr(
        "questionary.select",
        lambda _message, choices, **kwargs: _Selection(choices),
    )
    # The book is picked with autocomplete now, not a list to scroll (#43), so
    # both prompts have to be stood in for.
    monkeypatch.setattr(
        "questionary.autocomplete",
        lambda _message, choices, **kwargs: _Selection(choices),
    )

    # When someone updates a book's status
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output

    # Then the prompt offers exactly the four values a status may hold. It used
    # to offer "Finished", which no note has ever held and which validation now
    # rejects, and to omit "Not To Read" entirely.
    assert offered[-1] == list(STATUS_VALUES)
    assert "Finished" not in offered[-1]


def _no_prompts(monkeypatch):
    """Fail the test if anything tries to ask a question.

    A scripted run has nobody to answer, so asking is the defect rather than a
    detail of how it is implemented (#43).
    """

    def _refuse(*_args, **_kwargs):
        raise AssertionError("a scripted run must not prompt")

    for prompt in ("autocomplete", "select", "text", "confirm"):
        monkeypatch.setattr(f"questionary.{prompt}", _refuse)


def _one_book(tmp_path, title="Dune", author="Frank Herbert"):
    """A Book Note on a Shelf, at its default status."""
    from libris.api import BookCandidate
    from libris.markdown import create_book_note

    return create_book_note(BookCandidate(title=title, authors=[author]), tmp_path)


def test_status_sets_a_named_book_without_asking(monkeypatch, tmp_path):
    # Given a book on the Shelf, named on the command line
    from libris.markdown import read_frontmatter

    path = _one_book(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _no_prompts(monkeypatch)

    # When its status is set in one call
    result = runner.invoke(app, ["status", path.name, "--set", "Read"])

    # Then it is written, and nothing was asked. Without this the command could
    # only be used by hand: it prompted for the book and again for the status,
    # so no script or shortcut could reach it (#43).
    assert result.exit_code == 0, result.output
    assert read_frontmatter(path)["status"] == "Read"


def test_status_sets_a_book_named_by_its_libris_id(monkeypatch, tmp_path):
    # Given a book named by identity rather than by filename
    from libris.markdown import BookNote, read_frontmatter

    path = _one_book(tmp_path)
    libris_id = BookNote.read(path).libris_id
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _no_prompts(monkeypatch)

    # When its status is set by that id
    result = runner.invoke(app, ["status", "--id", libris_id, "--set", "Reading"])

    # Then the note holding that identity is written. An id survives a rename
    # and a merge, which a filename does not (ADR 0001, ADR 0014).
    assert result.exit_code == 0, result.output
    assert read_frontmatter(path)["status"] == "Reading"


def test_status_refuses_a_filename_and_an_id_together(monkeypatch, tmp_path):
    # Given both ways of naming a book, given at once
    from libris.markdown import BookNote, read_frontmatter

    path = _one_book(tmp_path)
    libris_id = BookNote.read(path).libris_id
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _no_prompts(monkeypatch)

    # When the status is set
    result = runner.invoke(
        app, ["status", path.name, "--id", libris_id, "--set", "Read"]
    )

    # Then it refuses rather than picking one of them. They can name different
    # notes, and guessing which was meant is the silent wrongness ADR 0003
    # refuses.
    assert result.exit_code == 1
    assert read_frontmatter(path)["status"] == "To Read"


def test_status_refuses_a_value_the_library_does_not_define(monkeypatch, tmp_path):
    # Given a status no note may hold
    from libris.markdown import read_frontmatter

    path = _one_book(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _no_prompts(monkeypatch)

    # When it is set
    result = runner.invoke(app, ["status", path.name, "--set", "Finished"])

    # Then nothing is written. "Finished" is the value this prompt used to offer
    # and no note has ever held.
    assert result.exit_code == 1
    assert read_frontmatter(path)["status"] == "To Read"


def test_status_refuses_a_bad_value_before_reading_the_shelf(monkeypatch, tmp_path):
    # Given a status the Library does not define, and a Shelf that fails the
    # test if it is read at all
    path = _one_book(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _no_prompts(monkeypatch)

    def _refuse_to_scan(_vault_path):
        raise AssertionError("the Shelf should not be read to refuse a bad value")

    monkeypatch.setattr("libris.cli._books_on_the_shelf", _refuse_to_scan)

    # When the bad value is given for a named book
    result = runner.invoke(app, ["status", path.name, "--set", "Finished"])

    # Then it is refused without reading the Shelf. The service layer refuses it
    # too, so the command would exit 1 either way - but only after parsing every
    # note to find the one the value was never going to be written to, which on
    # the real Shelf is seconds spent to say no (#43).
    #
    # Asserted as a *clean* refusal, not merely a non-zero exit. The sabotage
    # above raises AssertionError, and CliRunner reports that as exit code 1
    # too: checking the code alone, this test passed while the Shelf was being
    # read, which is the one thing it exists to catch.
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output.strip()


def test_status_says_what_it_derived_when_scripted(monkeypatch, tmp_path):
    # Given a book being marked as started
    path = _one_book(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _no_prompts(monkeypatch)

    # When that happens without a prompt
    result = runner.invoke(app, ["status", path.name, "--set", "Reading"])

    # Then the date it stamped is still said. A stamped date is indistinguishable
    # from a stated one afterwards, and a script's output is where the reader
    # would see it (ADR 0024).
    assert result.exit_code == 0, result.output
    assert "date_started" in result.output


def test_status_refuses_a_filename_that_is_not_on_the_shelf(monkeypatch, tmp_path):
    # Given a name no Book Note has
    _one_book(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _no_prompts(monkeypatch)

    # When it is named
    result = runner.invoke(app, ["status", "../outside.md", "--set", "Read"])

    # Then it is refused by name rather than resolved into a path that could
    # lead out of the vault - and refused cleanly, saying which name it was.
    # An exit code on its own does not distinguish a refusal from a crash.
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "is on the Shelf" in result.output


# --- what importing the CLI is allowed to cost (#106) -----------------------

# Every command pays for whatever `libris.cli` imports, before Typer has even
# chosen one. Four imports were top-level and cost ~700ms between them, so
# `libris --version` took the best part of a second to print one string. Each is
# now imported at the point of use. Asserted against a subprocess rather than
# `sys.modules` in this process, because the test suite has already imported
# every one of them itself.
#
# `prompt_toolkit` is here because it is what makes `questionary` expensive, and
# `importlib.metadata` because `ulid` pulls it in - deferring the package's own
# use of it saved nothing until `ulid` moved too.
_DEFERRED = (
    "questionary",
    "prompt_toolkit",
    "httpx",
    "ulid",
    "importlib.metadata",
)


def test_importing_the_cli_does_not_drag_in_the_heavy_optional_stack():
    # Given a fresh interpreter that has imported nothing but the CLI
    import json
    import subprocess

    code = (
        "import sys, json; import libris.cli; "
        f"print(json.dumps([m for m in {_DEFERRED!r} if m in sys.modules]))"
    )

    # When it reports which of the deferred modules got pulled in
    # noqa justified: the command is this interpreter and a literal string built
    # above from a module-level tuple. Nothing here comes from outside the test.
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    loaded = json.loads(proc.stdout.strip().splitlines()[-1])

    # Then none of them did. A top-level import of any of these puts ~700ms back
    # on every command, including `--help`, so this fails loudly rather than
    # letting the cost creep back in unnoticed.
    assert loaded == []


def test_the_version_still_reads_from_package_metadata():
    # Given importlib.metadata is no longer imported at package scope
    # When the version is asked for
    version = libris.installed_version()

    # Then it still answers, so deferring the import did not break the thing it
    # was deferred for.
    assert isinstance(version, str) and version


# --- the doctor report (#78) ------------------------------------------------


def test_doctor_reports_lost_characters_without_touching_anything(
    tmp_path, monkeypatch
):
    # Given a Shelf with one damaged note
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "S�ren.md"
    note.write_text(
        '---\ntitle: Either-Or\nauthors:\n  - "S�ren Kierkegaard"\n'
        "google_books_id: vol1\n---\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    before = note.read_bytes()
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When the doctor runs
    result = CliRunner().invoke(app, ["doctor"])

    # Then it reports the damage and says a rename would be needed
    assert result.exit_code == 0
    assert "1 note(s) have lost a character" in result.output
    assert "filename" in result.output
    assert "authors" in result.output
    assert "1 would need a rename" in result.output

    # And the note is untouched
    assert note.read_bytes() == before


def test_doctor_says_so_when_the_shelf_is_clean(tmp_path, monkeypatch):
    # Given a Shelf whose notes are intact, accents and all
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "fine.md").write_text(
        '---\ntitle: Either-Or\nauthors:\n  - "Søren Kierkegaard"\n---\n\nBody.\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When the doctor runs
    result = CliRunner().invoke(app, ["doctor"])

    # Then it says nothing is wrong rather than printing an empty report
    assert result.exit_code == 0
    assert "Nothing on the Shelf needs a decision" in result.output


def test_doctor_reports_a_note_that_is_not_utf8(tmp_path, monkeypatch):
    # Given a Shelf holding one note saved as Latin-1
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Kierkegaard.md"
    note.write_bytes("---\ntitle: Søren\n---\n\nMine.\n".encode("latin-1"))
    before = note.read_bytes()
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When the doctor runs
    result = CliRunner().invoke(app, ["doctor"])

    # Then it names the note and the repair, rather than dying on the decode
    # (#127 review) or calling the Shelf clean
    assert result.exit_code == 0, result.output
    assert "1 note(s) are not UTF-8 text" in result.output
    assert "Kierkegaard.md" in result.output
    assert "Nothing on the Shelf needs a decision" not in result.output

    # And it does not call the intact letters lost, which would send a person to
    # the API for a spelling the file still holds
    assert "lost a character" not in result.output
    assert note.read_bytes() == before


# --- repairing what was lost (#78) ------------------------------------------


def _damaged_shelf(tmp_path):
    """A Shelf holding one note whose author and rendered heading lost a letter."""
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Either-Or.md"
    note.write_text(
        '---\ntitle: "Either-Or"\nauthors:\n  - "S�ren Kierkegaard"\n'
        "google_books_id: vol1\n---\n\n# Either-Or\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    return vault, note


def _answer_text(monkeypatch, answer):
    """Stand in for the prompt `libris repair` asks per damaged string.

    Records the default it was offered, which is where the API's suggestion
    reaches the reader - asserting on the printed output alone would not say
    whether the suggestion was actually the answer they could accept.
    """
    offered = []

    def _text(message, default="", **_kwargs):
        offered.append(default)

        class _Answer:
            def ask(self):
                return answer(default) if callable(answer) else answer

        return _Answer()

    monkeypatch.setattr("questionary.text", _text)
    return offered


def _volume(monkeypatch, candidate):
    """Answer every volume lookup with one candidate, or None for no volume."""
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.get_volume", lambda self, gid: candidate
    )


def test_repair_writes_what_the_reader_typed(monkeypatch, tmp_path):
    # Given a damaged note whose volume says nothing that fits - 50 of the real
    # Shelf's 57 damaged strings are like this (#78)
    vault, note = _damaged_shelf(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(monkeypatch, None)
    _answer_text(monkeypatch, "Søren Kierkegaard")

    # When the reader types the letter themselves
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then it is written, and the note carries no replacement character
    text = note.read_text(encoding="utf-8")
    assert "Søren Kierkegaard" in text
    assert "�" not in text
    assert "Repaired 1 note(s)" in result.output


def test_repair_offers_the_volumes_spelling_as_the_default(monkeypatch, tmp_path):
    # Given a damaged note whose volume does hold the spelling
    from libris.api import BookCandidate

    vault, note = _damaged_shelf(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(
        monkeypatch,
        BookCandidate(
            title="Either-Or", authors=["Søren Kierkegaard"], google_books_id="vol1"
        ),
    )
    # The reader presses Enter, which questionary answers with the default
    offered = _answer_text(monkeypatch, lambda default: default)

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then the volume's spelling was what they were offered, so accepting it is
    # one keystroke - and it is what got written
    assert "Søren Kierkegaard" in offered
    assert "Søren Kierkegaard" in note.read_text(encoding="utf-8")
    assert "the volume says" in result.output


def test_repair_leaves_a_string_alone_on_an_empty_answer(monkeypatch, tmp_path):
    # Given a damaged note and a reader who does not know this one either
    vault, note = _damaged_shelf(tmp_path)
    before = note.read_bytes()
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(monkeypatch, None)
    _answer_text(monkeypatch, "")

    # When they answer with nothing
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then the note is untouched byte for byte. A letter nobody supplied cannot
    # be invented, and the file no longer says what it was (ADR 0003).
    assert note.read_bytes() == before
    assert "left 1 alone" in result.output


def _answers_in_turn(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Answer each prompt with the next answer, recording the default offered.

    An iterator rather than a constant, so a prompt asked more often than the
    test expects fails with StopIteration instead of looping for ever.
    """
    remaining = iter(answers)
    offered = []

    def _text(message, default="", **_kwargs):
        offered.append(default)

        class _Answer:
            def ask(self):
                return next(remaining)

        return _Answer()

    monkeypatch.setattr("questionary.text", _text)
    return offered


def test_repair_explains_an_answer_still_carrying_a_lost_character_and_asks_again(
    monkeypatch, tmp_path
):
    # Given a name that lost two letters, and a reader who fixes one of them and
    # misses the other - what happened on the real Shelf with
    # `Benito P?rez Gald?s (1843-1920)`
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Marianela.md"
    note.write_text(
        '---\ntitle: Marianela\nauthors:\n  - "Benito P�rez Gald�s (1843-1920)"\n'
        "---\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(monkeypatch, None)
    half_fixed = "Benito P�rez Galdós (1843-1920)"
    offered = _answers_in_turn(
        monkeypatch, half_fixed, "Benito Pérez Galdós (1843-1920)"
    )

    # When the half-fixed answer is given, then the finished one
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then the reader is told the answer still carries a lost character, and
    # asked again with their own answer as the default - rather than the note
    # being reported "left alone" as though they had skipped it (user report)
    assert "still has a lost character" in result.output
    assert offered[1] == half_fixed

    # And the finished answer is written
    from libris.markdown import read_frontmatter

    assert read_frontmatter(note)["authors"] == ["Benito Pérez Galdós (1843-1920)"]


def test_repair_leaves_a_string_alone_when_a_refused_answer_is_then_skipped(
    monkeypatch, tmp_path
):
    # Given a reader whose answer still carries a lost character, and who then
    # answers empty
    vault, note = _damaged_shelf(tmp_path)
    before = note.read_bytes()
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(monkeypatch, None)
    _answers_in_turn(monkeypatch, "S�ren Kierkegård", "")

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then the refusal is explained, nothing is written, and the note is left
    # alone. An answer still carrying the replacement character writes the
    # damage back.
    assert "still has a lost character" in result.output
    assert note.read_bytes() == before
    assert "left 1 alone" in result.output


def test_repair_does_not_ask_again_when_the_damaged_string_is_left_unchanged(
    monkeypatch, tmp_path
):
    # Given a reader who presses Enter on the damaged string as offered - which
    # still carries the lost character, but is a skip rather than an answer
    vault, note = _damaged_shelf(tmp_path)
    before = note.read_bytes()
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(monkeypatch, None)
    _answers_in_turn(monkeypatch, "S�ren Kierkegaard")

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then it is asked once and left alone. Treated as a refused answer, the
    # unchanged default would be offered again for ever.
    assert "still has a lost character" not in result.output
    assert note.read_bytes() == before


def test_repair_does_not_ask_again_when_a_refused_answer_is_left_as_prefilled(
    monkeypatch, tmp_path
):
    # Given a reader whose answer still carries a lost character, and who then
    # presses Enter on that answer as it comes back prefilled
    vault, note = _damaged_shelf(tmp_path)
    before = note.read_bytes()
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(monkeypatch, None)
    half_fixed = "S�ren Kierkegård"
    offered = _answers_in_turn(monkeypatch, half_fixed, half_fixed)

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then it is asked twice and left alone. Only the original damaged string
    # counted as "left as offered", so Enter on the prefilled refused answer was
    # refused again for ever (#130 review).
    assert offered == ["S�ren Kierkegaard", half_fixed]
    assert note.read_bytes() == before


def test_repair_says_when_a_note_records_that_google_books_lacks_the_book(
    monkeypatch, tmp_path
):
    # Given a damaged note carrying the sentinel someone wrote after looking the
    # book up and finding Google Books has not got it
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Absent.md"
    note.write_text(
        '---\ntitle: "S�ren"\ngoogle_books_id: _not_found_in_google_books_api\n'
        "---\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _never(self, gid):
        raise AssertionError(f"asked Google Books about the sentinel id {gid!r}")

    monkeypatch.setattr("libris.cli.GoogleBooksClient.get_volume", _never)
    _answer_text(monkeypatch, "Søren")

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then it reports what the note records rather than spending three retries
    # and a backoff on a malformed lookup, and the reader still supplies the
    # letter
    assert result.exit_code == 0, result.output
    assert "records that Google Books has no such book" in result.output
    assert "title: Søren" in note.read_text(encoding="utf-8")


def test_repair_offers_a_note_with_no_identifier_without_asking_the_api(
    monkeypatch, tmp_path
):
    # Given a damaged note naming neither a volume nor an ISBN
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Orphan.md"
    note.write_text('---\ntitle: "S�ren"\n---\n\n## Notes\n\nMine.\n', encoding="utf-8")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _never(self, gid):
        raise AssertionError("asked the API about a note naming no volume")

    monkeypatch.setattr("libris.cli.GoogleBooksClient.get_volume", _never)
    _answer_text(monkeypatch, "Søren")

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then it is still offered - the reader is the source, not the API - and the
    # API is not asked about a note that names no volume
    assert result.exit_code == 0, result.output
    assert "names no volume" in result.output
    assert "title: Søren" in note.read_text(encoding="utf-8")


# --- #129 review ----------------------------------------------------------


def test_a_long_string_with_nothing_lost_is_shortened_not_crashed_on():
    # Given a clean suggestion longer than the excerpt window - a description
    # line the volume offers, which by design carries no replacement character
    from libris.cli import _excerpt_damage

    value = "A long description the volume offers. " * 6

    # When it is rendered for the prompt
    excerpt = _excerpt_damage(value)

    # Then it is shortened. It indexed the first lost character, found none,
    # and ended `libris repair` in an IndexError before the prompt (#129 review).
    assert excerpt.endswith("...")
    assert len(excerpt) < len(value)


def test_repair_offers_each_field_its_own_suggestion(monkeypatch, tmp_path):
    # Given a title and an author that lost the same character in the same
    # place, and a volume spelling them differently
    from libris.api import BookCandidate

    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Note.md").write_text(
        '---\ntitle: "S�ren"\nauthors:\n  - "S�ren"\n'
        "google_books_id: vol1\n---\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(
        monkeypatch,
        BookCandidate(title="Søren", authors=["Sören"], google_books_id="vol1"),
    )
    offered = _answer_text(monkeypatch, "")

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then each prompt is offered its own field's spelling. Keyed by the damaged
    # text alone, the author's suggestion replaced the title's (#129 review).
    assert offered == ["Søren", "Sören"]


def test_repair_does_not_prompt_for_frontmatter_it_cannot_write(monkeypatch, tmp_path):
    # Given a note whose frontmatter will not parse, and lost a character in it
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Broken.md").write_text(
        "---\ntitle: [S�ren\n---\n\n## Notes\n\nMine.\n", encoding="utf-8"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _never(message, default="", **_kwargs):
        raise AssertionError("asked for a correction that cannot be written")

    monkeypatch.setattr("questionary.text", _never)

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then it says the note needs a hand repair instead of taking an answer it
    # would then throw away (#129 review)
    assert result.exit_code == 0, result.output
    assert "by hand" in result.output


def test_repair_refuses_a_negative_limit(monkeypatch, tmp_path):
    # Given a Shelf with damage
    vault, _note = _damaged_shelf(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When a negative limit is given
    result = runner.invoke(app, ["repair", "--limit", "-1"])

    # Then it is refused. Sliced as given, -1 meant every note but the last
    # (#129 review).
    assert result.exit_code != 0


def test_repair_says_so_when_a_confirmed_repair_changed_nothing(monkeypatch, tmp_path):
    # Given a reader's answer for a note that changed after it was reported
    vault, _note = _damaged_shelf(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(monkeypatch, None)
    _answer_text(monkeypatch, "Søren Kierkegaard")
    monkeypatch.setattr("libris.cli.apply_encoding_repair", lambda repair: False)

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then it is not counted as repaired (#129 review)
    assert "no longer holds what was reported" in result.output
    assert "Repaired 0 note(s)" in result.output


def test_repair_names_the_status_when_google_books_fails(monkeypatch, tmp_path):
    # Given a lookup that fails with a server error
    import httpx

    vault, _note = _damaged_shelf(tmp_path)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _fail(self, gid):
        request = httpx.Request("GET", "https://example.invalid")
        raise httpx.HTTPStatusError(
            "unavailable",
            request=request,
            response=httpx.Response(503, request=request),
        )

    monkeypatch.setattr("libris.cli.GoogleBooksClient.get_volume", _fail)
    _answer_text(monkeypatch, "")

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then the status is named, so a reader can tell an outage from a lookup
    # that will never succeed (#129 review)
    assert result.exit_code == 0, result.output
    assert "HTTP 503" in result.output


# --- #129 second review -----------------------------------------------------


def test_repair_does_not_prompt_any_part_of_a_note_whose_frontmatter_breaks(
    monkeypatch, tmp_path
):
    # Given a note whose frontmatter will not parse, damaged there and in its
    # body too
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Broken.md").write_text(
        "---\ntitle: [S�ren\n---\n\n## Notes\n\nDiscours de la m�thode\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _never(message, default="", **_kwargs):
        raise AssertionError(f"prompted for {default!r}, which cannot be written")

    monkeypatch.setattr("questionary.text", _never)

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then the body is not prompted either. No edit to a note whose frontmatter
    # will not parse can be written, so its answer would be thrown away (#129
    # second review).
    assert result.exit_code == 0, result.output
    assert "by hand" in result.output


def test_repair_reports_the_strings_it_changed_not_the_answers_it_took(
    monkeypatch, tmp_path
):
    # Given a note with two damaged strings, both answered, of which the write
    # manages only one
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Note.md").write_text(
        '---\ntitle: "S�ren"\nauthors:\n  - "S�ren Kierkegaard"\n'
        "---\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_text(monkeypatch, lambda default: default.replace("�", "ø"))
    monkeypatch.setattr("libris.cli.apply_encoding_repair", lambda repair: 1)

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then the count is what was written, not what was asked (#129 second review)
    assert "Repaired 1 string(s)" in result.output


def test_repair_puts_a_later_twins_answer_on_that_twin(monkeypatch, tmp_path):
    # Given two identical damaged authors, and a reader who skips the first
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Twins.md"
    note.write_text(
        '---\ntitle: Poems\nauthors:\n  - "V�lez"\n  - "V�lez"\n'
        "---\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    answers = iter(["", "Vález"])
    _answer_text(monkeypatch, lambda default: next(answers))

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then the answer lands on the author it was typed for
    from libris.markdown import read_frontmatter

    assert read_frontmatter(note)["authors"] == ["V�lez", "Vález"]


def test_repair_leaves_a_note_it_cannot_write_without_prompting(monkeypatch, tmp_path):
    # Given a file on the Shelf with no frontmatter, damaged only in its text -
    # reported under the body, with no marker saying it cannot be written
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Loose.md").write_text("Just text about m�thode.\n", encoding="utf-8")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _never(message, default="", **_kwargs):
        raise AssertionError(f"prompted for {default!r}, which cannot be written")

    monkeypatch.setattr("questionary.text", _never)

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then it is left for a hand repair rather than taking an answer that would
    # be refused (#129 third review)
    assert result.exit_code == 0, result.output
    assert "by hand" in result.output


def test_repair_offers_the_blurb_only_to_the_callout_copy_of_a_twin(
    monkeypatch, tmp_path
):
    # Given a quotation in the reader's notes identical to a damaged line of the
    # description callout, and a volume whose description holds that sentence
    from libris.api import BookCandidate

    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Discourse.md"
    note.write_text(
        '---\ntitle: "Discourse"\ngoogle_books_id: vol1\n---\n\n'
        "## Notes\n\n> Discours de la m�thode\n\n"
        "> [!abstract]- Description\n> Discours de la m�thode\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _volume(
        monkeypatch,
        BookCandidate(
            title="Discourse",
            authors=[],
            google_books_id="vol1",
            description="Discours de la méthode",
        ),
    )
    # The reader presses Enter at both prompts
    offered = _answer_text(monkeypatch, lambda default: default)

    # When the repair runs
    result = runner.invoke(app, ["repair"])
    assert result.exit_code == 0, result.output

    # Then the reader's quotation was offered itself, and only the callout's copy
    # the blurb. Looked up by field and text, both prompts took the callout's
    # suggestion and Enter wrote the blurb over the reader's words (#129 fourth
    # review).
    assert offered == ["> Discours de la m�thode", "> Discours de la méthode"]
    text = note.read_text(encoding="utf-8")
    assert "## Notes\n\n> Discours de la m�thode\n" in text
    assert "> [!abstract]- Description\n> Discours de la méthode\n" in text


def test_repair_names_each_note_left_for_a_rename(monkeypatch, tmp_path):
    # Given a note damaged only in its filename, which this command leaves alone
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "S�ren.md").write_text(
        '---\ntitle: "Either-Or"\n---\n\n## Notes\n\nMine.\n', encoding="utf-8"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then the note is named, not only counted. #78 asks for the notes wanting a
    # rename to be recorded, and a count cannot be acted on (#129 fifth review).
    assert result.exit_code == 0, result.output
    assert "S�ren.md" in result.output


def _confirm_with(monkeypatch, answer=True):
    """Answer every questionary.confirm with `answer`."""

    def _confirm(_message, **_kwargs):
        class _Answer:
            def ask(self):
                return answer

        return _Answer()

    monkeypatch.setattr("questionary.confirm", _confirm)


def _filename_damaged_note(vault, name, title, author):
    """A note whose filename lost a character but whose frontmatter is clean."""
    note = vault / name
    note.write_text(
        f'---\ntitle: "{title}"\nauthors:\n  - "{author}"\n---\n\n## Notes\n\nMine.\n',
        encoding="utf-8",
    )
    return note


def test_repair_rename_renames_a_note_whose_filename_lost_a_character(
    monkeypatch, tmp_path
):
    # Given a note whose filename carries the lost character and whose
    # frontmatter is already repaired - which is every one of the 38 left on the
    # real Shelf after parts 1 and 2 (#78)
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = _filename_damaged_note(
        vault, "Jane Eyre - Charlotte Bront�.md", "Jane Eyre", "Charlotte Bronte"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _confirm_with(monkeypatch, True)

    # When the repair is asked to rename
    result = runner.invoke(app, ["repair", "--rename"])

    # Then the file takes the name its frontmatter says it should have
    assert result.exit_code == 0, result.output
    assert (vault / "Jane Eyre - Charlotte Bronte.md").exists()
    assert not note.exists()


def test_repair_leaves_filenames_alone_without_the_flag(monkeypatch, tmp_path):
    # Given the same note, and a repair run that was not asked to rename
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = _filename_damaged_note(
        vault, "Jane Eyre - Charlotte Bront�.md", "Jane Eyre", "Charlotte Bronte"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When it runs
    result = runner.invoke(app, ["repair"])

    # Then nothing is renamed: this rewrites wikilinks across the vault, so it
    # happens because it was asked for, not as a side effect of a repair
    assert result.exit_code == 0, result.output
    assert note.exists()
    assert not (vault / "Jane Eyre - Charlotte Bronte.md").exists()


def test_repair_rename_leaves_a_note_whose_frontmatter_is_still_damaged(
    monkeypatch, tmp_path
):
    # Given a note damaged in both its filename and its title, whose title the
    # reader leaves alone when asked
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "S�ren Kierkegaard.md"
    note.write_text(
        '---\ntitle: "S�ren Kierkegaard"\nauthors:\n  - "Kierkegaard"\n'
        "---\n\n## Notes\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_text(monkeypatch, "")
    _confirm_with(monkeypatch, True)

    # When the repair is asked to rename
    result = runner.invoke(app, ["repair", "--rename"])

    # Then it renames nothing: the name it would write still carries the lost
    # character, so renaming would move the damage rather than repair it
    assert result.exit_code == 0, result.output
    assert note.exists()
    assert not any("�" not in p.name for p in vault.glob("*.md"))


def test_repair_rename_says_when_the_frontmatter_cannot_be_read(monkeypatch, tmp_path):
    # Given a note whose filename lost a character and whose frontmatter will not
    # parse, so nothing can say what the file should be called
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = vault / "Jane Eyre - Charlotte Bront�.md"
    note.write_text("---\ntitle: [unclosed\n---\n\n## Notes\n", encoding="utf-8")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _confirm_with(monkeypatch, True)

    # When the repair is asked to rename
    result = runner.invoke(app, ["repair", "--rename"])

    # Then it says the frontmatter cannot be read, rather than that the note has
    # no title or author. The two want different things from the reader - one a
    # note repaired by hand, the other a title typed into it - and the lookup
    # answers None for both (#135 review).
    assert result.exit_code == 0, result.output
    assert note.exists()
    assert "invalid or missing frontmatter" in result.output
    assert "no title or author" not in result.output


def test_repair_rename_reports_a_collision_and_renames_nothing(monkeypatch, tmp_path):
    # Given a damaged filename whose canonical name is already taken by another
    # note - which is the Calendar of Wisdom pair on the real Shelf
    vault = tmp_path / "shelf"
    vault.mkdir()
    damaged = _filename_damaged_note(
        vault, "Jane Eyre - Charlotte Bront�.md", "Jane Eyre", "Charlotte Bronte"
    )
    taken = _filename_damaged_note(
        vault, "Jane Eyre - Charlotte Bronte.md", "Jane Eyre", "Charlotte Bronte"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _confirm_with(monkeypatch, True)

    # When the repair is asked to rename
    result = runner.invoke(app, ["repair", "--rename"])

    # Then both notes are still there and the collision is said, rather than one
    # note being written over the other
    assert result.exit_code == 0, result.output
    assert damaged.exists()
    assert taken.exists()
    assert "already exists" in result.output


def test_repair_rename_leaves_the_note_alone_when_the_answer_is_no(
    monkeypatch, tmp_path
):
    # Given a damaged filename and a reader who declines the rename
    vault = tmp_path / "shelf"
    vault.mkdir()
    note = _filename_damaged_note(
        vault, "Jane Eyre - Charlotte Bront�.md", "Jane Eyre", "Charlotte Bronte"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _confirm_with(monkeypatch, False)

    # When the repair is asked to rename
    result = runner.invoke(app, ["repair", "--rename"])

    # Then the file keeps its name. Renaming is per note and confirmed, as every
    # other write in this command is.
    assert result.exit_code == 0, result.output
    assert note.exists()
    assert not (vault / "Jane Eyre - Charlotte Bronte.md").exists()


def test_repair_rename_points_the_wikilinks_at_the_new_name(monkeypatch, tmp_path):
    # Given a note linking to the damaged one by its damaged name
    vault = tmp_path / "shelf"
    vault.mkdir()
    _filename_damaged_note(
        vault, "Jane Eyre - Charlotte Bront�.md", "Jane Eyre", "Charlotte Bronte"
    )
    linking = vault / "Reading Log.md"
    linking.write_text(
        "---\ntitle: Log\n---\n\nSee [[Jane Eyre - Charlotte Bront�]].\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    monkeypatch.setattr("libris.cli.get_obsidian_vault_root", lambda: vault)
    # The linking note holds the damaged name in its body, so it is itself a
    # note that has lost a character and `repair` asks about that line. Left
    # alone here: what this test is about is the sweep that follows the rename.
    _answer_text(monkeypatch, "")
    _confirm_with(monkeypatch, True)

    # When the repair renames it
    result = runner.invoke(app, ["repair", "--rename"])

    # Then the link points at the new name. A rename that leaves the links behind
    # is what made this half of #78 wait for the sweep to be safe (#128, #132).
    assert result.exit_code == 0, result.output
    assert "[[Jane Eyre - Charlotte Bronte]]" in linking.read_text(encoding="utf-8")


def test_repair_says_a_not_a_book_note_records_that_it_is_not_one(
    monkeypatch, tmp_path
):
    # Given a damaged note whose volume id records that it is not a book
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Pamphlet.md").write_text(
        '---\ntitle: "S�ren"\ngoogle_books_id: _not_a_book\n---\n\n## Notes\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_text(monkeypatch, "")

    # When the repair runs
    result = runner.invoke(app, ["repair"])

    # Then it says what that sentinel records. `_not_a_book` is not a lookup that
    # found nothing, and saying Google Books has no such book misstates why the
    # API was not asked (#129 fifth review).
    assert result.exit_code == 0, result.output
    assert "records that it is not a book" in result.output


# --- a rewrite never recreates a note removed while it ran (#128) -----------


def _removed_before(monkeypatch, target, name):
    """Wrap `target` so it removes the note called `name` before running."""
    module_path, attribute = target.rsplit(".", 1)
    import importlib

    module = importlib.import_module(module_path)
    real = getattr(module, attribute)

    def _wrapped(path, *args, **kwargs):
        if path.name == name:
            path.unlink(missing_ok=True)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(module, attribute, _wrapped)


def _legacy_note(vault, name):
    """A note the repair pass rewrites, because it lacks the current fields."""
    path = vault / name
    path.write_text(
        f"---\ntitle: {path.stem}\nstatus: To Read\n---\n\n## Notes\n",
        encoding="utf-8",
    )
    return path


def test_cleanup_reports_a_note_removed_while_it_ran_and_carries_on(
    monkeypatch, tmp_path
):
    # Given two notes due a repair, one of them removed as the pass reaches it
    vault = tmp_path / "shelf"
    vault.mkdir()
    gone = _legacy_note(vault, "Gone.md")
    kept = _legacy_note(vault, "Kept.md")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _removed_before(monkeypatch, "libris.cli.ensure_frontmatter_fields", "Gone.md")

    # When cleanup runs over the Shelf
    result = runner.invoke(app, ["cleanup"])

    # Then the vanished note is reported and skipped, not recreated, and the
    # sweep still repairs the rest of the Shelf. One note moving mid-run ended
    # the whole pass in a traceback (#128).
    assert result.exit_code == 0, result.output
    assert "Gone.md is gone" in result.output
    assert not gone.exists()
    assert "  - type/book\n" in kept.read_text(encoding="utf-8")


def test_clean_reports_a_note_removed_before_it_was_written(monkeypatch, tmp_path):
    # Given a note picked for cleaning, removed before the repair reaches it
    vault = tmp_path / "shelf"
    vault.mkdir()
    gone = _legacy_note(vault, "Gone.md")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_prompts(monkeypatch, "Gone.md", "Read")
    _removed_before(monkeypatch, "libris.cli.ensure_frontmatter_fields", "Gone.md")

    # When it is cleaned
    result = runner.invoke(app, ["clean"])

    # Then the command says so and stops, and nothing is recreated (#128)
    assert result.exit_code == 1
    assert "Gone.md is gone" in result.output
    assert not gone.exists()


def test_auto_enrichment_leaves_a_vanished_note_to_the_command_running_it(
    monkeypatch, tmp_path
):
    # Given a note enriched from Google Books, removed before the auto-enriched
    # callout is appended to it
    from libris import cli as cli_module
    from libris.api import BookCandidate

    path = tmp_path / "Dune.md"
    path.write_text("---\ntitle: Dune\nisbn: null\n---\n\n## Notes\n", encoding="utf-8")
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search",
        lambda self, query: [
            BookCandidate(title="Dune", authors=["Frank Herbert"], isbn="9780441013593")
        ],
    )
    real_enrich = cli_module.update_frontmatter_from_book

    def _enriched_then_removed(file_path, book):
        changed = real_enrich(file_path, book)
        file_path.unlink()
        return changed

    monkeypatch.setattr(
        "libris.cli.update_frontmatter_from_book", _enriched_then_removed
    )

    # When it is auto-enriched
    # Then the vanished note raises to the command running it, which reports it
    # once, at the boundary of the note it was working on - and it is not
    # recreated to take the callout. Caught here and returned as False, a gone
    # note looked like a book with no match to every caller (#131 second review).
    with pytest.raises(FileNotFoundError):
        cli_module._enrich_auto(path, [])
    assert not path.exists()


def test_autoenrich_reports_a_note_removed_while_it_ran_and_carries_on(
    monkeypatch, tmp_path
):
    # Given two notes due enrichment, one of them removed as it is reached
    from libris.api import BookCandidate

    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("Gone", "Kept"):
        (vault / f"{name}.md").write_text(
            f"---\ntitle: {name}\nisbn: null\n---\n\n## Notes\n", encoding="utf-8"
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search",
        lambda self, query: [
            BookCandidate(title="Gone" if "Gone" in query else "Kept", authors=["A"])
        ],
    )
    _removed_before(monkeypatch, "libris.cli.update_frontmatter_from_book", "Gone.md")

    # When autoenrich runs over the Shelf
    result = runner.invoke(app, ["autoenrich"])

    # Then the vanished note is reported and skipped, not recreated, and the run
    # goes on to the rest of the Shelf (#128)
    assert result.exit_code == 0, result.output
    assert "Gone.md is gone" in result.output
    assert not (vault / "Gone.md").exists()

    # And the run really did go on: the note after it was enriched. Checking only
    # that Gone.md stayed gone would pass a run that stopped there (#131 review).
    from libris.markdown import read_frontmatter

    assert read_frontmatter(vault / "Kept.md")["authors"] == ["A"]

    # And the vanished note is not counted as already complete, which is what
    # the skipped total says (#131 review)
    assert "Skipped (already complete): 0" in result.output


def test_migrate_reports_notes_it_could_not_write(monkeypatch, tmp_path):
    # Given two notes due a migration, one removed after it was planned
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("Gone.md", "Kept.md"):
        (vault / name).write_text(
            "---\ntitle: A Book\nStatus: Read\n---\n\n## Notes\n", encoding="utf-8"
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _confirm(_message, **_kwargs):
        class _Answer:
            def ask(self):
                return True

        return _Answer()

    monkeypatch.setattr("questionary.confirm", _confirm)

    from libris import cli as cli_module

    real_apply = cli_module.apply_migration

    def _one_removed(plans):
        (vault / "Gone.md").unlink()
        return real_apply(plans)

    monkeypatch.setattr("libris.cli.apply_migration", _one_removed)

    # When the migration is applied
    result = runner.invoke(app, ["migrate", "--apply"])

    # Then it says one note could not be written, rather than counting a note it
    # brought back from its plan (#128)
    assert result.exit_code == 0, result.output
    assert "Migrated 1 notes." in result.output
    assert "1 could not be written" in result.output
    assert not (vault / "Gone.md").exists()


def test_merge_keeps_the_secondary_when_the_primary_is_removed_mid_merge(
    monkeypatch, tmp_path
):
    # Given two copies of one Book, and the primary removed before the merged
    # note is written
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("A.md", "B.md"):
        (vault / name).write_text(
            "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nisbn: '9780441013593'\n"
            "google_books_id: gb1\n---\n\n## Notes\n\nMine.\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    from libris import cli as cli_module

    real_write = cli_module.write_merged_book

    def _primary_removed(
        primary_path, merged_frontmatter, merged_body, *args, **kwargs
    ):
        primary_path.unlink()
        return real_write(
            primary_path, merged_frontmatter, merged_body, *args, **kwargs
        )

    monkeypatch.setattr("libris.cli.write_merged_book", _primary_removed)

    # When the pair is auto-merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then the secondary survives and the primary is not recreated. Written with
    # `write_note`, the primary came back from memory and the secondary was
    # deleted after it (#128).
    assert result.exit_code == 0, result.output
    assert "is gone" in result.output
    assert len(list(vault.glob("*.md"))) == 1


def _choose_first(monkeypatch):
    """Answer every questionary select with its first choice."""

    def _select(_message, choices=None, **_kwargs):
        class _Answer:
            def ask(self):
                return choices[0]

        return _Answer()

    monkeypatch.setattr("questionary.select", _select)


def test_interactive_enrichment_leaves_a_vanished_note_to_the_command_running_it(
    monkeypatch, tmp_path
):
    # Given a note removed while the reader chose its match from Google Books
    from libris import cli as cli_module
    from libris.api import BookCandidate

    path = tmp_path / "Dune.md"
    path.write_text("---\ntitle: Dune\nisbn: null\n---\n\n## Notes\n", encoding="utf-8")
    candidate = BookCandidate(
        title="Dune", authors=["Frank Herbert"], isbn="9780441013593"
    )
    _choose_first(monkeypatch)
    _removed_before(monkeypatch, "libris.cli.update_frontmatter_from_book", "Dune.md")

    # When the chosen match is applied
    # Then it raises to the command running it, rather than returning False - which
    # `autoenrich --interactive` counted as a book already complete and
    # `cleanup --rename` could not count as gone (#131 second review)
    with pytest.raises(FileNotFoundError):
        cli_module._enrich_interactive(path, results=[candidate])
    assert not path.exists()


def test_cleanup_does_not_call_the_shelf_up_to_date_when_a_note_vanished(
    monkeypatch, tmp_path
):
    # Given a Shelf whose only note due a repair is removed as cleanup reaches it
    vault = tmp_path / "shelf"
    vault.mkdir()
    _legacy_note(vault, "Gone.md")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _removed_before(monkeypatch, "libris.cli.ensure_frontmatter_fields", "Gone.md")

    # When cleanup runs
    result = runner.invoke(app, ["cleanup"])

    # Then the summary does not say everything is up to date - the note was never
    # repaired - and it counts the note that was gone (#131 review)
    assert result.exit_code == 0, result.output
    assert "All books are already up to date" not in result.output
    assert "1 note(s) were gone" in result.output


def test_merge_counts_a_merge_whose_secondary_vanished_after_it_was_written(
    monkeypatch, tmp_path
):
    # Given two copies of one Book, and the secondary removed after the merged
    # note is written but before the secondary is deleted
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("A.md", "B.md"):
        (vault / name).write_text(
            "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nisbn: '9780441013593'\n"
            "google_books_id: gb1\n---\n\n## Notes\n\nMine.\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    from libris import cli as cli_module

    real_delete = cli_module.delete_secondary_file

    def _already_gone(secondary_path, *args):
        secondary_path.unlink()
        return real_delete(secondary_path, *args)

    monkeypatch.setattr("libris.cli.delete_secondary_file", _already_gone)

    # When the pair is auto-merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then the merge is reported as done - the merged note was written, and the
    # secondary it would have deleted is already gone. One handler caught both
    # the write and the delete, so this said "Nothing merged" about a merge that
    # had happened (#131 review).
    assert result.exit_code == 0, result.output
    assert "Nothing merged" not in result.output
    assert "Merge complete: 1 duplicate(s) merged" in result.output
    assert len(list(vault.glob("*.md"))) == 1


# --- #131 second review: a vanished note is handled per unit of work -------


def _duplicate_pair(vault):
    """Two copies of one Book, as `merge --auto` finds and merges them."""
    for name in ("A.md", "B.md"):
        (vault / name).write_text(
            "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nisbn: '9780441013593'\n"
            "google_books_id: gb1\n---\n\n## Notes\n\nMine.\n",
            encoding="utf-8",
        )


def test_clean_rename_reports_a_note_removed_before_it_is_renamed(
    monkeypatch, tmp_path
):
    # Given a note repaired by `clean --rename`, then removed before the rename
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Gone.md").write_text(
        "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nstatus: To Read\n---\n\n"
        "## Notes\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_prompts(monkeypatch, "Gone.md", "Read")
    _removed_before(monkeypatch, "libris.cli.rename_book_file", "Gone.md")

    # When it is cleaned and renamed
    result = runner.invoke(app, ["clean", "--rename"])

    # Then the command says the note is gone and stops. The rename ran outside
    # the repair's handler and ended in a traceback (#131 second review).
    assert result.exit_code == 1
    assert "Gone.md is gone" in result.output
    assert not (vault / "Gone.md").exists()
    assert not (vault / "Dune - Frank Herbert.md").exists()


def test_cleanup_rename_does_not_call_names_canonical_when_a_note_vanished(
    monkeypatch, tmp_path
):
    # Given a Shelf whose only note is removed as `cleanup --rename` reaches it
    vault = tmp_path / "shelf"
    vault.mkdir()
    _legacy_note(vault, "Gone.md")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _removed_before(monkeypatch, "libris.cli.ensure_frontmatter_fields", "Gone.md")

    # When cleanup runs with renaming
    result = runner.invoke(app, ["cleanup", "--rename"])

    # Then the summary does not say every file already has its canonical name -
    # the gone note was never looked at (#131 second review)
    assert result.exit_code == 0, result.output
    assert "All files already have canonical names" not in result.output
    assert "1 note(s) were gone" in result.output


def test_autoenrich_reports_a_note_removed_before_it_was_read(monkeypatch, tmp_path):
    # Given two notes due enrichment, one removed before the run first reads it
    from libris.api import BookCandidate
    from libris.markdown import read_frontmatter as read_note_frontmatter

    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("Gone", "Kept"):
        (vault / f"{name}.md").write_text(
            f"---\ntitle: {name}\nisbn: null\n---\n\n## Notes\n", encoding="utf-8"
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search",
        lambda self, query: [
            BookCandidate(title="Gone" if "Gone" in query else "Kept", authors=["A"])
        ],
    )
    _removed_before(monkeypatch, "libris.cli.read_frontmatter", "Gone.md")

    # When autoenrich runs
    result = runner.invoke(app, ["autoenrich"])

    # Then the vanished note is reported and the run goes on. The first read of
    # each note ran outside any handler and ended the run (#131 second review).
    assert result.exit_code == 0, result.output
    assert "Gone.md is gone" in result.output
    assert read_note_frontmatter(vault / "Kept.md")["authors"] == ["A"]


def test_autoenrich_interactive_counts_a_note_removed_while_a_match_was_chosen(
    monkeypatch, tmp_path
):
    # Given a note with two plausible matches, removed while the reader chooses
    from libris.api import BookCandidate

    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Gone.md").write_text(
        "---\ntitle: Gone\nisbn: null\n---\n\n## Notes\n", encoding="utf-8"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search",
        lambda self, query: [
            BookCandidate(title="Gone One", authors=["A"]),
            BookCandidate(title="Gone Two", authors=["B"]),
        ],
    )
    _choose_first(monkeypatch)
    _removed_before(monkeypatch, "libris.cli.update_frontmatter_from_book", "Gone.md")

    # When autoenrich runs interactively
    result = runner.invoke(app, ["autoenrich", "--interactive"])

    # Then the note is counted as gone, not as already complete. The interactive
    # helper returned False, which this loop could not tell from a skip (#131
    # second review).
    assert result.exit_code == 0, result.output
    assert "Gone (moved or removed while running): 1" in result.output
    assert "Skipped (already complete): 0" in result.output


def test_merge_reports_a_group_whose_note_vanished_before_it_was_merged(
    monkeypatch, tmp_path
):
    # Given two copies of one Book, one removed while the group is being shown
    vault = tmp_path / "shelf"
    vault.mkdir()
    _duplicate_pair(vault)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _removed_before(monkeypatch, "libris.cli.read_frontmatter", "B.md")

    # When the duplicates are merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then the group is reported and skipped, and nothing is merged. Showing the
    # group and choosing its primary both read the notes before the handler, so
    # one vanishing there ended the command (#131 second review).
    assert result.exit_code == 0, result.output
    assert "is gone" in result.output
    assert "Merge complete: 0 duplicate(s) merged" in result.output
    assert (vault / "A.md").exists()


def test_merge_says_a_moved_secondary_was_not_deleted(monkeypatch, tmp_path):
    # Given two copies of one Book, and the secondary moved - not removed - after
    # the merged note is written
    vault = tmp_path / "shelf"
    vault.mkdir()
    _duplicate_pair(vault)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    from libris import cli as cli_module

    real_delete = cli_module.delete_secondary_file

    def _moved(secondary_path, *args):
        secondary_path.rename(
            secondary_path.with_name(f"{secondary_path.stem} moved.md")
        )
        return real_delete(secondary_path, *args)

    monkeypatch.setattr("libris.cli.delete_secondary_file", _moved)

    # When the pair is auto-merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then the merge is counted, but the command does not claim the secondary is
    # gone: a missing path cannot tell a deletion from a move, and a moved copy is
    # still on the Shelf carrying the merged note's identity (#131 second review)
    assert result.exit_code == 0, result.output
    assert "Merge complete: 1 duplicate(s) merged" in result.output
    assert "not deleted" in result.output
    assert "libris doctor" in result.output


def test_enrich_reports_a_note_removed_while_a_match_was_chosen(monkeypatch, tmp_path):
    # Given a note removed while the reader chooses its match
    from libris.api import BookCandidate

    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Dune.md").write_text(
        "---\ntitle: Dune\nisbn: null\n---\n\n## Notes\n", encoding="utf-8"
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search",
        lambda self, query: [
            BookCandidate(title="Dune", authors=["Frank Herbert"], isbn="9780441013593")
        ],
    )

    def _text(_message, default="", **_kwargs):
        class _Answer:
            def ask(self):
                return default

        return _Answer()

    monkeypatch.setattr("questionary.text", _text)
    _choose_first(monkeypatch)
    _removed_before(monkeypatch, "libris.cli.update_frontmatter_from_book", "Dune.md")

    # When it is enriched
    result = runner.invoke(app, ["enrich", "Dune.md"])

    # Then the command says the note is gone and exits 1, as `clean` does, and
    # nothing is recreated (#131 second review)
    assert result.exit_code == 1
    assert "Dune.md is gone" in result.output
    assert not (vault / "Dune.md").exists()


# --- #131 third review ----------------------------------------------------


def test_the_auto_enrich_callout_does_not_recreate_a_note_removed_after_it_was_read(
    monkeypatch, tmp_path
):
    # Given a note the auto-enrich callout is being added to, removed after the
    # callout step has read it - the YAML is rendered in exactly that gap
    import yaml

    from libris import cli as cli_module

    path = tmp_path / "Dune.md"
    path.write_text("---\ntitle: Dune\ntags: Book\n---\n\n## Notes\n", encoding="utf-8")
    real_dump = yaml.dump

    def _dump(*args, **kwargs):
        path.unlink(missing_ok=True)
        return real_dump(*args, **kwargs)

    monkeypatch.setattr(yaml, "dump", _dump)

    # When the callout is added
    # Then the note is not recreated to take it. The other test of this path
    # removed the note before the read, so it would still pass if this write
    # created missing files again (#131 third review).
    with pytest.raises(FileNotFoundError):
        cli_module._append_auto_enrich_note(path, "Dune", "Dune")
    assert not path.exists()


def test_autoenrich_dry_run_does_not_count_a_vanished_note_as_would_be_enriched(
    monkeypatch, tmp_path
):
    # Given two notes due enrichment, one removed before the dry run reads it
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("Gone", "Kept"):
        (vault / f"{name}.md").write_text(
            f"---\ntitle: {name}\nisbn: null\n---\n\n## Notes\n", encoding="utf-8"
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _removed_before(monkeypatch, "libris.cli.read_frontmatter", "Gone.md")

    # When autoenrich runs as a dry run
    result = runner.invoke(app, ["autoenrich", "--dry-run"])

    # Then the vanished note is not counted as one that would be enriched, and is
    # reported as gone. The dry run returns before the full summary, so it was
    # summed into the would-enrich count and never mentioned (#131 third review).
    assert result.exit_code == 0, result.output
    assert "Dry run: 1 book(s) would be enriched" in result.output
    assert "Gone (moved or removed while running): 1" in result.output


def test_a_long_damaged_string_is_excerpted_around_what_was_lost():
    # Given a description callout of the length the real Shelf holds, damaged in
    # two places far apart
    from libris.cli import _excerpt_damage

    value = "A" * 200 + "�" + "B" * 200 + "�" + "C" * 200

    # When it is rendered for the report
    excerpt = _excerpt_damage(value)

    # Then both losses are shown in context and the filler between them is not
    assert excerpt.count("�") == 2
    assert len(excerpt) < len(value) / 2
    assert "..." in excerpt


def test_a_short_damaged_string_is_shown_whole():
    # Given a damaged author name
    from libris.cli import _excerpt_damage

    # When it is rendered
    # Then it is printed outright - excerpting it would only hide it
    assert _excerpt_damage("S�ren Kierkegaard") == "S�ren Kierkegaard"


def test_doctor_reports_a_contested_identity(tmp_path, monkeypatch):
    # Given two Book Notes claiming one Libris ID and naming one ISBN
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("a.md", "b.md"):
        (vault / name).write_text(
            "---\nlibris_id: 01AAAAAAAAAAAAAAAAAAAAAAAA\ntitle: A Book\n"
            'authors:\n  - An Author\nisbn: "9780000000001"\n---\n\nBody.\n',
            encoding="utf-8",
        )
    before = {p.name: p.read_bytes() for p in vault.glob("*.md")}
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When the doctor runs
    result = CliRunner().invoke(app, ["doctor"])

    # Then the contested identity is reported, both notes named, and the fact
    # that points at merging travels with it
    assert result.exit_code == 0
    assert "1 Libris ID(s) are claimed by more than one note" in result.output
    assert "01AAAAAAAAAAAAAAAAAAAAAAAA" in result.output
    assert "a.md" in result.output and "b.md" in result.output
    assert "Both name ISBN 9780000000001" in result.output
    assert "Nothing is merged or re-minted here" in result.output

    # And nothing was written
    assert {p.name: p.read_bytes() for p in vault.glob("*.md")} == before


def test_doctor_reports_both_kinds_of_damage_together(tmp_path, monkeypatch):
    # Given a Shelf with a contested identity and, separately, a lost character
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("a.md", "b.md"):
        (vault / name).write_text(
            "---\nlibris_id: 01AAAAAAAAAAAAAAAAAAAAAAAA\ntitle: A Book\n"
            "authors:\n  - An Author\n---\n\nBody.\n",
            encoding="utf-8",
        )
    (vault / "lost.md").write_text(
        "---\nlibris_id: 01BBBBBBBBBBBBBBBBBBBBBBBB\ntitle: Either-Or\n"
        'authors:\n  - "S�ren Kierkegaard"\ngoogle_books_id: vol1\n---\n\nBody.\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When the doctor runs
    result = CliRunner().invoke(app, ["doctor"])

    # Then both are reported. One check finding nothing must not hide the other.
    assert result.exit_code == 0
    assert "claimed by more than one note" in result.output
    assert "have lost a character" in result.output


def test_doctor_does_not_claim_different_books_when_an_isbn_is_missing(
    tmp_path, monkeypatch
):
    # Given two notes contesting an identity where only one names an ISBN
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "has.md").write_text(
        "---\nlibris_id: 01AAAAAAAAAAAAAAAAAAAAAAAA\ntitle: A Book\n"
        'isbn: "9780000000001"\n---\n\nBody.\n',
        encoding="utf-8",
    )
    (vault / "none.md").write_text(
        "---\nlibris_id: 01AAAAAAAAAAAAAAAAAAAAAAAA\ntitle: A Book\n---\n\nBody.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When the doctor runs
    result = CliRunner().invoke(app, ["doctor"])

    # Then it says it does not know, rather than asserting they differ
    assert result.exit_code == 0
    assert "names no ISBN" in result.output
    # The specific claim, not the bare word: asserting "different" is absent
    # would start failing the day any unrelated line of doctor output used it.
    assert "different ISBNs" not in result.output


# --- `libris status` writes what the MCP tools write (#97, #43) -------------


def _answer_prompts(monkeypatch, filename, new_status):
    """Stand in for the two prompts `libris status` asks.

    Each prompt is patched with its own answer rather than one stand-in that
    decides by looking at `choices`. The first version did that, and it made
    the tests below meaningless: a filename deliberately absent from `choices` -
    which is the whole point of typing something the Shelf does not hold - fell
    through and answered the *status* prompt instead, so the command never saw
    the name under test and the assertion passed for the wrong reason.
    """

    def _answering(value):
        def _ask(_message, choices=None, **kwargs):
            class _Answer:
                def ask(self):
                    return value

            return _Answer()

        return _ask

    monkeypatch.setattr("questionary.autocomplete", _answering(filename))
    monkeypatch.setattr("questionary.select", _answering(new_status))


def test_marking_a_book_reading_stamps_the_date_it_was_started(monkeypatch, tmp_path):
    # Given a book on the Shelf that has not been started
    from libris.api import BookCandidate
    from libris.markdown import create_book_note, read_frontmatter

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _answer_prompts(monkeypatch, path.name, "Reading")

    # When it is marked Reading from the CLI
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output

    # Then the date is stamped, as it already was through MCP. The same act left
    # two different notes depending on which Surface did it (#97).
    frontmatter = read_frontmatter(path)
    assert frontmatter["status"] == "Reading"
    assert frontmatter["date_started"] == date.today().isoformat()

    # And the reader is told, because a stamped date is indistinguishable from a
    # stated one afterwards (ADR 0024).
    assert "date_started" in result.output


def test_marking_a_book_read_stamps_the_date_it_was_finished(monkeypatch, tmp_path):
    # Given a book on the Shelf
    from libris.api import BookCandidate
    from libris.markdown import create_book_note, read_frontmatter

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _answer_prompts(monkeypatch, path.name, "Read")

    # When it is marked Read
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output

    # Then the finish date is stamped
    assert read_frontmatter(path)["date_finished"] == date.today().isoformat()


def test_a_date_already_set_is_not_overwritten(monkeypatch, tmp_path):
    # Given a book already marked as started on a day the reader stated
    from libris.api import BookCandidate
    from libris.markdown import (
        create_book_note,
        read_frontmatter,
        set_frontmatter_fields,
    )

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )
    set_frontmatter_fields(path, {"date_started": "2019-03-12"})
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _answer_prompts(monkeypatch, path.name, "Reading")

    # When it is marked Reading again
    assert runner.invoke(app, ["status"]).exit_code == 0

    # Then the reader's own date stands. Re-marking a dated book must not
    # rewrite it - a re-read is not something the Library models.
    assert read_frontmatter(path)["date_started"] == "2019-03-12"


def test_a_note_without_an_identity_is_updated_rather_than_refused(
    monkeypatch, tmp_path
):
    # Given a note written by hand outside Libris, carrying no libris_id
    from libris.markdown import read_frontmatter

    path = tmp_path / "Handwritten.md"
    path.write_text(
        "---\ntitle: Handwritten\nauthors:\n  - Someone\nstatus: To Read\n"
        "date_added: 2019-03-12\n---\n\n## Notes\n\nMine.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _answer_prompts(monkeypatch, path.name, "Reading")

    # When its status is updated
    result = runner.invoke(app, ["status"])

    # Then the update goes through. Refusing to set a status would be a strange
    # place for a reader to learn their note lacked an identity - and a write by
    # path does not need one (#125).
    assert result.exit_code == 0, result.output
    frontmatter = read_frontmatter(path)
    assert frontmatter["status"] == "Reading"

    # And none is minted. Setting a status is not the place to decide a note's
    # identity, and minting existed only to feed a lookup this command no longer
    # makes.
    assert "libris_id" not in frontmatter


def test_status_reports_a_note_gone_before_the_write(monkeypatch, tmp_path):
    # Given a picked note that is removed before the write reaches it
    from libris import service
    from libris.api import BookCandidate
    from libris.markdown import create_book_note

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )
    real = service.set_frontmatter_fields

    def _removed_first(target, updates):
        target.unlink()
        real(target, updates)

    monkeypatch.setattr(service, "set_frontmatter_fields", _removed_first)
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _answer_prompts(monkeypatch, path.name, "Reading")

    # When its status is set
    result = runner.invoke(app, ["status"])

    # Then the command says so and exits, rather than ending in a traceback
    # (#127 review). An exception escaping into CliRunner leaves exit code 1
    # too, so the output is what tells the two apart.
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert f"No Book Note is at {path.name}" in result.output
    assert not path.exists()


def test_status_reads_only_the_note_it_was_asked_about(monkeypatch, tmp_path):
    # Given a Shelf of several books, and a record of every note parsed
    from libris import markdown
    from libris.api import BookCandidate

    vault = tmp_path / "shelf"
    vault.mkdir()
    paths = [
        markdown.create_book_note(
            BookCandidate(title=title, authors=["Someone"]), vault
        )
        for title in ("Dune", "Piranesi", "Mercy", "Hild")
    ]
    chosen = paths[1]

    parsed = []
    real = markdown.read_frontmatter
    monkeypatch.setattr(
        markdown, "read_frontmatter", lambda path: (parsed.append(path), real(path))[1]
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_prompts(monkeypatch, chosen.name, "Reading")

    # When one of them has its status set
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output

    # Then no other note was parsed, and the chosen one was written. The command
    # is handed the note, and resolving it by identity parsed the whole Shelf to
    # find it again - 3,065 parses and 6 to 14 seconds against the real one
    # (#125).
    assert {Path(p) for p in parsed} <= {chosen}
    assert real(chosen)["status"] == "Reading"


def test_the_readers_own_writing_survives_a_status_change(monkeypatch, tmp_path):
    # Given a note whose body is the reader's own
    from libris.api import BookCandidate
    from libris.markdown import create_book_note

    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), tmp_path
    )
    body = (
        "\n## Notes\n\n    an indented block\n\nAnd a line saying status: unreliable.\n"
    )
    path.write_text(
        path.read_text(encoding="utf-8").split("\n---\n")[0] + "\n---\n" + body,
        encoding="utf-8",
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: tmp_path)
    _answer_prompts(monkeypatch, path.name, "Read")

    # When the status changes
    assert runner.invoke(app, ["status"]).exit_code == 0

    # Then the body is untouched - indentation, stray "status:" and all. This is
    # #92 and #99 in the one command that now writes through a different path.
    assert path.read_text(encoding="utf-8").endswith(body)


# --- a typed answer is not a path (#124 review) -----------------------------


@pytest.mark.parametrize(
    "typed",
    [
        "../../escaped.md",
        "nonexistent.md",
        "Dune - Frank Herbert.md.bak",
    ],
    ids=["walks-out", "not-on-the-shelf", "near-miss"],
)
def test_status_refuses_a_name_that_is_not_on_the_shelf(monkeypatch, tmp_path, typed):
    # Given a Shelf with one book, and a file above it that must not be touched
    from libris.api import BookCandidate
    from libris.markdown import create_book_note

    vault = tmp_path / "shelf"
    vault.mkdir()
    create_book_note(BookCandidate(title="Dune", authors=["Frank Herbert"]), vault)
    outside = tmp_path / "escaped.md"
    outside.write_text(
        "---\ntitle: Not a Book Note\n---\n\nLeave me alone.\n", encoding="utf-8"
    )
    before = outside.read_bytes()

    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_prompts(monkeypatch, typed, "Reading")

    # When someone types it at the prompt, which autocomplete allows because it
    # offers completions but returns free text
    result = runner.invoke(app, ["status"])

    # Then nothing is written and it says why. `vault / "../../escaped.md"`
    # walks out of the Shelf, and an absolute name replaces it outright, so
    # the status could have been written into a file that is not a note.
    assert result.exit_code == 1
    assert "is on the Shelf" in result.output
    assert outside.read_bytes() == before


def test_status_refuses_an_absolute_path(monkeypatch, tmp_path):
    # Given a Shelf, and a file elsewhere entirely
    from libris.api import BookCandidate
    from libris.markdown import create_book_note

    vault = tmp_path / "shelf"
    vault.mkdir()
    create_book_note(BookCandidate(title="Dune", authors=["Frank Herbert"]), vault)
    outside = tmp_path / "elsewhere.md"
    outside.write_text("---\ntitle: Elsewhere\n---\n\nMine.\n", encoding="utf-8")
    before = outside.read_bytes()

    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_prompts(monkeypatch, str(outside), "Reading")

    # When an absolute path is typed
    result = runner.invoke(app, ["status"])

    # Then it is refused. `Path(shelf) / "/abs/path"` is the absolute path, so
    # joining discards the Shelf entirely rather than nesting under it.
    assert result.exit_code == 1
    assert outside.read_bytes() == before


def test_enrich_refuses_a_filename_that_is_not_on_the_shelf(monkeypatch, tmp_path):
    # Given a Shelf and a file outside it
    vault = tmp_path / "shelf"
    vault.mkdir()
    (vault / "Dune - Frank Herbert.md").write_text(
        "---\ntitle: Dune\n---\n\nBody.\n", encoding="utf-8"
    )
    outside = tmp_path / "elsewhere.md"
    outside.write_text("---\ntitle: Elsewhere\n---\n\nMine.\n", encoding="utf-8")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    # When it is passed as the argument, which takes a filename and not a path
    result = runner.invoke(app, ["enrich", str(outside)])

    # Then it is refused rather than enriched
    assert result.exit_code == 1
    assert "is on the Shelf" in result.output


def test_status_writes_the_note_picked_when_another_claims_its_identity(
    monkeypatch, tmp_path
):
    # Given two notes claiming one Libris ID, as the real Shelf holds (#75)
    from libris.markdown import read_frontmatter

    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("Aaa First.md", "Zzz Second.md"):
        (vault / name).write_text(
            "---\nlibris_id: 01AAAAAAAAAAAAAAAAAAAAAAAA\n"
            f"title: {name[:-3]}\nauthors:\n  - Someone\nstatus: To Read\n---\n\nMine.\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_prompts(monkeypatch, "Zzz Second.md", "Read")

    # When the second of them is picked
    result = runner.invoke(app, ["status"])

    # Then the note picked is the note written. Resolved by identity, this wrote
    # to the first claimant while reporting the one that was picked - a write to
    # the wrong book announced as a write to the right one (ADR 0003). #124
    # refused the write to stop that; writing by path cannot land elsewhere, so
    # there is nothing left to refuse (#125).
    assert result.exit_code == 0, result.output
    assert "Zzz Second.md" in result.output
    assert read_frontmatter(vault / "Zzz Second.md")["status"] == "Read"
    assert read_frontmatter(vault / "Aaa First.md")["status"] == "To Read"


def test_status_refuses_a_note_that_is_a_link_out_of_the_shelf(monkeypatch, tmp_path):
    # Given a file outside the Shelf, and an in-vault note that is a link to it
    vault = tmp_path / "shelf"
    vault.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\ntitle: Outside\nauthors:\n  - Someone\nstatus: To Read\n---\n\nMine.\n",
        encoding="utf-8",
    )
    link = vault / "Linked.md"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("this platform does not permit creating a symlink unprivileged")

    before = outside.read_bytes()
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _answer_prompts(monkeypatch, "Linked.md", "Reading")

    # When it is picked
    result = runner.invoke(app, ["status"])

    # Then nothing outside the Shelf is written. Checking the name against the
    # Shelf says the name is there; it says nothing about where the file leads,
    # and `list_books` follows a symlink when it decides what is a file.
    assert result.exit_code == 1
    assert "outside the Shelf" in result.output
    assert outside.read_bytes() == before


def test_the_book_picker_matches_anywhere_in_the_name(monkeypatch, tmp_path):
    # Given a Shelf
    from libris.api import BookCandidate
    from libris.markdown import create_book_note

    vault = tmp_path / "shelf"
    vault.mkdir()
    path = create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]), vault
    )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    asked = {}

    def _autocomplete(_message, choices=None, **kwargs):
        asked.update(kwargs)

        class _Answer:
            def ask(self):
                return path.name

        return _Answer()

    monkeypatch.setattr("questionary.autocomplete", _autocomplete)
    monkeypatch.setattr(
        "questionary.select",
        lambda _m, choices=None, **k: type("A", (), {"ask": lambda s: "Reading"})(),
    )

    # When a book is picked
    assert runner.invoke(app, ["status"]).exit_code == 0

    # Then the prompt matches anywhere in the filename, not only at the start.
    # Every other test here stubs the prompt and ignores its arguments, so
    # deleting this option would have left the suite green while #43 quietly
    # regressed to prefix-only matching - and a Shelf of "The ..." titles is
    # exactly where that is useless.
    assert asked.get("match_middle") is True


def test_a_shelf_that_is_not_there_is_reported_rather_than_raised(
    monkeypatch, tmp_path
):
    # Given a configured Shelf that has since been deleted
    gone = tmp_path / "deleted-shelf"
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: gone)

    # When a command that scans it runs
    result = runner.invoke(app, ["status"])

    # Then it says so. Configured is not the same as present, and every command
    # otherwise reached its first scan and ended in a traceback naming
    # os.scandir. `enrich` used to report this and stopped when its own
    # File-not-found check was replaced by the Shelf membership check.
    assert result.exit_code == 1
    assert "The Shelf is not there" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


# --- a note edited while a command worked is not overwritten (#132) ----------


def _edited_while_it_worked(monkeypatch, path, text):
    """Edit `path` while the repair pass is working on that same note.

    The repair pass reads a note, works out its new text and writes it back. The
    edit lands inside that window, which is what a sync client or a save in
    Obsidian does.

    Keyed on the title of the note being repaired, which `_legacy_note` writes
    from its filename. Keyed on the first call instead, the edit landed while
    the pass was working on whichever note the Shelf listed first: on Linux that
    was the other note, so the target was already edited by the time it was
    read, nothing had changed under it, and the test passed the bug.
    """
    from libris import markdown

    real = markdown.standardize_title

    def _edit_once(title):
        if title == path.stem:
            path.write_text(text, encoding="utf-8")
        return real(title)

    monkeypatch.setattr(markdown, "standardize_title", _edit_once)


def test_cleanup_reports_a_note_edited_while_it_ran_and_carries_on(
    monkeypatch, tmp_path
):
    # Given two notes due a repair, one of them edited as the pass works on it
    vault = tmp_path / "shelf"
    vault.mkdir()
    edited = _legacy_note(vault, "Edited.md")
    kept = _legacy_note(vault, "Kept.md")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _edited_while_it_worked(
        monkeypatch,
        edited,
        "---\ntitle: Edited\nstatus: To Read\n---\n\n## Notes\n\nTyped in Obsidian.\n",
    )

    # When cleanup runs over the Shelf
    result = runner.invoke(app, ["cleanup"])

    # Then the edit survives, it is reported rather than passed over in silence,
    # and the rest of the Shelf is still repaired (#132)
    assert result.exit_code == 0, result.output
    assert "Typed in Obsidian." in edited.read_text(encoding="utf-8")
    assert "changed" in result.output
    assert "libris_id" in kept.read_text(encoding="utf-8")


def test_cleanup_rename_does_not_call_names_canonical_when_a_note_changed(
    monkeypatch, tmp_path
):
    # Given a Shelf whose only note changes while cleanup --rename repairs it, so
    # no rename is ever attempted
    vault = tmp_path / "shelf"
    vault.mkdir()
    edited = _legacy_note(vault, "Edited.md")
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)
    _edited_while_it_worked(
        monkeypatch,
        edited,
        "---\ntitle: Edited\nstatus: To Read\n---\n\n## Notes\n\nTyped in Obsidian.\n",
    )

    # When cleanup runs with --rename
    result = runner.invoke(app, ["cleanup", "--rename"])

    # Then it does not claim every filename is canonical - nothing was looked at,
    # the same reason a vanished note suppresses it (#131 second review, #133)
    assert result.exit_code == 0, result.output
    assert "All files already have canonical names." not in result.output
    assert "1 note(s) changed" in result.output


def test_merge_says_a_secondary_that_went_missing_after_the_merge_read_it(
    monkeypatch, tmp_path
):
    # Given two copies of one Book, the secondary removed after the merge read it
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("A.md", "B.md"):
        (vault / name).write_text(
            "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nisbn: '9780441013593'\n"
            "google_books_id: gb1\n---\n\n## Notes\n\nMine.\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    from libris import cli as cli_module

    real_check = cli_module.check_auto_merge

    def _secondary_removed_after_reading(primary, secondary):
        result = real_check(primary, secondary)
        secondary.unlink()
        return result

    monkeypatch.setattr("libris.cli.check_auto_merge", _secondary_removed_after_reading)

    # When the pair is auto-merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then it says when the note went missing. Left to the command's handler this
    # read "before the merge was read", which is untrue: the merge had already
    # been worked out from it (#133 review).
    assert result.exit_code == 0, result.output
    assert "before the merge was read" not in result.output
    assert "while the merge was being decided" in result.output


def test_merge_keeps_a_secondary_edited_between_the_check_and_the_delete(
    monkeypatch, tmp_path
):
    # Given two copies of one Book, the secondary edited after it was checked and
    # after the merged note was written - the last instant before the deletion
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("A.md", "B.md"):
        (vault / name).write_text(
            "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nisbn: '9780441013593'\n"
            "google_books_id: gb1\n---\n\n## Notes\n\nMine.\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    from libris import cli as cli_module

    real_write = cli_module.write_merged_book

    def _edit_secondary_after_writing(primary_path, *args, **kwargs):
        result = real_write(primary_path, *args, **kwargs)
        secondary_path = next(
            path for path in vault.glob("*.md") if path != primary_path
        )
        secondary_path.write_text(
            "---\ntitle: Dune\n---\n\n## Notes\n\nTyped in Obsidian.\n",
            encoding="utf-8",
        )
        return result

    monkeypatch.setattr("libris.cli.write_merged_book", _edit_secondary_after_writing)

    # When the pair is auto-merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then the merge counts as done, and the secondary is kept rather than
    # deleted: it holds writing the merged note never saw. Checked only before
    # the write, this instant deleted it (#133 review).
    assert result.exit_code == 0, result.output
    assert "was kept" in result.output
    assert len(list(vault.glob("*.md"))) == 2
    assert any(
        "Typed in Obsidian." in path.read_text(encoding="utf-8")
        for path in vault.glob("*.md")
    )


def test_merge_keeps_both_notes_when_the_secondary_is_edited_mid_merge(
    monkeypatch, tmp_path
):
    # Given two copies of one Book, the secondary edited after the merge read it
    # - the note the merge deletes, not the one it keeps
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("A.md", "B.md"):
        (vault / name).write_text(
            "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nisbn: '9780441013593'\n"
            "google_books_id: gb1\n---\n\n## Notes\n\nMine.\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    from libris import cli as cli_module

    real_check = cli_module.check_auto_merge

    def _edited_after_reading(primary, secondary):
        result = real_check(primary, secondary)
        secondary.write_text(
            "---\ntitle: Dune\n---\n\n## Notes\n\nTyped in Obsidian.\n",
            encoding="utf-8",
        )
        return result

    monkeypatch.setattr("libris.cli.check_auto_merge", _edited_after_reading)

    # When the pair is auto-merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then the secondary is not deleted and the edit survives. The merged text
    # was worked out from the secondary's older bytes, so deleting it would have
    # destroyed the only copy of that edit - worse than overwriting the primary,
    # which #132 fixed while leaving this open (#133 review).
    assert result.exit_code == 0, result.output
    assert "changed" in result.output
    assert len(list(vault.glob("*.md"))) == 2
    assert any(
        "Typed in Obsidian." in path.read_text(encoding="utf-8")
        for path in vault.glob("*.md")
    )


def test_the_auto_enrich_callout_refuses_a_note_edited_while_it_was_written(
    monkeypatch, tmp_path
):
    # Given a note edited between the callout being worked out and written
    from libris import cli as cli_module
    from libris.markdown import NoteChanged

    path = tmp_path / "Dune.md"
    path.write_text(
        "---\ntitle: Dune\ntags:\n  - book\n---\n\n## Notes\n", encoding="utf-8"
    )
    real = cli_module.load_book_frontmatter

    def _edited_meanwhile(text):
        path.write_text(
            "---\ntitle: Dune\ntags:\n  - book\n---\n\n## Notes\n\nTyped in Obsidian.\n",
            encoding="utf-8",
        )
        return real(text)

    monkeypatch.setattr(cli_module, "load_book_frontmatter", _edited_meanwhile)

    # When the callout is appended
    # Then it refuses, and the reader's writing survives. The callout is built
    # from the body as it was read, so writing it back replaces everything
    # written since (#132).
    with pytest.raises(NoteChanged):
        cli_module._append_auto_enrich_note(path, "Dune", "dune")
    assert "Typed in Obsidian." in path.read_text(encoding="utf-8")


def test_auto_enrichment_counts_a_book_whose_callout_was_refused_as_enriched(
    monkeypatch, tmp_path
):
    # Given a note edited after its enrichment was written but before the review
    # callout could be added - auto-enrichment writes twice
    from libris import cli as cli_module
    from libris.api import BookCandidate

    path = tmp_path / "Dune.md"
    path.write_text(
        "---\ntitle: Dune\nisbn: null\ngoogle_books_id: null\n---\n\n## Notes\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "libris.cli.GoogleBooksClient.search",
        lambda self, q: [
            BookCandidate(title="Dune", authors=["Frank Herbert"], isbn="9780441013593")
        ],
    )
    real = cli_module.load_book_frontmatter

    def _edited_meanwhile(text):
        path.write_text(
            "---\ntitle: Dune\nisbn: '9780441013593'\n---\n\n## Notes\n"
            "\nTyped in Obsidian.\n",
            encoding="utf-8",
        )
        return real(text)

    monkeypatch.setattr(cli_module, "load_book_frontmatter", _edited_meanwhile)
    unmatched: list[str] = []

    # When the book is auto-enriched
    enriched = cli_module._enrich_auto(path, unmatched)

    # Then it counts as enriched, because it was: the enrichment landed and only
    # the callout was refused. Counted as not enriched, a rerun would pass the
    # book over - its fields are filled now - so it would never be tagged for
    # review, and the summary would call an enriched book untouched (#133 review).
    assert enriched is True
    assert "Typed in Obsidian." in path.read_text(encoding="utf-8")


def test_migrate_reports_notes_edited_since_they_were_planned(monkeypatch, tmp_path):
    # Given two notes due a migration, one edited while the reader read the diffs
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("Edited.md", "Kept.md"):
        (vault / name).write_text(
            "---\ntitle: A Book\nStatus: Read\n---\n\n## Notes\n", encoding="utf-8"
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    def _confirm(_message, **_kwargs):
        class _Answer:
            def ask(self):
                # Answered after the plans were made, which is where the reader's
                # own edit lands: the migration waits here.
                (vault / "Edited.md").write_text(
                    "---\ntitle: A Book\nStatus: Read\n---\n\n## Notes\n"
                    "\nTyped in Obsidian.\n",
                    encoding="utf-8",
                )
                return True

        return _Answer()

    monkeypatch.setattr("questionary.confirm", _confirm)

    # When the migration is applied
    result = runner.invoke(app, ["migrate", "--apply"])

    # Then the edited note keeps its edit and is counted as changed since it was
    # planned - not overwritten with text worked out before the edit, and not
    # reported as moved or removed, which it was not (#132)
    assert result.exit_code == 0, result.output
    assert "Migrated 1 notes." in result.output
    assert "1 changed since" in result.output
    assert "Typed in Obsidian." in (vault / "Edited.md").read_text(encoding="utf-8")


def test_merge_keeps_both_notes_when_the_primary_is_edited_mid_merge(
    monkeypatch, tmp_path
):
    # Given two copies of one Book, the primary edited after the merge read it
    vault = tmp_path / "shelf"
    vault.mkdir()
    for name in ("A.md", "B.md"):
        (vault / name).write_text(
            "---\ntitle: Dune\nauthors:\n  - Frank Herbert\nisbn: '9780441013593'\n"
            "google_books_id: gb1\n---\n\n## Notes\n\nMine.\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("libris.cli.get_vault_path", lambda: vault)

    from libris import cli as cli_module

    real_check = cli_module.check_auto_merge

    def _edited_after_reading(primary, secondary):
        result = real_check(primary, secondary)
        primary.write_text(
            "---\ntitle: Dune\n---\n\n## Notes\n\nTyped in Obsidian.\n",
            encoding="utf-8",
        )
        return result

    monkeypatch.setattr("libris.cli.check_auto_merge", _edited_after_reading)

    # When the pair is auto-merged
    result = runner.invoke(app, ["merge", "--auto"])

    # Then nothing is merged and nothing is deleted: the merge was worked out
    # from a note that no longer says that, and the reader's edit is not traded
    # for the secondary's deletion (#132)
    assert result.exit_code == 0, result.output
    assert "changed" in result.output
    assert len(list(vault.glob("*.md"))) == 2
    assert any(
        "Typed in Obsidian." in path.read_text(encoding="utf-8")
        for path in vault.glob("*.md")
    )


# --- libris sync (#173) ---


def _stopped_cleanly(result) -> bool:
    """Whether a command exited 1 on purpose, rather than crashing with exit 1."""
    return result.exit_code == 1 and type(result.exception) is SystemExit


def _sync_to_fakes(monkeypatch, tmp_path, intents=None):
    """Point `libris sync` at fake containers and a Shelf; return the containers.

    `intents` is the container queued changes are read from, for a test that
    puts some there. Otherwise it is empty.
    """
    pytest.importorskip("azure.core")
    from cosmos_fake import FakeContainer

    books, counts = FakeContainer(), FakeContainer()
    intents = intents if intents is not None else FakeContainer()
    by_name = {"books": books, "word_counts": counts, "intents": intents}
    reached = []

    def _connect(endpoint, database, *names):
        reached.append((endpoint, database))
        return [by_name[name] for name in names]

    monkeypatch.setattr("libris.cli.connect_container", _connect)
    config.set_book_vault_path(tmp_path)
    config.set_config(config.COSMOS_ENDPOINT_KEY, "https://cosmos.example")
    return books, counts, reached


def _shelved(vault, name, frontmatter):
    (vault / name).write_text(f"---\n{frontmatter}---\n", encoding="utf-8")


def test_sync_pushes_the_shelf_to_the_configured_account(monkeypatch, tmp_path):
    # Given a Shelf of two notes and a configured Cosmos endpoint
    books, counts, reached = _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    _shelved(tmp_path, "emma.md", "title: Emma\nlibris_id: 01E\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then both notes and the word counts go to that account
    assert result.exit_code == 0, result.output
    assert reached == [("https://cosmos.example", "libris")]
    assert sorted(books.items) == ["01D", "01E"]
    assert "word-counts" in counts.items
    assert "Pushed 2 note(s)" in result.output


def _queue_mistborn(intents, **fields):
    """Record an add-Intent for Mistborn, as the hosted server would."""
    from libris.intents import IntentQueue

    return IntentQueue(intents).record_add(
        BookCandidate(
            title="Mistborn", authors=["Brandon Sanderson"], google_books_id="mist-1"
        ),
        fields,
    )


def test_sync_applies_a_queued_add_and_pushes_it_in_the_same_run(monkeypatch, tmp_path):
    # Given a Shelf, and an add queued remotely
    from cosmos_fake import FakeContainer

    intents = FakeContainer()
    intent_id = _queue_mistborn(intents, status="Reading")
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path, intents=intents)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the note is written, the Intent applied, and the note pushed
    assert result.exit_code == 0, result.output
    libris_id = intents.items[intent_id]["libris_id"]
    assert intents.items[intent_id]["outcome"] == "applied"
    assert libris_id in books.items
    assert f"Added Mistborn ({libris_id}), queued remotely." in result.output
    assert "Pushed 2 note(s)" in result.output


def test_sync_says_a_queued_add_must_wait_and_exits_non_zero(
    monkeypatch, tmp_path, lock_note
):
    # Given an add queued remotely, and a note on the Shelf that cannot be read
    from cosmos_fake import FakeContainer

    intents = FakeContainer()
    intent_id = _queue_mistborn(intents)
    _sync_to_fakes(monkeypatch, tmp_path, intents=intents)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    lock_note(tmp_path / "dune.md", reads=True)

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the add waits for the next sync, and the run is reported unfinished
    assert _stopped_cleanly(result), result.output
    assert intents.items[intent_id]["pending"] is True
    assert "could not be applied yet" in result.output
    assert "Mistborn" in result.output


def test_sync_applies_a_queued_update_and_pushes_it_in_the_same_run(
    monkeypatch, tmp_path
):
    # Given Dune on the Shelf, and an update to it queued remotely
    from cosmos_fake import FakeContainer

    from libris.intents import IntentQueue

    intents = FakeContainer()
    intent_id = IntentQueue(intents).record_update("01D", {"status": "Read"}, "Dune")
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path, intents=intents)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\nstatus: Reading\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the note is changed, the Intent applied, and the change pushed
    assert result.exit_code == 0, result.output
    assert intents.items[intent_id]["outcome"] == "applied"
    assert "Updated Dune (01D), queued remotely." in result.output
    assert books.items["01D"]["frontmatter"]["status"] == "Read"


def test_sync_names_a_rejected_queued_update(monkeypatch, tmp_path):
    # Given an update queued remotely for a note no longer on the Shelf
    from cosmos_fake import FakeContainer

    from libris.intents import IntentQueue

    intents = FakeContainer()
    IntentQueue(intents).record_update("01X", {"status": "Read"}, "Emma")
    _sync_to_fakes(monkeypatch, tmp_path, intents=intents)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the rejection is named, with the Book and why
    assert "1 queued change(s) were rejected" in result.output
    assert "Emma: no note on the Shelf holds the Libris ID 01X" in result.output


def _rejection_queued_beside(monkeypatch, tmp_path):
    """A Shelf in a Vault folder, synced to fakes holding one rejected update.

    The Shelf is a folder of its own so the note sync writes beside it lands in
    this test's directory, not in the one every test's directory shares.
    """
    from cosmos_fake import FakeContainer

    from libris.intents import IntentQueue

    intents = FakeContainer()
    IntentQueue(intents).record_update("01X", {"status": "Read"}, "Emma")
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path, intents=intents)
    shelf = tmp_path / "Books"
    shelf.mkdir()
    config.set_book_vault_path(shelf)
    _shelved(shelf, "dune.md", "title: Dune\nlibris_id: 01D\n")
    return books


def test_sync_lists_a_rejection_in_the_note_beside_the_shelf(monkeypatch, tmp_path):
    # Given an update queued remotely for a note no longer on the Shelf
    _rejection_queued_beside(monkeypatch, tmp_path)

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the note beside the Shelf lists it, and the output says where
    assert result.exit_code == 0, result.output
    note = (tmp_path / "Libris sync.md").read_text(encoding="utf-8")
    assert "- [ ] **Emma**:" in note
    assert "1 rejected change(s) are listed in" in result.output


def test_a_note_that_cannot_be_written_still_lets_the_push_run(monkeypatch, tmp_path):
    # Given a rejection to list, and a note sync cannot write
    books = _rejection_queued_beside(monkeypatch, tmp_path)

    def _refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("libris.sync_note._write", _refuse)

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the Shelf is still pushed, but the run says so and exits non-zero,
    # since nobody would otherwise learn of the rejection
    assert "01D" in books.items
    assert "The note listing what did not apply was not updated" in result.output
    assert result.exit_code == 1


def test_a_note_left_for_the_next_sync_is_not_reported_as_listing_anything(
    monkeypatch, tmp_path
):
    # Given a rejection to list, and a note that changes while sync writes it
    from libris import sync_note

    books = _rejection_queued_beside(monkeypatch, tmp_path)
    real_render = sync_note.render

    def _render_then_edit(*args, **kwargs):
        text = real_render(*args, **kwargs)
        (tmp_path / sync_note.NOTE_NAME).write_text(
            f"{sync_note._MARKER}\nedited meanwhile\n", encoding="utf-8"
        )
        return text

    monkeypatch.setattr(sync_note, "render", _render_then_edit)

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the Shelf is pushed, but the run does not claim the rejection is
    # listed, says when it will be, and exits non-zero
    assert "01D" in books.items
    assert "are listed in" not in result.output
    assert "1 rejected change(s) will be listed there by the next sync" in result.output
    assert result.exit_code == 1


def test_sync_leaves_a_note_of_your_own_alone_and_still_pushes(monkeypatch, tmp_path):
    # Given a rejection to list, and a note of the person's own with its name
    books = _rejection_queued_beside(monkeypatch, tmp_path)
    mine = tmp_path / "Libris sync.md"
    mine.write_text("My own notes.\n", encoding="utf-8")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the note is untouched, the Shelf is pushed, and the run says why it
    # left the note and exits non-zero
    assert mine.read_text(encoding="utf-8") == "My own notes.\n"
    assert "01D" in books.items
    assert "was not written by libris" in result.output
    assert result.exit_code == 1


def _shelve_dune_and_emma(vault):
    _shelved(vault, "dune.md", "title: Dune\nlibris_id: 01D\n")
    _shelved(vault, "emma.md", "title: Emma\nlibris_id: 01E\n")


def test_a_queued_add_waits_out_a_missing_shelf_and_lands_when_it_returns(
    monkeypatch, tmp_path
):
    # Given a remote holding two books pushed from a Shelf that now scans
    # empty, as an unmounted drive's folder does - and an add queued remotely
    from cosmos_fake import FakeContainer

    intents = FakeContainer()
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path, intents=intents)
    _shelve_dune_and_emma(tmp_path)
    assert runner.invoke(app, ["sync"]).exit_code == 0
    (tmp_path / "dune.md").unlink()
    (tmp_path / "emma.md").unlink()
    intent_id = _queue_mistborn(intents)

    # When the Shelf is synced, and synced again as the scheduled task would
    first = runner.invoke(app, ["sync"])
    retried = runner.invoke(app, ["sync"])

    # Then on neither run is the add written into the empty folder, or settled,
    # and nothing the remote holds is deleted (#211 review)
    for result in (first, retried):
        assert _stopped_cleanly(result), result.output
        assert "Nothing queued remotely was applied" in result.output
        assert "holds none of the notes the remote" in result.output
    assert list(tmp_path.glob("*.md")) == []
    assert intents.items[intent_id]["pending"] is True
    assert {"01D", "01E"} <= set(books.items)

    # And once the drive is back, the next sync applies it
    _shelve_dune_and_emma(tmp_path)
    returned = runner.invoke(app, ["sync"])
    assert returned.exit_code == 0, returned.output
    assert intents.items[intent_id]["outcome"] == "applied"
    assert intents.items[intent_id]["libris_id"] in books.items


def test_sync_without_an_intents_container_still_pushes(monkeypatch, tmp_path):
    # Given an account deployed before remote writes, with no intents container
    pytest.importorskip("azure.core")
    from azure.core.exceptions import ResourceNotFoundError
    from cosmos_fake import FakeContainer

    class _Missing(FakeContainer):
        def query_items(self, *args, **kwargs):
            error = ResourceNotFoundError("Resource Not Found")
            error.status_code = 404
            raise error

    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path, intents=_Missing())
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then it says so, and pushes the Shelf all the same
    assert result.exit_code == 0, result.output
    assert "no intents container" in result.output
    assert sorted(books.items) == ["01D"]


def test_sync_refuses_two_notes_sharing_an_id_and_names_them(monkeypatch, tmp_path):
    # Given two notes claiming one Libris ID
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01SAME\n")
    _shelved(tmp_path, "dune-copy.md", "title: Dune\nlibris_id: 01SAME\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then it fails, naming the ID and both notes, and pushes nothing
    assert _stopped_cleanly(result)
    assert "01SAME" in result.output
    assert "dune.md" in result.output
    assert "dune-copy.md" in result.output
    assert "Nothing was pushed" in result.output
    assert books.items == {}


def test_sync_fails_when_the_word_counts_are_not_rebuilt(monkeypatch, tmp_path):
    # Given a word-counts container that refuses writes
    _, counts, _ = _sync_to_fakes(monkeypatch, tmp_path)
    counts.fail_writes = OSError("throttled")
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then it exits non-zero and says the counts are stale
    assert _stopped_cleanly(result)
    assert "word counts were not" in result.output
    assert "throttled" in result.output


def test_sync_names_a_note_it_could_not_push_and_fails(monkeypatch, tmp_path):
    # Given a note with no Libris ID beside one with
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    _shelved(tmp_path, "nameless.md", "title: Emma\n")

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then the rest go up, the missing one is named, and the exit says so
    assert list(books.items) == ["01D"]
    assert "nameless.md" in result.output
    assert "libris migrate" in result.output
    assert _stopped_cleanly(result)


def test_sync_without_an_endpoint_says_how_to_set_one(monkeypatch, tmp_path):
    # Given no Cosmos endpoint anywhere
    pytest.importorskip("azure.core")
    monkeypatch.delenv("LIBRIS_COSMOS_ENDPOINT", raising=False)
    config.set_book_vault_path(tmp_path)

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then it stops and says how to configure one
    assert _stopped_cleanly(result)
    assert "libris config --cosmos-endpoint" in result.output


def test_sync_reports_a_missing_sync_extra_clearly(monkeypatch):
    # Given libris installed without the sync extra
    monkeypatch.setitem(sys.modules, "azure.core.exceptions", None)

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then it says what to install rather than raising an ImportError
    assert _stopped_cleanly(result)
    assert "uv sync --extra sync" in result.output
    assert "uv tool install 'libris[sync]'" in result.output
    assert "Traceback" not in result.output


# --- libris sync pushes what changed (#174) ---


def test_a_second_sync_summarises_what_it_kept_and_deleted(monkeypatch, tmp_path):
    # Given a Shelf already synced
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    _shelved(tmp_path, "emma.md", "title: Emma\nlibris_id: 01E\n")
    runner.invoke(app, ["sync"])

    # When one note leaves and the Shelf is synced again
    (tmp_path / "emma.md").unlink()
    result = runner.invoke(app, ["sync"])

    # Then the summary says what was sent, kept and removed
    assert result.exit_code == 0, result.output
    assert "Pushed 0 note(s) to Cosmos; 1 unchanged, 1 deleted." in result.output
    assert list(books.items) == ["01D"]


def test_sync_stops_short_of_emptying_the_remote_and_says_how_to_go_on(
    monkeypatch, tmp_path
):
    # Given a Shelf already synced, which then scans empty
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    runner.invoke(app, ["sync"])
    (tmp_path / "dune.md").unlink()

    # When the Shelf is synced
    result = runner.invoke(app, ["sync"])

    # Then it stops, says why, names the way through, and deletes nothing
    assert _stopped_cleanly(result)
    assert "holds none of the notes the remote" in result.output
    assert "delete 1 of the 1 notes" in result.output
    assert "libris sync --allow-deletions" in result.output
    assert list(books.items) == ["01D"]

    # And given that, it deletes them
    result = runner.invoke(app, ["sync", "--allow-deletions"])
    assert result.exit_code == 0, result.output
    assert books.items == {}


def test_sync_says_when_deletions_waited_on_an_unreadable_note(
    monkeypatch, tmp_path, lock_note
):
    # Given a Shelf already synced
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    _shelved(tmp_path, "emma.md", "title: Emma\nlibris_id: 01E\n")
    runner.invoke(app, ["sync"])

    # When one note leaves while another cannot be read
    (tmp_path / "emma.md").unlink()
    lock_note(tmp_path / "dune.md", reads=True)
    result = runner.invoke(app, ["sync"])

    # Then the deletion waits, the run fails, and it says why
    assert _stopped_cleanly(result)
    assert "1 note(s) have left the Shelf but were not deleted" in result.output
    assert "01E" in books.items


def test_sync_says_a_repush_that_kept_old_copies_is_not_finished(
    monkeypatch, tmp_path, lock_note
):
    # Given a Shelf synced when words were split one way
    _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    _shelved(tmp_path, "emma.md", "title: Emma\nlibris_id: 01E\n")
    runner.invoke(app, ["sync"])
    from libris.store import SPLIT_VERSION

    # When the splitting changes while one note cannot be read
    monkeypatch.setattr("libris.cosmos_store.SPLIT_VERSION", SPLIT_VERSION + 1)
    lock_note(tmp_path / "emma.md", reads=True)
    result = runner.invoke(app, ["sync"])

    # Then it says the re-push is unfinished, and that the note keeps its copy
    assert _stopped_cleanly(result)
    assert "The re-push is not finished" in result.output
    assert "emma.md" in result.output
    assert "the copy from the last sync that sent them" in result.output

    # And once it can read every note, it says only that everything went again
    lock_note(tmp_path / "emma.md", reads=False)
    result = runner.invoke(app, ["sync"])
    assert result.exit_code == 0, result.output
    assert "pushed again" in result.output
    assert "not finished" not in result.output


def test_sync_while_another_runs_says_so(monkeypatch, tmp_path):
    # Given a sync already running on this PC
    books, _, _ = _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "dune.md", "title: Dune\nlibris_id: 01D\n")
    from libris.cosmos_store import _sync_lock

    # When another is started
    with _sync_lock():
        result = runner.invoke(app, ["sync"])

    # Then it stops cleanly, saying why, and pushes nothing
    assert _stopped_cleanly(result)
    assert "Another `libris sync` is running" in result.output
    assert books.items == {}


def test_sync_with_a_log_appends_each_run_to_it(monkeypatch, tmp_path):
    # Given a Shelf, and a log a scheduled task writes to
    _sync_to_fakes(monkeypatch, tmp_path)
    _shelved(tmp_path, "nameless.md", "title: Emma\n")
    log = tmp_path / "logs" / "sync.log"

    # When the Shelf is synced twice, once failing
    first = runner.invoke(app, ["sync", "--log", str(log)])
    (tmp_path / "nameless.md").unlink()
    second = runner.invoke(app, ["sync", "--log", str(log)])

    # Then both runs, and how each ended, are in the log rather than the console
    text = log.read_text(encoding="utf-8")
    assert text.count("== libris sync ") == 2
    assert "nameless.md" in text
    assert "Exit 1." in text
    assert text.rstrip().endswith("Exit 0.")
    assert first.exit_code == 1
    assert second.exit_code == 0
    assert "nameless.md" not in first.output


def test_sync_with_a_log_records_a_crash_there(monkeypatch, tmp_path):
    # Given a sync that crashes on something nobody planned for
    _sync_to_fakes(monkeypatch, tmp_path)

    def _crash(*args, **kwargs):
        raise RuntimeError("something unforeseen")

    monkeypatch.setattr("libris.cli.push_shelf", _crash)
    log = tmp_path / "sync.log"

    # When it runs with a log
    runner.invoke(app, ["sync", "--log", str(log)])

    # Then the traceback is in the log, where the person will look, and the run
    # ends with an exit line as every other run does
    text = log.read_text(encoding="utf-8")
    assert "Traceback" in text
    assert "something unforeseen" in text
    assert text.rstrip().endswith("Exit 1 (crashed).")
