"""Tests for the one-time migration of the Shelf to the canonical Book Note shape."""

from datetime import date

from libris.markdown import BookNote
from libris.migrate import (
    leaked_alias_keys,
    plan_note_format_migration,
    plan_note_isbn_migration,
    plan_note_migration,
    recover_title,
    reorder_frontmatter,
    split_frontmatter_blocks,
)
from libris.note_format import (
    mint_libris_id,
    render_description_callout,
    split_body,
)


def write_note(path, frontmatter: str, body: str):
    """Write a note from raw frontmatter and body text."""
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}", encoding="utf-8")
    return path


# --- Libris IDs ---


def test_libris_ids_sort_in_the_order_books_were_added():
    # Given two books added years apart
    early = mint_libris_id(date(2019, 3, 12))
    late = mint_libris_id(date(2026, 5, 7))

    # When their IDs are compared as strings
    # Then the earlier book sorts first
    assert early < late


def test_libris_id_accepts_an_iso_string():
    # Given a date_added that YAML left as a string
    minted = mint_libris_id("2019-03-12")

    # Then it is a well-formed ULID
    assert len(minted) == 26


def test_libris_id_falls_back_when_the_date_is_unusable():
    # Given notes with no usable date_added
    # Then an ID is still minted for each, and they differ
    assert len(mint_libris_id(None)) == 26
    assert len(mint_libris_id("not a date")) == 26
    assert mint_libris_id(None) != mint_libris_id(None)


# --- Frontmatter ---


def test_sequence_items_stay_with_their_key():
    # Given frontmatter holding a multi-line sequence
    blocks = split_frontmatter_blocks(
        'title: "Dune"\nauthors:\n  - Frank Herbert\n  - Someone Else\nisbn: "123"'
    )

    # Then each key keeps its own lines, rendered exactly as written
    assert dict(blocks)["authors"] == "authors:\n  - Frank Herbert\n  - Someone Else"
    assert dict(blocks)["isbn"] == 'isbn: "123"'


def test_reordering_groups_fields_and_adds_the_missing_ones():
    # Given a note carrying two modelled fields and one the linter added
    blocks = [
        ("status", "status: Read"),
        ("title", "title: Dune"),
        ("date_created", "date_created: Tuesday"),
    ]

    # When the frontmatter is regrouped
    keys = [key for key, _ in reorder_frontmatter(blocks)]

    # Then identity comes first, dates last, and the unmodelled field survives
    assert keys[0] == "libris_id"
    assert keys.index("title") < keys.index("status")
    assert keys[-1] == "date_created"
    assert "priority" in keys and "franchise" in keys


def test_reordering_does_not_rewrite_values_it_did_not_change():
    # Given a value with quoting the vault chose
    blocks = [("isbn", 'isbn: "9780441013593"')]

    # When regrouped
    ordered = dict(reorder_frontmatter(blocks))

    # Then the value renders exactly as it did
    assert ordered["isbn"] == 'isbn: "9780441013593"'


# --- Bodies ---


def test_description_below_the_notes_heading_is_separated():
    # Given the shape most notes have
    prose, description = split_body(
        "# Dune\n\n## Notes\n\nmy prose\n\n### Description\nblurb\n", ("Dune",)
    )

    # Then the reader's prose and the blurb are told apart
    assert prose == "my prose"
    assert description == "blurb"


def test_description_above_the_notes_heading_does_not_swallow_prose():
    # Given a note where the description comes first
    prose, description = split_body(
        "# Dune\n\n### Description\nblurb\n\n# Notes\n\nmy prose\n", ("Dune",)
    )

    # Then the description stops at the next heading
    assert prose == "my prose"
    assert description == "blurb"


def test_merged_content_is_prose_not_blurb():
    # Given a note that merge.py joined with a thematic break
    prose, description = split_body(
        "# Dune\n\n### Description\nblurb\n\n---\n\n"
        "**Merged from duplicate entry:**\n\nnotes from the other copy\n"
    )

    # Then the reader's writing is kept out of the description
    assert description == "blurb"
    assert "notes from the other copy" in prose


def test_an_already_migrated_body_reads_back_unchanged():
    # Given a body in the shape the migration produces
    prose, description = split_body(
        "# Dune\n\n## Notes\n\nmy prose\n\n> [!abstract]- Description\n> blurb\n> more\n",
        ("Dune",),
    )

    # Then it round-trips, so the migration is safe to run twice
    assert prose == "my prose"
    assert description == "blurb\nmore"


def test_callout_quotes_every_line_including_blank_ones():
    # Given a description with a paragraph break
    rendered = render_description_callout("first\n\nsecond")

    # Then every line is quoted and the callout is collapsed
    assert rendered == "> [!abstract]- Description\n> first\n>\n> second"


def test_a_heading_the_reader_wrote_is_not_mistaken_for_the_title():
    # Given a note opening with the reader's own H1
    prose, _ = split_body(
        "# Notes from GetAbstract\n\nthe seven habits are:\n", ("The 7 Habits",)
    )

    # Then it survives, because it does not name the title
    assert prose.startswith("# Notes from GetAbstract")


def test_a_heading_further_down_the_note_is_never_consumed():
    # Given a contents list above the reader's first heading
    prose, _ = split_body(
        "- [[#General]]\n- [[#Healthy]]\n\n# General\n\nsome content\n",
        ("Tools of Titans",),
    )

    # Then nothing is stripped, because no title heading leads the body
    assert "# General" in prose
    assert "[[#Healthy]]" in prose


def test_a_leaked_heading_is_consumed_even_without_a_title():
    # Given a note whose H1 the linter replaced with the Notes heading
    prose, _ = split_body("# Notes\n\nmy prose\n", ())

    # Then it is removed, since it was never the reader's
    assert prose == "my prose"


# --- Repairs ---


def test_a_title_overwritten_by_a_heading_is_recovered_from_the_filename(tmp_path):
    # Given a note whose title the linter replaced with the Notes heading
    path = tmp_path / "Dune - Frank Herbert.md"
    note = BookNote(
        path=path, frontmatter={"title": "Notes", "authors": ["Frank Herbert"]}
    )

    # When the title is repaired
    repaired, reason = recover_title(note)

    # Then it comes back from the filename, without the author
    assert repaired == "Dune"
    assert "recovered from filename" in reason


def test_an_author_inside_the_title_is_removed(tmp_path):
    # Given a title the linter built from the filename
    path = tmp_path / "10% Happier - Dan Harris.md"
    note = BookNote(
        path=path,
        frontmatter={"title": "10% Happier - Dan Harris", "authors": ["Dan Harris"]},
    )

    # When the title is repaired
    repaired, reason = recover_title(note)

    # Then only the title remains
    assert repaired == "10% Happier"
    assert reason == "removed author from title"


def test_a_good_title_is_left_alone(tmp_path):
    # Given a title with nothing wrong with it
    path = tmp_path / "Dune - Frank Herbert.md"
    note = BookNote(
        path=path, frontmatter={"title": "Dune", "authors": ["Frank Herbert"]}
    )

    # Then nothing is repaired
    assert recover_title(note) == (None, None)


def test_only_wholly_leaked_aliases_are_dropped():
    # Given one alias that leaked from a heading and one the reader added
    leaked = leaked_alias_keys([("aliases", "aliases:\n  - Notes")])
    mixed = leaked_alias_keys([("aliases", "aliases:\n  - Notes\n  - Dune")])

    # Then only the wholly leaked block is discarded
    assert leaked == ["aliases"]
    assert mixed == []


# --- End to end ---


def test_migrating_a_note_mints_an_id_regroups_and_restructures(tmp_path):
    # Given a Book Note in the shape the vault holds
    path = write_note(
        tmp_path / "Dune - Frank Herbert.md",
        'title: "Dune"\nauthors:\n  - Frank Herbert\nstatus: Read\n'
        "date_added: 2019-03-12\ndate_created: Tuesday",
        "## Notes\n\nmy prose\n\n### Description\nblurb\n",
    )

    # When the migration is planned
    plan = plan_note_migration(path)

    # Then the note gains an identity, a title heading and a collapsed blurb
    assert "libris_id: 01" in plan.migrated
    # in the one layout Libris renders, OSK's since ADR 0038
    assert "# Dune\n\n- Author(s): Frank Herbert\n- Link:\n" in plan.migrated
    assert "## Key ideas\nmy prose\n" in plan.migrated
    assert "> [!abstract]- Description\n> blurb" in plan.migrated

    # And the field a plugin added survives untouched
    assert "date_created: Tuesday" in plan.migrated

    # And the value the vault already had is not rewritten
    assert 'title: "Dune"' in plan.migrated


def test_a_recovered_title_spelled_in_digits_stays_text(tmp_path):
    # Given a note titled "1776", whose title the linter replaced with the
    # Notes heading. Unquoted, `title: 1776` reads back as a number.
    path = write_note(
        tmp_path / "1776 - David McCullough.md",
        'title: "Notes"\nauthors:\n  - David McCullough',
        "## Notes\n\nmy prose\n",
    )

    # When the migration is planned
    plan = plan_note_migration(path)

    # Then the title is recovered from the filename, and quoted so it is still
    # the title when it is read back (#146)
    assert '\ntitle: "1776"\n' in plan.migrated


def test_migrating_a_note_twice_changes_nothing_the_second_time(tmp_path):
    # Given a note that has already been migrated
    path = write_note(
        tmp_path / "Dune - Frank Herbert.md",
        'title: "Dune"\nauthors:\n  - Frank Herbert\ndate_added: 2019-03-12',
        "## Notes\n\nmy prose\n\n### Description\nblurb\n",
    )
    path.write_text(plan_note_migration(path).migrated, encoding="utf-8")

    # When it is planned again
    second = plan_note_migration(path)

    # Then there is nothing left to do
    assert not second.changed
    assert second.changes == []


def test_a_note_without_frontmatter_is_skipped_not_mangled(tmp_path):
    # Given a file that is not a Book Note
    path = tmp_path / "stray.md"
    path.write_text("# Just a heading\n", encoding="utf-8")

    # When the migration is planned
    plan = plan_note_migration(path)

    # Then it is left exactly as it was, and says why
    assert not plan.changed
    assert plan.warnings == ["no parseable frontmatter; skipped"]


# --- targeted format migration (#69, ADR 0017) ---


def _note_with_format(tmp_path, name, format_block):
    """Write a Book Note whose frontmatter carries the given format lines."""
    path = tmp_path / f"{name}.md"
    path.write_text(
        "---\n"
        "libris_id: 01TEST\n"
        f"title: {name}\n"
        "authors:\n"
        "  - Frank Herbert\n"
        "status: Read\n"
        f"{format_block}\n"
        "tags: Book\n"
        "---\n"
        "\n"
        f"# {name}\n"
        "\n"
        "## Notes\n"
        "\n"
        "Mine, and not to be touched.\n",
        encoding="utf-8",
    )
    return path


def test_a_bare_string_format_is_planned_as_a_list(tmp_path):
    # Given the shape the Audible import wrote 1,306 times
    path = _note_with_format(tmp_path, "Dune", "format: Audiobook")

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then it becomes the list the Library defines, indented the way this vault
    # already writes lists
    assert plan.changed is True
    assert "format:\n  - Audiobook" in plan.migrated
    assert plan.changes == ["format"]


def test_a_lowercase_format_is_planned_as_title_case(tmp_path):
    # Given the lowercase the old help text invited
    path = _note_with_format(tmp_path, "Dune", "format: audiobook")

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then case is repaired
    assert "format:\n  - Audiobook" in plan.migrated


def test_an_already_canonical_format_is_left_alone(tmp_path):
    # Given a note Obsidian wrote correctly - 873 of them
    path = _note_with_format(tmp_path, "Dune", "format:\n  - Physical")

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then nothing is rewritten, so the run touches only what needs it
    assert plan.changed is False


def test_an_empty_format_list_becomes_unset(tmp_path):
    # Given one of the four notes holding an empty list
    path = _note_with_format(tmp_path, "Dune", "format: []")

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then it is unset: an empty list and no value say the same thing
    assert plan.changed is True
    assert "format:\n" in plan.migrated
    assert "- " not in plan.migrated.split("tags:")[0].split("format:")[1]


def test_an_unknown_format_is_reported_not_guessed_at(tmp_path):
    # Given a value the vocabulary does not define
    path = _note_with_format(tmp_path, "Dune", "format: Kindle")

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then the note is left alone and the reason is reported, because guessing
    # what it meant is the silent wrongness ADR 0003 refuses
    assert plan.changed is False
    assert plan.warnings
    assert "Kindle" in plan.warnings[0]


def test_the_body_is_never_touched(tmp_path):
    # Given a note with the reader's own writing in it
    path = _note_with_format(tmp_path, "Dune", "format: Audiobook")

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then only the frontmatter moves
    assert "Mine, and not to be touched." in plan.migrated
    assert plan.migrated.split("---", 2)[2] == plan.original.split("---", 2)[2]


def test_a_note_without_a_format_field_is_left_alone(tmp_path):
    # Given a note predating the field
    path = tmp_path / "Old.md"
    path.write_text(
        "---\nlibris_id: 01TEST\ntitle: Old\n---\n\n# Old\n", encoding="utf-8"
    )

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then nothing is invented
    assert plan.changed is False


def test_a_note_with_unparseable_frontmatter_is_reported_not_fatal(tmp_path):
    # Given a note whose frontmatter is not valid YAML
    path = tmp_path / "Broken.md"
    path.write_text(
        "---\ntitle: [unclosed\nformat: Audiobook\n---\n\n# Broken\n",
        encoding="utf-8",
    )

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then it is reported and left alone, so one bad note cannot abort a run
    # across the whole Shelf
    assert plan.changed is False
    assert plan.warnings


def test_frontmatter_that_is_not_a_mapping_is_reported(tmp_path):
    # Given frontmatter that parses but is a list rather than a mapping
    path = tmp_path / "Odd.md"
    path.write_text("---\n- format: Audiobook\n---\n\n# Odd\n", encoding="utf-8")

    # When the migration is planned
    plan = plan_note_format_migration(path)

    # Then it is reported rather than raising an AttributeError mid-run
    assert plan.changed is False
    assert plan.warnings


# --- restoring a missing leading zero on an ISBN (#116) ---------------------


def test_a_migration_skips_a_note_removed_after_it_was_planned(tmp_path):
    # Given a migration planned for two notes, one of them removed before the
    # plans are applied
    from libris.migrate import apply_migration

    gone = tmp_path / "Gone.md"
    kept = tmp_path / "Kept.md"
    for path in (gone, kept):
        path.write_text(
            "---\ntitle: A Book\nStatus: Read\n---\n\n## Notes\n", encoding="utf-8"
        )
    plans = [plan_note_migration(gone), plan_note_migration(kept)]
    assert all(plan.changed for plan in plans)
    gone.unlink()

    # When they are applied
    outcome = apply_migration(plans)

    # Then the removed note is not recreated from its plan, and only the note
    # still there is counted. Written with `write_note`, the plan brought the
    # note back under its old name (#128).
    assert not gone.exists()
    assert outcome.written == 1
    assert outcome.gone == 1


def test_a_plan_is_worked_out_from_one_version_of_a_note(tmp_path, monkeypatch):
    # Given a note edited between the two reads the planner used to make: the
    # text it hashes, and the frontmatter it parsed by reading the file again
    from pathlib import Path as _Path

    path = tmp_path / "Two Reads.md"
    path.write_text(
        "---\ntitle: Old Title\nStatus: Read\n---\n\n## Notes\n", encoding="utf-8"
    )
    real_read_bytes = _Path.read_bytes
    done: list[str] = []

    def _edited_after_the_first_read(self, *args, **kwargs):
        raw = real_read_bytes(self, *args, **kwargs)
        if self.name == "Two Reads.md" and not done:
            done.append(self.name)
            self.write_text(
                "---\ntitle: New Title\nStatus: Read\n---\n\n## Notes\n",
                encoding="utf-8",
            )
        return raw

    monkeypatch.setattr(_Path, "read_bytes", _edited_after_the_first_read)

    # When the note is planned
    plan = plan_note_migration(path)

    # Then the plan describes one version of the note throughout. Built from a
    # second read, it paired the old body and fingerprint with newer
    # frontmatter, and the diff shown to a reader described a note that never
    # existed (#133 review).
    assert "Old Title" in plan.migrated
    assert "New Title" not in plan.migrated


def test_a_migration_refuses_a_note_edited_after_it_was_planned(tmp_path):
    # Given a note planned for migration, then edited while the reader read the
    # diffs - the migration waits for confirmation, so this window is minutes
    from libris.migrate import apply_migration

    path = tmp_path / "Edited.md"
    path.write_text(
        "---\ntitle: A Book\nStatus: Read\n---\n\n## Notes\n", encoding="utf-8"
    )
    plan = plan_note_migration(path)
    assert plan.changed
    path.write_text(
        "---\ntitle: A Book\nStatus: Read\n---\n\n## Notes\n\nTyped in Obsidian.\n",
        encoding="utf-8",
    )

    # When the plan is applied
    outcome = apply_migration([plan])

    # Then the note is left as it stands and counted as changed since planning,
    # rather than overwritten with content worked out before the edit (#132)
    assert outcome.written == 0
    assert outcome.changed == 1
    assert "Typed in Obsidian." in path.read_text(encoding="utf-8")


def _isbn_note(tmp_path, name, isbn_line):
    """A Book Note whose isbn line is written exactly as given."""
    return write_note(
        tmp_path / name,
        f"title: A Book\nauthors:\n  - An Author\n{isbn_line}\npage_count: 373",
        "## Notes\n\nThe reader's own writing.\n",
    )


def test_a_nine_digit_isbn_regains_its_leading_zero(tmp_path):
    # Given a note whose ISBN is nine digits, written unquoted as YAML numbers
    # arrive on this Shelf
    path = _isbn_note(tmp_path, "short.md", "isbn: 786937521")

    # When the ISBN migration plans it
    plan = plan_note_isbn_migration(path)

    # Then the zero is restored, quoted so the value is unambiguously text
    assert plan.changed
    assert plan.changes == ["isbn: restored leading zero"]
    assert 'isbn: "0786937521"' in plan.migrated
    assert not plan.warnings


def test_the_repair_touches_the_isbn_line_and_nothing_else(tmp_path):
    # Given the same note
    path = _isbn_note(tmp_path, "only.md", "isbn: 786937521")
    original = path.read_text(encoding="utf-8")

    # When it is planned
    plan = plan_note_isbn_migration(path)

    # Then exactly one line differs. A repair of one field that reflows a
    # reader's note is the shape of #92 and #99, and this asserts it cannot.
    before = original.splitlines()
    after = plan.migrated.splitlines()
    assert len(before) == len(after)
    differing = [(a, b) for a, b in zip(before, after) if a != b]
    assert differing == [("isbn: 786937521", 'isbn: "0786937521"')]


def test_a_nine_digit_isbn_the_check_digit_refuses_is_reported_not_repaired(tmp_path):
    # Given a nine-digit ISBN whose zero-prefixed form fails the check digit
    path = _isbn_note(tmp_path, "bad.md", "isbn: 786937522")
    original = path.read_text(encoding="utf-8")

    # When it is planned
    plan = plan_note_isbn_migration(path)

    # Then nothing is rewritten and a person is told. Every note on the real
    # Shelf passes, so one that does not is new information rather than an
    # expected miss (ADR 0003).
    assert not plan.changed
    assert plan.migrated == original
    assert plan.warnings and "check digit" in plan.warnings[0]


def test_an_asin_in_the_isbn_field_is_reported_not_repaired(tmp_path):
    # Given a note holding an Amazon ASIN where an ISBN belongs, as four on the
    # real Shelf do
    path = _isbn_note(tmp_path, "asin.md", 'isbn: "B000ELJ9NO"')

    # When it is planned
    plan = plan_note_isbn_migration(path)

    # Then it is reported and left alone: data in the wrong field is not this
    # migration's to move.
    assert not plan.changed
    assert plan.warnings and "B000ELJ9NO" in plan.warnings[0]


def test_isbns_that_are_already_well_formed_are_left_alone(tmp_path):
    # Given notes holding a valid ISBN-10, a valid ISBN-13, one with the X check
    # digit, and no ISBN at all
    cases = {
        "ten.md": 'isbn: "0786937521"',
        "thirteen.md": 'isbn: "9781643665504"',
        "checkx.md": 'isbn: "161145736X"',
        "none.md": "isbn:",
    }

    for name, line in cases.items():
        path = _isbn_note(tmp_path, name, line)

        # When each is planned
        plan = plan_note_isbn_migration(path)

        # Then nothing changes and nothing is reported
        assert not plan.changed, name
        assert not plan.warnings, name
