"""Tests for `libris migrate osk`, which moves the Shelf into the OSK vault (ADR 0038)."""

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

import libris.migrate as migrate
from libris.cli import app
from libris.markdown import BookNote
from libris.migrate import (
    RoundTripFailed,
    apply_osk_migration,
    plan_osk_migration,
)

runner = CliRunner()

# Exocortex Book Notes as the Shelf holds them: ADR 0005's field names, the
# `## Notes` body of ADR 0009, and the `Book` tag.
_DUNE = """---
libris_id: 01DUNE00000000000000000000
title: Dune
authors:
  - "[[Frank Herbert (Person)|Frank Herbert]]"
isbn: "9780441013593"
page_count: 412
date_published: 1965-08-01
google_books_id: B1hSG45JCX4C
cover_thumbnail: http://books.google.com/dune
genres:
  - Fiction
  - Science Fiction
series:
  - "[[Dune Chronicles]]"
status: Read
priority: Low
rating: 0
format:
  - Audiobook
tags: Book
referred_by: "[[Reddit]]"
date_added: 2024-01-02
date_started:
date_finished: 2024-02-03
date_created: 2024-01-02T10:00
---

# Dune

## Notes

> [!abstract]- Description
> A desert planet.

# Highlights

The spice must flow.
"""

_EMMA = """---
libris_id: 01EMMA00000000000000000000
title: Emma
authors:
  - Jane Austen
isbn:
page_count:
date_published: 1815
google_books_id: ""
cover_thumbnail:
genres: []
series: Austen Novels
status: Not To Read
priority: Medium
rating: "2"
format:
tags:
  - book
  - review
  - Book
referred_by:
date_added: 2024-03-04
date_started:
date_finished:
---

# Emma

## Notes
"""

_NULL = """---
libris_id: 01NULL00000000000000000000
title: Hadith
authors:
  - "[[null]]"
date_published: 19??
series: []
status: To Read
priority:
rating:
tags: book, review
date_added: 2024-05-06
---

# Hadith

## Notes
"""

_TWO_SERIES = """---
libris_id: 01TWO000000000000000000000
title: The Scarecrow
authors:
  - Michael Connelly
series:
  - "[[Jack McEvoy]]"
  - "[[Harry Bosch]]"
status: Read
priority: High
tags: Book
date_added: 2024-07-08
---

# The Scarecrow

## Notes
"""

_BROKEN = "---\ntitle: [unclosed\n---\n\n# Broken\n"


@pytest.fixture
def exocortex(tmp_path) -> Path:
    """A Shelf holding a note for every clean-up and every refusal."""
    shelf = tmp_path / "Exocortex" / "Book List"
    shelf.mkdir(parents=True)
    for name, text in {
        "Dune - Frank Herbert.md": _DUNE,
        "Emma - Jane Austen.md": _EMMA,
        "Hadith.md": _NULL,
        "The Scarecrow - Michael Connelly.md": _TWO_SERIES,
        "Broken.md": _BROKEN,
    }.items():
        (shelf / name).write_text(text, encoding="utf-8")
    return shelf


@pytest.fixture
def osk(tmp_path) -> Path:
    """An empty Book notes folder inside an OSK vault."""
    vault = tmp_path / "OSK"
    (vault / ".obsidian").mkdir(parents=True)
    folder = vault / "30 Areas" / "32.03 Book notes"
    folder.mkdir(parents=True)
    return folder


def _plain(output: str) -> str:
    """Command output without colour codes.

    Typer's usage errors go through Rich, which colours them in CI and not
    locally: `'--from'` arrives wrapped in escape codes there, and a plain
    substring check passed here and failed in CI (#258).
    """
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())}


def _migrate(source: Path, target: Path, *extra: str):
    return runner.invoke(
        app, ["migrate", "osk", "--from", str(source), "--to", str(target), *extra]
    )


def _note(folder: Path, name: str) -> BookNote:
    note = BookNote.read(folder / name)
    assert note is not None, name
    return note


# --- the dry run ---


def test_a_dry_run_reports_every_count_and_writes_nothing(exocortex, osk):
    # Given a Shelf with a note for every clean-up and refusal
    before = _snapshot(exocortex)

    # When the migration is run without --apply
    result = _migrate(exocortex, osk)

    # Then every count is printed
    assert result.exit_code == 0, result.output
    for line in (
        "5 notes read.",
        "    3  to write",
        "    2  refused",
        "    1  whose writing moves into Key ideas",
        "    1  page_count -> pages",
        "    3  date_published -> published_on",
        "    2  series -> franchise",
        "    1  genres -> categories",
        "    1  format -> consumed_via",
        "    1  cover_thumbnail -> cover",
        "    3  the old Book tag dropped",
        "    1  rating 0 cleared (unrated)",
        "    1  a quoted rating read as a number",
        "    1  Not To Read became Abandoned",
        "    1  priority Low became 50 - Low",
        "    1  priority Medium became 40 - Medium",
        "    1  an unset priority became 99 - TBD",
        "    1  a [[null]] author removed",
        "    1  a one-item series became a single franchise",
        "    1  an empty series list became unset",
        "1 note(s) left with no author:\n  Hadith.md",
        "Hadith.md: published_on = '19??'",
        "The Scarecrow - Michael Connelly.md: names 2 series",
        "Broken.md: its frontmatter does not parse",
        "Dry run. Nothing written.",
    ):
        assert line in result.output, line

    # And nothing is written, to either folder
    assert list(osk.iterdir()) == []
    assert _snapshot(exocortex) == before


# --- a real run ---


def test_a_converted_note_reads_back_as_its_source_after_the_clean_ups(exocortex, osk):
    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")
    assert result.exit_code == 0, result.output
    assert "Wrote 3 notes" in result.output

    # Then the OSK loader reads each note as its source, under the new names
    dune = _note(osk, "Dune - Frank Herbert.md").frontmatter
    assert dune["authors"] == ["Frank Herbert"]
    assert dune["pages"] == 412
    assert dune["published_on"] == "1965-08-01"
    assert dune["cover"] == "http://books.google.com/dune"
    assert dune["categories"] == ["Fiction", "Science Fiction"]
    assert dune["franchise"] == "Dune Chronicles"
    assert dune["consumed_via"] == ["Audiobook"]
    assert dune["referred_by"] == "Reddit"
    assert dune["date_finished"] == "2024-02-03"
    # After the clean-ups: zero is unrated, Low is OSK's, the Book tag is gone
    assert dune["rating"] is None
    assert dune["priority"] == "50 - Low"
    assert dune["tags"] is None
    # And a field Libris does not model is carried verbatim
    assert dune["date_created"] == "2024-01-02T10:00"

    emma = _note(osk, "Emma - Jane Austen.md").frontmatter
    assert emma["status"] == "Abandoned"
    assert emma["date_finished"] is None  # no finish date invented
    assert emma["rating"] == 2
    assert emma["priority"] == "40 - Medium"
    assert emma["tags"] == ["review"]
    assert emma["franchise"] == "Austen Novels"

    hadith = _note(osk, "Hadith.md").frontmatter
    assert hadith["authors"] == []
    assert hadith["priority"] == "99 - TBD"
    assert hadith["tags"] == ["review"]
    assert hadith["published_on"] == "19??"
    assert hadith["franchise"] is None


def test_the_links_a_person_made_are_kept(exocortex, osk):
    # When the migration is applied
    _migrate(exocortex, osk, "--apply")

    # Then each link is on disk as it was written, under its field's new name
    text = (osk / "Dune - Frank Herbert.md").read_text(encoding="utf-8")
    assert '  - "[[Frank Herbert (Person)|Frank Herbert]]"\n' in text
    assert 'franchise: "[[Dune Chronicles]]"\n' in text
    assert 'referred_by: "[[Reddit]]"\n' in text


def test_the_readers_writing_moves_into_key_ideas_unchanged(exocortex, osk):
    # When the migration is applied
    _migrate(exocortex, osk, "--apply")

    # Then the writing under Notes is under Key ideas, its own heading included,
    # and the blurb is in its callout
    text = (osk / "Dune - Frank Herbert.md").read_text(encoding="utf-8")
    assert "## Key ideas\n# Highlights\n\nThe spice must flow.\n\n## References" in text
    assert "## Description\n> [!abstract]- Description\n> A desert planet.\n" in text
    assert "## Notes" not in text
    # And the note is an OSK book
    assert "  - type/book\n" in text


def test_the_source_folder_is_untouched(exocortex, osk):
    # Given the Shelf as it is
    before = _snapshot(exocortex)

    # When the migration is applied
    _migrate(exocortex, osk, "--apply")

    # Then not one byte of it changed
    assert _snapshot(exocortex) == before


def test_a_second_run_changes_nothing(exocortex, osk):
    # Given a Shelf migrated once
    _migrate(exocortex, osk, "--apply")
    after_first = _snapshot(osk)

    # When it is migrated again
    result = _migrate(exocortex, osk, "--apply")

    # Then nothing is written, and the report says so
    assert result.exit_code == 0, result.output
    assert "    0  to write" in result.output
    assert "    3  already converted, unchanged" in result.output
    assert _snapshot(osk) == after_first


def test_converting_a_converted_note_gives_it_back_unchanged(exocortex, osk, tmp_path):
    # Given a Shelf migrated once
    _migrate(exocortex, osk, "--apply")
    again = osk.parent / "Again"
    again.mkdir()

    # When the converted notes are migrated in turn
    result = _migrate(osk, again, "--apply")

    # Then each comes out exactly as it went in, with no clean-up to make
    assert result.exit_code == 0, result.output
    assert "Clean-ups" not in result.output
    assert _snapshot(again) == _snapshot(osk)


# --- refusing rather than guessing ---


# Each a way a converted note could fail to say what its source said, and the
# difference the check names for it. Applied to the rendered text, so each one
# reaches the check exactly as a renderer bug would.
_SEEDED = [
    ("pages: 412\n", "pages: 41\n", "pages: 412 came back as 41"),
    (
        "date_created: 2024-01-02T10:00\n",
        "",
        "date_created: '2024-01-02T10:00' came back as None",
    ),
    ("The spice must flow.", "The spice must.", "does not hold the reader's writing"),
    ("> A desert planet.", "> A planet.", "the description did not come back"),
    ("# Highlights\n", "", "the body lost the line '# Highlights'"),
    # `created` is filled from `date_added` when unset, and must be that
    (
        "created: 2024-01-02\n",
        "created: 2025-01-01\n",
        "created: '2024-01-02' came back as '2025-01-01'",
    ),
    ("aliases:\n  - Dune\n", "", "aliases: lost 'Dune'"),
    ("status: Read\n", "status: Read\nshelf: extra\n", "shelf: not in the source"),
]


@pytest.mark.parametrize(("was", "becomes", "named"), _SEEDED)
def test_a_seeded_difference_stops_the_run_before_anything_is_written(
    exocortex, osk, monkeypatch, was, becomes, named
):
    # Given a renderer that gets one thing about Dune wrong
    render = migrate.render_book_note

    def lossy(data, body, *, on_disk):
        text = render(data, body, on_disk=on_disk)
        if data.get("title") == "Dune":
            assert was in text, was
            text = text.replace(was, becomes)
        return text

    monkeypatch.setattr(migrate, "render_book_note", lossy)

    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")

    # Then the difference is named, the run stops, and nothing is written
    assert result.exit_code == 1, result.output
    assert "Dune - Frank Herbert.md: " in result.output
    assert named in result.output
    assert "Nothing was written." in result.output
    assert list(osk.iterdir()) == []


def test_applying_a_plan_that_failed_its_check_writes_nothing(
    exocortex, osk, monkeypatch
):
    # Given a plan in which one note did not read back
    plan = plan_osk_migration(exocortex, osk)
    plan.to_write[0].mismatches.append("seeded")

    # When it is applied anyway, past the command
    with pytest.raises(RoundTripFailed):
        apply_osk_migration(plan)

    # Then nothing is written
    assert list(osk.iterdir()) == []


def test_a_note_that_appears_in_the_target_while_migrating_is_left_alone(
    exocortex, osk, monkeypatch
):
    # Given a file that lands in the target after planning, before writing:
    # an Obsidian sync, or a second migration run alongside
    apply = migrate.apply_osk_migration
    arrived = osk / "Emma - Jane Austen.md"

    def _lands_first(plan):
        arrived.write_text("Synced in.\n", encoding="utf-8")
        return apply(plan)

    monkeypatch.setattr("libris.cli.apply_osk_migration", _lands_first)

    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")

    # Then that file is kept as it is and named, and the rest are written
    assert result.exit_code == 1, result.output
    assert "1 appeared in --to since they were read" in result.output
    assert "Wrote 2 notes" in result.output
    assert arrived.read_text(encoding="utf-8") == "Synced in.\n"


def test_a_note_already_in_the_target_and_different_is_left_alone(exocortex, osk):
    # Given a note in the target that someone has edited since migrating
    _migrate(exocortex, osk, "--apply")
    edited = osk / "Emma - Jane Austen.md"
    edited.write_text(
        edited.read_text(encoding="utf-8") + "My edit.\n", encoding="utf-8"
    )
    before = edited.read_bytes()

    # When the migration is run again
    result = _migrate(exocortex, osk, "--apply")

    # Then it is refused and named, not overwritten
    assert (
        "Emma - Jane Austen.md: is in the target already, and differs" in result.output
    )
    assert edited.read_bytes() == before


@pytest.mark.parametrize(
    ("args", "says"),
    [
        (["--to", "{osk}"], "Missing option '--from'"),
        (["--from", "{shelf}"], "Missing option '--to'"),
        (["--from", "{shelf}", "--to", "{outside}"], "not inside an Obsidian vault"),
        (["--from", "{shelf}", "--to", "{shelf}"], "overlap"),
        (["--from", "{missing}", "--to", "{osk}"], "--from is not a folder"),
    ],
)
def test_the_command_refuses_unless_it_knows_where_both_folders_are(
    exocortex, osk, tmp_path, args, says
):
    # Given paths: the Shelf, the OSK folder, a folder in no vault, none at all
    outside = tmp_path / "Not a vault"
    outside.mkdir()
    places = {
        "shelf": exocortex,
        "osk": osk,
        "outside": outside,
        "missing": tmp_path / "missing",
    }
    resolved = [arg.format(**places) for arg in args]

    # When the migration is run with them
    result = runner.invoke(app, ["migrate", "osk", *resolved])

    # Then it refuses, says why, and writes nothing
    assert result.exit_code != 0
    assert says in _plain(result.output)
    assert list(osk.iterdir()) == []
    assert list(outside.iterdir()) == []


def test_a_note_holding_both_spellings_of_a_field_is_refused(exocortex, osk):
    # Given a note with the old and the new name for one field
    (exocortex / "Both.md").write_text(
        "---\ntitle: Both\nseries: A\nfranchise: B\n---\n\n# Both\n", encoding="utf-8"
    )

    # When the migration plans it
    result = _migrate(exocortex, osk)

    # Then which one is the field is not guessed at
    assert "Both.md: holds both series and franchise" in result.output


def test_a_link_under_a_legacy_name_is_kept(exocortex, osk):
    # Given a note whose author is under the name cleanup migrates
    (exocortex / "Old.md").write_text(
        '---\ntitle: Old\nAuthor: "[[Leo Tolstoy]]"\ntags: Book\n---\n\n# Old\n\n## Notes\n',
        encoding="utf-8",
    )

    # When the migration is applied
    _migrate(exocortex, osk, "--apply")

    # Then it is an author, with its link
    assert '  - "[[Leo Tolstoy]]"\n' in (osk / "Old.md").read_text(encoding="utf-8")


def test_a_heading_the_reader_wrote_under_notes_is_kept(exocortex, osk):
    # Given writing under Notes with headings of OSK's names, the reader's own
    (exocortex / "Mine.md").write_text(
        "---\ntitle: Mine\n---\n\n# Mine\n\n## Notes\n\nFirst.\n\n"
        "## Key ideas\n\nSecond.\n\n## References\n-\n",
        encoding="utf-8",
    )

    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")

    # Then the old wrapper goes and every heading of theirs stays, under the new
    # one: the old layout's only heading is `## Notes` (#258 review)
    assert result.exit_code == 0, result.output
    text = (osk / "Mine.md").read_text(encoding="utf-8")
    assert "## Notes" not in text
    assert (
        "## Key ideas\nFirst.\n\n## Key ideas\n\nSecond.\n\n## References\n-\n\n"
        "## References\n-\n" in text
    )


def test_a_notes_heading_after_the_leaked_wrapper_is_kept(exocortex, osk):
    # Given a note the linter corrupted, whose writing has a Notes heading of its own
    (exocortex / "Leaked.md").write_text(
        "---\ntitle: Leaked\n---\n\n# Notes\n\nFirst.\n\n## Notes\n\nSecond.\n",
        encoding="utf-8",
    )

    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")

    # Then the reader's heading is under Key ideas with the rest (#258 review)
    assert result.exit_code == 0, result.output
    text = (osk / "Leaked.md").read_text(encoding="utf-8")
    assert "## Key ideas\nFirst.\n\n## Notes\n\nSecond.\n" in text


def test_a_book_titled_notes_converts_back_to_itself(exocortex, osk):
    # Given a book called Notes, migrated once
    (exocortex / "Notes.md").write_text(
        "---\ntitle: Notes\n---\n\n# Notes\n\n## Notes\n\nMine.\n", encoding="utf-8"
    )
    _migrate(exocortex, osk, "--apply")
    again = osk.parent / "Again"
    again.mkdir()

    # When the converted note is migrated in turn
    result = _migrate(osk, again, "--apply")

    # Then its title heading is not taken for the old wrapper: it comes back as
    # it went in (#258 review)
    assert result.exit_code == 0, result.output
    converted = (osk / "Notes.md").read_text(encoding="utf-8")
    assert "## Key ideas\nMine.\n" in converted
    assert (again / "Notes.md").read_text(encoding="utf-8") == converted


def test_an_empty_section_the_reader_wrote_does_not_stop_the_run(exocortex, osk):
    # Given writing under Notes with an empty References of the reader's own
    (exocortex / "Lists.md").write_text(
        "---\ntitle: Lists\n---\n\n# Lists\n\n## Notes\n\n"
        "## References\n-\n\n## Later\n\nMore writing.\n",
        encoding="utf-8",
    )

    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")

    # Then it reads back as written, and the run is not stopped (#258 review)
    assert result.exit_code == 0, result.output
    assert "did not read back" not in result.output
    text = (osk / "Lists.md").read_text(encoding="utf-8")
    assert "## Key ideas\n## References\n-\n\n## Later\n\nMore writing.\n" in text


def test_a_code_example_of_the_layouts_lists_is_kept_whole(exocortex, osk):
    # Given a note in the new layout, its own trailing lists deleted, whose
    # writing ends in a fenced Markdown example of those lists
    (exocortex / "Example.md").write_text(
        "---\ntitle: Example\n---\n\n# Example\n\n## Key ideas\nAn example:\n\n"
        "```markdown\n## References\n-\n\n## Related\n-\n```\n",
        encoding="utf-8",
    )

    # When the migration is applied, and the converted note migrated again
    result = _migrate(exocortex, osk, "--apply")
    again = osk.parent / "Again"
    again.mkdir()
    second = _migrate(osk, again, "--apply")

    # Then the example is whole under Key ideas, and comes back unchanged
    # (#258 review)
    assert result.exit_code == 0, result.output
    assert second.exit_code == 0, second.output
    text = (osk / "Example.md").read_text(encoding="utf-8")
    assert "```markdown\n## References\n-\n\n## Related\n-\n```\n" in text
    assert (again / "Example.md").read_text(encoding="utf-8") == text


def test_an_existing_created_must_come_back_unchanged(exocortex, osk, monkeypatch):
    # Given a note that has a `created` of its own, and a renderer that moves it
    (exocortex / "Made.md").write_text(
        "---\ntitle: Made\ncreated: 2020-05-05\ndate_added: 2024-01-01\n---\n\n"
        "# Made\n\n## Notes\n",
        encoding="utf-8",
    )
    render = migrate.render_book_note

    def moves_created(data, body, *, on_disk):
        text = render(data, body, on_disk=on_disk)
        return text.replace("created: 2020-05-05\n", "created: 2024-01-01\n")

    monkeypatch.setattr(migrate, "render_book_note", moves_created)

    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")

    # Then the change is named and nothing is written
    assert result.exit_code == 1, result.output
    assert "Made.md: created: '2020-05-05' came back as '2024-01-01'" in result.output
    assert list(osk.iterdir()) == []


def test_a_priority_that_is_not_one_value_is_refused_not_fatal(exocortex, osk):
    # Given a note whose priority is a list
    (exocortex / "Odd.md").write_text(
        "---\ntitle: Odd\npriority: []\n---\n\n# Odd\n\n## Notes\n",
        encoding="utf-8",
    )

    # When the migration plans the Shelf
    result = _migrate(exocortex, osk)

    # Then that note is refused and named, and the rest are still planned
    assert result.exit_code == 0, result.output
    assert "Odd.md: has a priority that is not one value ([])" in result.output
    assert "    3  to write" in result.output


def test_a_note_that_fails_to_convert_is_refused_and_the_rest_planned(
    exocortex, osk, monkeypatch
):
    # Given a value somewhere in one note that the conversion cannot handle
    read = migrate._read_exocortex

    def _breaks_on_emma(raw):
        if raw.get("title") == "Emma":
            raise TypeError("an odd shape")
        return read(raw)

    monkeypatch.setattr(migrate, "_read_exocortex", _breaks_on_emma)

    # When the migration plans the Shelf
    result = _migrate(exocortex, osk)

    # Then that note is named, rather than the plan ending for every note
    assert result.exit_code == 0, result.output
    assert (
        "Emma - Jane Austen.md: could not be converted (TypeError: an odd shape)"
        in (result.output)
    )
    assert "    2  to write" in result.output


def test_a_scalar_alias_is_one_alias(exocortex, osk):
    # Given a note whose one alias is written as a scalar
    (exocortex / "Arrakis.md").write_text(
        "---\ntitle: Dune Messiah\naliases: Arrakis\n---\n\n# Dune Messiah\n\n## Notes\n",
        encoding="utf-8",
    )

    # When the migration is applied
    result = _migrate(exocortex, osk, "--apply")

    # Then it is kept as one alias, beside the title, not read a letter at a time
    assert result.exit_code == 0, result.output
    assert _note(osk, "Arrakis.md").frontmatter["aliases"] == [
        "Arrakis",
        "Dune Messiah",
    ]


# --- the Book tag, in every spelling the Shelf holds ---


@pytest.mark.parametrize(
    ("tags", "kept", "dropped"),
    [
        ("Book", None, True),
        ("book", None, True),
        (["Book"], None, True),
        (["book", "Book"], None, True),
        ("book, review", ["review"], True),
        (["Book, review", "Book"], ["review"], True),
        (["book", "review", 1], ["review", 1], True),
        # Not the Book tag: the reader's own, carried as written
        (["books"], ["books"], False),
        ("review", "review", False),
        (["Sci-Fi, Classic"], ["Sci-Fi, Classic"], False),
        (None, None, False),
    ],
)
def test_every_spelling_of_the_book_tag_is_dropped(tags, kept, dropped):
    assert migrate._without_book_tag(tags) == (kept, dropped)


# --- the old migrations ---


def test_the_old_migrations_and_their_commands_are_gone():
    # The Exocortex migrations would rewrite an OSK body back to `## Notes`
    for name in (
        "plan_migration",
        "plan_note_migration",
        "plan_format_migration",
        "plan_note_format_migration",
        "plan_isbn_migration",
        "apply_migration",
    ):
        assert not hasattr(migrate, name), name

    # And `migrate` is a group whose only command is `osk`
    result = runner.invoke(app, ["migrate", "--apply"])
    assert result.exit_code != 0
    assert "No such option '--apply'" in _plain(result.output)
