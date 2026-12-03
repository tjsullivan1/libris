"""Tests for the Book Note loader, renderer and body layout (ADR 0038, #241).

The loader and renderer are the seam ADR 0038 builds the OSK vocabulary into.
Today they change nothing, and these tests hold them to that: a note read and
written back through them is the note that was there.
"""

from datetime import date
from pathlib import Path

import pytest

from libris.api import BookCandidate
from libris.markdown import (
    create_book_note,
    split_frontmatter,
    update_frontmatter_from_book,
)
from libris.note_format import (
    READER_HEADING,
    InvalidFieldValue,
    add_description_callout,
    add_missing_title_heading,
    description_callout_lines,
    has_description_callout,
    has_title_heading,
    load_book_frontmatter,
    merge_bodies,
    mint_libris_id,
    render_body,
    render_book_frontmatter,
    render_book_note,
    render_description_callout,
    split_body,
    title_heading,
    validate_field_value,
)

# Spelled the way OSK spells a book note (ADR 0038): every key alphabetical,
# every list but `authors` sorted, the Rating as stars, the type tags among the
# reader's own, and a blank line after the fence. And as Obsidian spells YAML:
# empty values with no `null`, an indented list, an ISBN-10 that YAML 1.2 would
# read as a number, a long title on one line, an apostrophe, and a date that
# must stay text. `authors` is deliberately out of alphabetical order. The body
# opens with an indented code block, the shape #99 broke.
_SHELF_NOTE = (
    "---\n"
    "aliases:\n"
    "  - \"Boys' Club: A Very Long Title That PyYAML Would Otherwise Fold Onto A "
    'Second Line At Eighty Columns"\n'
    "  - Boys' Club\n"
    "authors:\n"
    "  - Frank Herbert\n"
    "  - Brian Herbert\n"
    "categories:\n"
    "  - Fiction\n"
    "consumed_via:\n"
    "  - Audiobook\n"
    "created: 2020-05-05\n"
    "date_added: 2020-05-05\n"
    "date_finished: 2021-01-02\n"
    "franchise:\n"
    'isbn: "0786937521"\n'
    "libris_id: lb-2020-05-05-abc123\n"
    "pages: 412\n"
    "priority: 99 - TBD\n"
    'published_on: "1965"\n'
    "rating: ★★★★☆\n"
    "status: Read\n"
    "tags:\n"
    "  - review\n"
    "  - type/book\n"
    "  - zone/areas\n"
    "  - zone/areas/literature_notes\n"
    "title: \"Boys' Club: A Very Long Title That PyYAML Would Otherwise Fold Onto A "
    'Second Line At Eighty Columns"\n'
    "---\n"
    "\n"
    "    an indented code block the reader wrote\n"
    "\n"
    "# Boys' Club\n"
    "\n"
    "## Notes\n"
    "\n"
    "My own notes.\n"
)


def test_a_shelf_note_read_and_rendered_back_is_unchanged():
    # Given a note spelled the way the Shelf spells one
    frontmatter_yaml, body = split_frontmatter(_SHELF_NOTE)

    # When its fields are loaded and the note is rendered back from them
    written = render_book_note(
        load_book_frontmatter(frontmatter_yaml), body, on_disk=frontmatter_yaml
    )

    # Then not a byte moves, in the frontmatter or the body
    assert written == _SHELF_NOTE


def test_inside_libris_a_rating_is_a_number_and_tags_are_the_readers():
    # When the OSK-spelled note's fields are loaded
    frontmatter_yaml, _ = split_frontmatter(_SHELF_NOTE)
    fields = load_book_frontmatter(frontmatter_yaml)

    # Then the stars are a Rating, the type tags are gone, and authors keep
    # the order that says who wrote the book first
    assert fields["rating"] == 4
    assert fields["tags"] == ["review"]
    assert fields["authors"] == ["Frank Herbert", "Brian Herbert"]


@pytest.mark.parametrize(
    ("rating", "stars"), [(n, "★" * n + "☆" * (5 - n)) for n in range(1, 6)]
)
def test_each_rating_is_written_as_osks_stars_and_read_back(rating, stars):
    # When a Rating is rendered
    written = render_book_frontmatter({"rating": rating})

    # Then it is stars on disk, and the stars read back as the number
    assert f"rating: {stars}\n" in written
    assert load_book_frontmatter(written)["rating"] == rating


@pytest.mark.parametrize("on_disk", ["rating:\n", 'rating: ""\n'])
def test_an_empty_rating_reads_as_unset(on_disk):
    # Then an empty Rating is no Rating
    assert load_book_frontmatter(on_disk)["rating"] is None


@pytest.mark.parametrize("on_disk", ["rating: 0\n", "rating: ★★\n", "rating: 6\n"])
def test_a_rating_that_is_not_one_is_left_for_a_write_to_refuse(on_disk):
    # When a value that is no Rating is read - an old note's zero, a bad
    # spelling - it is not quietly turned into one, nor dropped
    value = load_book_frontmatter(on_disk)["rating"]
    assert value not in (1, 2, 3, 4, 5, None)

    # And writing it is refused, as any value out of range is
    with pytest.raises(InvalidFieldValue):
        validate_field_value("rating", value)


def test_zero_is_not_a_rating():
    # Then zero, which on the Shelf meant unrated, is refused
    with pytest.raises(InvalidFieldValue):
        validate_field_value("rating", 0)


def test_the_type_tags_are_always_written_and_never_doubled():
    # When fields with no tags, and fields already carrying a type tag, are
    # rendered
    bare = render_book_frontmatter({"title": "Dune"})
    carried = render_book_frontmatter({"tags": ["type/book", "review"]})

    # Then each is written once, sorted among the reader's own
    assert (
        "tags:\n  - type/book\n  - zone/areas\n  - zone/areas/literature_notes\n"
        in bare
    )
    assert carried.count("type/book") == 1
    assert (
        "tags:\n  - review\n  - type/book\n  - zone/areas\n"
        "  - zone/areas/literature_notes\n"
    ) in carried


def test_created_is_filled_from_date_added_once_and_then_left_alone():
    # When fields with no `created` are rendered
    filled = render_book_frontmatter({"date_added": "2020-05-05"})

    # Then it is the day the book joined the Library
    assert "created: 2020-05-05\n" in filled

    # And a `created` already there is never touched, whatever date_added says
    kept = render_book_frontmatter(
        {"created": "2026-03-19T17:11", "date_added": "2020-05-05"}
    )
    assert "created: 2026-03-19T17:11\n" in kept


def test_every_list_but_authors_is_written_sorted_and_keys_alphabetically():
    # When fields are rendered in no particular order
    written = render_book_frontmatter(
        {
            "title": "Dune",
            "authors": ["Frank Herbert", "Brian Herbert"],
            "consumed_via": ["Physical", "Audiobook"],
            "aliases": ["Dune", "Dune (Deluxe)", "Arrakis"],
            "categories": ["Science Fiction", "Fiction"],
            "related_media": ["[[Zeta]]", "[[Alpha]]"],
        }
    )

    # Then the keys come out alphabetically and every list but authors sorted
    keys = [line.split(":")[0] for line in written.splitlines() if line[:1].isalpha()]
    assert keys == sorted(keys)
    assert "authors:\n  - Frank Herbert\n  - Brian Herbert\n" in written
    assert "consumed_via:\n  - Audiobook\n  - Physical\n" in written
    assert "aliases:\n  - Arrakis\n  - Dune\n  - Dune (Deluxe)\n" in written
    assert "categories:\n  - Fiction\n  - Science Fiction\n" in written
    assert 'related_media:\n  - "[[Alpha]]"\n  - "[[Zeta]]"\n' in written


def test_comma_separated_tags_are_written_as_the_tags_they_name(tmp_path):
    # Given tags given as one comma-separated string, as `--tags` gives them
    path = create_book_note(
        BookCandidate(title="Dune", authors=["F"]),
        tmp_path,
        overrides={"tags": "Sci-Fi, Classic,"},
    )

    # Then each is its own tag, as Obsidian would read the string - not one
    # tag with a comma in it (#256 review)
    text = path.read_text(encoding="utf-8")
    assert "tags:\n  - Classic\n  - Sci-Fi\n  - type/book\n" in text


def test_comma_separated_tags_on_a_note_are_read_as_the_tags_they_name():
    # Given an older note whose tags are one string, as 4 Exocortex notes' are
    # When it is read
    fields = load_book_frontmatter("tags: book, review\n")

    # Then Libris sees the two tags Obsidian sees
    assert fields["tags"] == ["book", "review"]


def test_a_new_note_carries_the_type_tags_and_no_book_tag(tmp_path):
    # When a note is created with no tags named
    path = create_book_note(BookCandidate(title="Dune", authors=["F"]), tmp_path)

    # Then OSK's type tags say what it is, and the old `Book` default is gone
    text = path.read_text(encoding="utf-8")
    assert (
        "tags:\n  - type/book\n  - zone/areas\n  - zone/areas/literature_notes\n"
        in text
    )
    assert "Book\n" not in text.split("---")[1].replace("type/book\n", "")


# A Book Note Libris wrote into OSK, then saved in Obsidian: OSK's linter
# sorted it and update-time stamped it with `updated` (#244). Copied from the
# vault byte for byte, so the order tested is the linter's, not one assumed.
# `authors` came back sorted only because OSK's linter did not yet leave it be.
_OSK_LINTED = Path(__file__).parent / "fixtures" / "osk_linted_book_note.md"


def _osk_linted() -> tuple[str, str, str]:
    raw = _OSK_LINTED.read_bytes().decode("utf-8")
    assert "\r" not in raw, "the fixture lost its LF endings: see .gitattributes"
    _, frontmatter, body = raw.split("---\n", 2)
    return raw, frontmatter, body


# The fixture was captured before #245, so it holds no `aliases`. Every write
# since adds the title there, and the migration writes every note, so this is
# the fixture as a migrated note holds it: one block more, nothing else.
_TITLE_ALIAS = "aliases:\n  - Libris's Linter Probe\n"


def _with_title_alias(note: str) -> str:
    assert "aliases:" not in note
    return note.replace("---\nauthors:", "---\n" + _TITLE_ALIAS + "authors:", 1)


def test_a_note_osks_linter_saved_changes_only_by_its_title_alias():
    # Given a note as OSK's linter left it, before #245
    raw, frontmatter, body = _osk_linted()

    # When Libris reads it and writes it back
    written = render_book_note(
        load_book_frontmatter(frontmatter), body, on_disk=frontmatter
    )

    # Then the only change is its title among the aliases
    assert written == _with_title_alias(raw)


def test_a_note_osks_linter_saved_reads_and_writes_back_byte_for_byte():
    # Given the linted note as a migrated note holds it
    raw = _with_title_alias(_osk_linted()[0])
    _, frontmatter, body = raw.split("---\n", 2)

    # When Libris reads it and writes it back
    written = render_book_note(
        load_book_frontmatter(frontmatter), body, on_disk=frontmatter
    )

    # Then it is the same note, byte for byte
    assert written == raw


def test_libris_sorts_a_note_into_the_order_osks_linter_did():
    # Given the linted note's fields, with its keys and lists put out of order
    raw, frontmatter, body = _osk_linted()
    fields = load_book_frontmatter(frontmatter)
    shuffled = {
        key: value[::-1] if isinstance(value, list) and key != "authors" else value
        for key, value in reversed(fields.items())
    }
    assert list(shuffled) != list(fields)
    assert shuffled["categories"] != fields["categories"]

    # When Libris writes them
    written = render_book_note(shuffled, body, on_disk=frontmatter)

    # Then it puts them back in the linter's order, byte for byte
    assert written == _with_title_alias(raw)


# Each list in the order OSK's linter put it in: its comparator, run in Node,
# which is the ICU Obsidian sorts with. One case per rule ICU applies that a
# plain sort gets wrong (#244).
_LINTER_ORDERS = {
    "case ties, lower first": ["Fiction", "science fiction", "Science Fiction"],
    "accents count after the letters": ["Epopee", "Épopée", "epopees", "Fiction"],
    "punctuation, then digits, then letters": [
        "_draft",
        "#1 Ladies",
        "1984",
        "a",
        "Zeta",
    ],
    "apostrophes tie until the rest differs": ["’($_[Z", "']", "'a", "’b"],
    "ß reads as ss": ["sa", "ßa", "st", "sz"],
    "Greek after Latin": ["a", "z", "α", "Ω"],
    "symbols before currency": ["★", "📚", "$e", "e$"],
    "wikilinks by their text": ["[[alpha]]", "[[Beta]]", "[[Zeta]]"],
    # Below the letters themselves (#256 review): ICU ranks accents in its own
    # order, not by code point, where grave (U+0300) precedes acute (U+0301).
    "accents in ICU's order": ["e", "é", "è", "ê"],
    "ß just after ss, whatever the case": ["ss", "sS", "Ss", "SS", "ß"],
    "a decomposed accent is an accent": ["ea", "éz"],
    "a variant ranks among the accents": ["o", "ô", "ø", "ô̧"],
    "quote variants in ICU's order": ["'a", "‘a", "’a"],
    "a quote variant counts before a later accent": ["‘á", "’a"],
    "an expansion keeps its accents": ["dz", "ǳ", "dž", "ǆ"],
}


@pytest.mark.parametrize("expected", _LINTER_ORDERS.values(), ids=_LINTER_ORDERS)
def test_a_list_sorts_into_the_order_osks_linter_gives_it(expected):
    from libris.note_format import _linter_list_key

    # Given the list out of order
    shuffled = expected[::-1]

    # When Libris sorts it as the linter will
    ordered = sorted(shuffled, key=_linter_list_key)

    # Then it is the linter's order
    assert ordered == expected


def test_a_list_is_sorted_by_its_text_as_written_quotes_and_all():
    # Given an item YAML must quote ("1984" would read back as a number) and
    # one it need not. Unquoted, "(" sorts before "1"; written, '"' sorts
    # before "(", and the linter sorts what is written.
    written = render_book_frontmatter({"categories": ["(draft)", "1984"]})

    # Then the quoted item comes first, as the linter would put it
    assert 'categories:\n  - "1984"\n  - (draft)\n' in written


def test_keys_sort_the_way_osks_linter_sorted_them():
    # Given keys in the order OSK's linter saved them: lowercased, then by
    # character, so `a-key` < `a_key` < `ab` and case never splits a run
    linter_order = [
        "a-key",
        "a_key",
        "ab",
        "ai_generated",
        "aKey",
        "aliases",
        "title",
        "Zebra_key",
    ]

    # When Libris writes them, handed over in reverse
    written = render_book_frontmatter({key: "x" for key in reversed(linter_order)})

    # Then they come out in the linter's order
    keys = [line.split(":")[0] for line in written.splitlines()]
    assert [key for key in keys if key in linter_order] == linter_order


def test_a_note_with_no_body_gets_no_blank_line():
    # Given a note that is frontmatter and nothing else
    # When it is written
    written = render_book_note({"title": "Dune"}, "", on_disk=None)

    # Then it ends at the fence. OSK's add-blank-line-after-yaml leaves a note
    # alone when the frontmatter is all there is (its source returns early when
    # `text.trimEnd() === yaml.trimEnd()`), so a blank line here would be one
    # the linter never writes (#256 review).
    assert written.endswith("title: Dune\n---\n")


@pytest.mark.parametrize(
    ("value", "name"),
    [
        ("[[Frank Herbert (Person)|Frank Herbert]]", "Frank Herbert"),
        ("[[Firefly]]", "Firefly"),
        (" [[Firefly]] ", "Firefly"),
        ("[[Firefly| Firefly ]]", "Firefly"),
        ("Frank Herbert", "Frank Herbert"),
        # Not one link and nothing else: no one name is meant, so left alone
        ("[[A]] and [[B]]", "[[A]] and [[B]]"),
        ("See [[Firefly]]", "See [[Firefly]]"),
    ],
)
def test_a_link_reduces_to_the_name_obsidian_shows(value, name):
    from libris.note_format import plain_name

    assert plain_name(value) == name


def test_a_name_spaced_differently_from_its_link_keeps_the_link():
    from libris.note_format import render_book_frontmatter

    # Given a link on disk, and the same name with a run of spaces in it
    on_disk = 'authors:\n  - "[[Frank Herbert]]"\n'

    # When the note is written
    written = render_book_frontmatter({"authors": ["Frank   Herbert"]}, on_disk=on_disk)

    # Then the two spellings are one name, and its link is kept (#257 review)
    assert '  - "[[Frank Herbert]]"\n' in written


def test_a_legacy_body_gives_up_only_its_notes_wrapper():
    # Given a body in the layout before ADR 0038, holding headings of OSK's
    body = (
        "# Dune\n\n## Notes\n\n> [!abstract]- Description\n> Sand.\n\n"
        "Mine.\n\n## Key ideas\n\nAlso mine.\n\n## References\n-\n"
    )

    # When it is split as the old layout
    prose, description = split_body(body, ("Dune",), legacy=True)

    # Then only `## Notes`, the title and the blurb are taken: the rest is theirs
    assert description == "Sand."
    assert prose == "Mine.\n\n## Key ideas\n\nAlso mine.\n\n## References\n-"


@pytest.mark.parametrize(
    ("body", "legacy"),
    [
        ("# Dune\n\n## Notes\n\nMine.\n", True),
        ("# Notes\n\nMine.\n", True),  # the wrapper the linter corrupted
        ("# Dune\n\n## Notes\n\nMine.\n\n## Key ideas\n\nTheirs.\n", True),
        ("# Dune\n\n## Key ideas\nMine.\n\n## Notes\n\nTheirs.\n", False),
        ("# Dune\n\n## Key ideas\nMine.\n", False),
        ("# Dune\n\n```\n## Notes\n```\n\n## Key ideas\n", False),
        ("Just prose.\n", False),
        # A book titled Notes opens with its title, not the old wrapper
        ("# Notes\n\n## Key ideas\nMine.\n", False),
        ("# Notes\n\n## Notes\n\nMine.\n", True),
    ],
)
def test_the_layout_is_told_by_the_wrapper_that_comes_first(body, legacy):
    from libris.note_format import has_legacy_layout

    # The titles are the note's own, as the migration passes them
    titles = ("Notes",) if body.startswith("# Notes\n\n## ") else ("Dune",)
    assert has_legacy_layout(body, titles) is legacy


@pytest.mark.parametrize("legacy", [True, False])
def test_a_notes_heading_after_the_leaked_wrapper_is_the_readers(legacy):
    # Given the old wrapper the linter made an H1, and a Notes heading of theirs
    body = "# Notes\n\nFirst.\n\n## Notes\n\nSecond.\n"

    # When it is split, read as either layout
    prose, _ = split_body(body, ("Dune",), legacy=legacy)

    # Then only the wrapper goes: one Notes heading was the layout's, not two
    # (#258 review)
    assert prose == "First.\n\n## Notes\n\nSecond."


def test_a_book_titled_notes_keeps_its_wrapper_apart_from_its_title():
    # Given an old note for a book called Notes: its title, then the wrapper
    body = "# Notes\n\n## Notes\n\nMine.\n"

    # When it is split as the old layout
    prose, _ = split_body(body, ("Notes",), legacy=True)

    # Then the title and the wrapper both go, and the writing stays
    assert prose == "Mine."


@pytest.mark.parametrize(
    "prose",
    [
        "## References\n-\n\n## Later\n\nMore writing.",
        "## Related\n-\n\nAfter.",
        "First.\n\n## References\n-\n\n## Related\n-\n\nLast.",
        "Mine.\n\n## References\n-",
        "Mine.\n\n## References\n-\n\n## Related\n-",
    ],
)
def test_empty_sections_the_reader_wrote_come_back_where_they_were(prose):
    # Given the reader's writing holding empty sections of OSK's names
    body = render_body("Dune", prose, "A blurb.", ["Frank Herbert"])

    # When the body is split again
    back, _ = split_body(body, ("Dune",))

    # Then only the layout's own trailing lists were taken: theirs stay, in
    # their place (#258 review)
    assert back == prose


@pytest.mark.parametrize(
    "example",
    [
        "## References\n-\n\n## Related\n-",
        "## Related\n-",
        "## References\n-",
    ],
)
def test_trailing_lists_inside_a_code_example_are_the_readers(example):
    # Given writing that ends in a Markdown example of the layout's lists, with
    # the layout's own lists already gone from the note
    body = f"# Dune\n\n## Key ideas\nAn example:\n\n```markdown\n{example}\n```\n"

    # When the body is split
    prose, _ = split_body(body, ("Dune",))

    # Then the example is whole: only lists outside a fence are the layout's
    # (#258 review)
    assert prose == f"An example:\n\n```markdown\n{example}\n```"


def test_a_blank_line_follows_the_closing_fence():
    # When a note whose body starts straight after the fence is rendered
    written = render_book_note({"title": "Dune"}, "# Dune\n", on_disk=None)

    # Then a blank line is put between them, as OSK's linter would
    assert written.endswith("---\n\n# Dune\n")


def test_the_body_is_rendered_exactly_as_given():
    # Given a body that opens with blank lines and an indented block
    body = "\n\n    indented\n"

    # When a note is rendered with it
    written = render_book_note({"title": "Dune"}, body, on_disk=None)

    # Then the body follows the closing fence untouched (#99)
    assert written.endswith("title: Dune\n---\n" + body)


@pytest.mark.parametrize(
    "opening",
    [
        # OSK's layout, which starts below the H1 with who wrote the book
        "- Author(s): Frank Herbert\n- Link:\n\n## Description\n",
        # the layout before ADR 0038, still on notes the migration has not reached
        "## Notes\n\nMy notes.\n",
    ],
)
def test_a_body_opening_where_the_layout_does_gains_the_title_heading(opening):
    # Given a body that starts where the layout starts below its H1, with no H1
    body = f"\n\n{opening}"

    # When the missing heading is repaired
    repaired = add_missing_title_heading(body, "Dune")

    # Then the title heading goes above it, and the blank lines that opened the
    # body go rather than sitting between the heading and its section
    assert repaired == f"\n# Dune\n\n{opening}"


def test_a_body_with_any_h1_of_its_own_is_left_alone():
    # Given a body that starts where the layout does but carries an H1 later,
    # which may be the reader's own heading
    body = "- Author(s): Frank Herbert\n\n## Key ideas\n# Highlights\n\nA quote.\n"

    # Then there is nothing to repair
    assert add_missing_title_heading(body, "Dune") is None


def test_a_body_is_not_repaired_without_a_title_to_repair_it_with():
    # Given a body that would need the repair
    body = "- Author(s): Frank Herbert\n- Link:\n"

    # Then a missing or non-text title repairs nothing
    assert add_missing_title_heading(body, None) is None
    assert add_missing_title_heading(body, "") is None
    assert add_missing_title_heading(body, ["Dune"]) is None


def test_a_body_not_opening_at_the_readers_section_is_left_alone():
    # Given a body that opens with the reader's own prose
    body = "Some prose first.\n\n## Notes\n"

    # Then the repair does not apply
    assert add_missing_title_heading(body, "Dune") is None


_OSK_BODY = (
    "# Dune\n"
    "\n"
    "- Author(s): Frank Herbert, Brian Herbert\n"
    "- Link:\n"
    "\n"
    "## Description\n"
    "> [!abstract]- Description\n"
    "> A desert planet.\n"
    "\n"
    "## Quotes\n"
    "```dataview\n"
    "LIST FROM #type/quote AND [[]] SORT file.name ASC\n"
    "```\n"
    "\n"
    "## Key ideas\n"
    "\n"
    "## References\n"
    "-\n"
    "\n"
    "## Related\n"
    "-\n"
)


def test_a_new_body_has_osks_layout_exactly():
    # When a body is rendered for a new note
    body = render_body(
        "Dune", "", "A desert planet.", ["Frank Herbert", "Brian Herbert"]
    )

    # Then it is OSK's layout, opening with the title as its H1 (ADR 0038)
    assert body == _OSK_BODY
    assert body.startswith(f"{title_heading('Dune')}\n")


def test_a_new_body_without_a_description_keeps_the_empty_section():
    # When a body is rendered with no blurb and no authors
    body = render_body("Dune", "", None)

    # Then the Description section is there to fill and the Author(s) line is
    # empty, not missing
    assert "- Author(s):\n- Link:\n\n## Description\n\n## Quotes\n" in body


def test_no_rendered_body_serializes_its_quotes_query():
    # When a body is rendered
    body = render_body("Dune", "Mine.", "A desert planet.", ["Frank Herbert"])

    # Then Quotes is a live dataview block, never the comment the
    # dataview-serializer plugin would expand by rewriting the file (ADR 0015)
    assert "QueryToSerialize" not in body
    assert "```dataview\n" in body


def test_the_readers_writing_goes_under_key_ideas():
    # When a body is rendered with the reader's prose
    body = render_body("Dune", "Spice is the point.", None, ["Frank Herbert"])

    # Then it sits under the reader's own section
    assert f"{READER_HEADING}\nSpice is the point.\n\n## References" in body


@pytest.mark.parametrize(
    ("prose", "description"),
    [
        ("", None),
        ("", "A desert planet."),
        ("Spice is the point.", "A desert planet.\n\nSecond paragraph."),
        (
            "# Highlights\n\nA quote.\n\n## Abandoned - postmortem (2026-01-01)\n"
            "Too long.",
            None,
        ),
    ],
)
def test_splitting_an_osk_body_gives_back_what_rendered_it(prose, description):
    # Given an OSK body rendered from the reader's writing and a blurb
    body = render_body("Dune", prose, description, ["Frank Herbert"])

    # When the reader's writing is separated from the blurb
    # Then each comes back as it went in, the scaffolding with neither
    assert split_body(body, ("Dune",)) == (prose, description)


def test_splitting_keeps_what_the_reader_put_in_their_lists_and_link():
    # Given an OSK body whose Link and References the reader filled in
    body = (
        _OSK_BODY.replace("- Link:\n", "- Link: https://example.org\n")
        .replace("## References\n-\n", "## References\n- [[Children of Dune]]\n")
        .replace("## Key ideas\n", "## Key ideas\nMine.\n")
    )

    # When the reader's writing is separated from the blurb
    prose, description = split_body(body, ("Dune",))

    # Then what they wrote stays theirs, and only the blurb is the API's
    assert description == "A desert planet."
    assert prose == (
        "- Link: https://example.org\n\nMine.\n\n## References\n- [[Children of Dune]]"
    )


def test_enrichment_adds_a_missing_callout_under_the_description_heading():
    # Given an OSK body whose Description section is still empty
    body = render_body("Dune", "Mine.", None, ["Frank Herbert"])

    # When enrichment adds the blurb
    enriched = add_description_callout(body, "A desert planet.")

    # Then the callout lands under the heading and nothing else changes
    assert enriched == render_body(
        "Dune", "Mine.", "A desert planet.", ["Frank Herbert"]
    )


def test_enrichment_leaves_a_body_that_already_has_a_callout():
    # Then a note that has its blurb is not given a second
    assert add_description_callout(_OSK_BODY, "Another blurb.") is None


def test_enrichment_puts_a_description_section_before_the_first_section():
    # Given a body with no Description section at all
    body = "# Dune\n\n## Notes\n\nMine.\n"

    # When enrichment adds the blurb
    enriched = add_description_callout(body, "A desert planet.")

    # Then a Description section goes in above the first section, and the
    # reader's writing below it is untouched
    assert enriched == (
        "# Dune\n\n## Description\n> [!abstract]- Description\n> A desert planet."
        "\n\n## Notes\n\nMine.\n"
    )


def test_merging_bodies_keeps_both_readers_writing_and_drops_old_descriptions():
    # Given two bodies, one carrying a description section from before ADR 0009
    primary = "## Notes\n\nMine.\n\n### Description\nFrom an API.\n"
    secondary = "## Notes\n\nTheirs.\n"

    # When they are merged
    merged = merge_bodies(primary, secondary)

    # Then the reader's writing from both survives and the API's text does not
    assert merged == (
        "## Notes\n\nMine.\n\n---\n\n**Merged from duplicate entry:**\n\n"
        "## Notes\n\nTheirs."
    )


def test_a_new_book_note_on_disk_has_osks_layout(tmp_path):
    # Given a book found in the catalogue
    book = BookCandidate(
        title="Dune",
        authors=["Frank Herbert", "Brian Herbert"],
        description="A desert planet.",
    )

    # When its note is created
    path = create_book_note(book, tmp_path)

    # Then the body below the frontmatter is OSK's layout, exactly
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    assert split[1] == "\n" + _OSK_BODY


def test_a_new_notes_heading_and_authors_follow_its_overrides(tmp_path):
    # Given a catalogue result someone corrects as they add it
    book = BookCandidate(title="Dune (Deluxe)", authors=["F. Herbert"])

    # When its note is created with the corrections
    path = create_book_note(
        book,
        tmp_path,
        overrides={"title": "Dune", "authors": ["Frank Herbert"]},
    )

    # Then the body says what the frontmatter says
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    assert split[1].startswith("\n# Dune\n\n- Author(s): Frank Herbert\n")


def test_re_enriching_changes_only_the_callout(tmp_path):
    # Given an OSK note with no blurb yet, whose reader wrote Key ideas and an
    # OSK skill added a postmortem before References
    body = render_body("Dune", "Spice is the point.\n\n  indented, kept", None)
    body = body.replace(
        "## References\n",
        "## Abandoned - postmortem (2026-01-01)\nToo slow.\n\n## References\n",
    )
    path = tmp_path / "Dune - Frank Herbert.md"
    path.write_text(f"---\ntitle: Dune\nisbn:\n---\n\n{body}", encoding="utf-8")

    # When it is enriched from the catalogue
    update_frontmatter_from_book(
        path,
        BookCandidate(title="Dune", authors=["Frank Herbert"], description="A blurb."),
    )

    # Then the body differs only by the callout under Description
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    callout = "> [!abstract]- Description\n> A blurb.\n"
    assert split[1] == "\n" + body.replace(
        "## Description\n", f"## Description\n{callout}"
    )


@pytest.mark.parametrize(
    ("placeholder", "filled"),
    [
        ("## References\n-\n", "## References\n-\n- [[Children of Dune]]\n"),
        ("## Related\n-\n", "## Related\n-\n- [[Foundation]]\n"),
        (
            "## Quotes\n```dataview\nLIST FROM #type/quote AND [[]] SORT file.name "
            "ASC\n```\n",
            "## Quotes\n```dataview\nLIST FROM #type/quote AND [[]] SORT file.name "
            "ASC\n```\n> Fear is the mind-killer.\n",
        ),
        # a subsection of the reader's own is the section's, not the end of it
        ("## References\n-\n", "## References\n-\n\n### Articles\n- [[Source]]\n"),
        ("## Related\n-\n", "## Related\n-\n### Universes\n- [[Dune]]\n"),
        (
            "## Quotes\n```dataview\nLIST FROM #type/quote AND [[]] SORT file.name "
            "ASC\n```\n",
            "## Quotes\n```dataview\nLIST FROM #type/quote AND [[]] SORT file.name "
            "ASC\n```\n\n### Favourites\n> Fear is the mind-killer.\n",
        ),
    ],
)
def test_a_section_the_reader_added_to_keeps_its_heading(placeholder, filled):
    # Given an OSK body where the reader wrote below a section's placeholder
    body = _OSK_BODY.replace(placeholder, filled)
    assert body != _OSK_BODY

    # When the reader's writing is separated from the blurb
    prose, _ = split_body(body, ("Dune",))

    # Then the section goes with its heading, not loose into Key ideas
    assert prose == filled.strip()


_FENCED_EXAMPLE = (
    "```markdown\n## Description\n> [!abstract]- Description\n> An example.\n```\n"
)


def test_enrichment_looks_past_a_heading_inside_fenced_code():
    # Given a note in the old layout whose reader quoted a layout in a code block
    body = f"# Dune\n\n## Notes\n\n{_FENCED_EXAMPLE}"

    # When enrichment adds the blurb
    enriched = add_description_callout(body, "A desert planet.")

    # Then the example is untouched and the callout goes above the real section
    assert enriched == (
        "# Dune\n\n## Description\n> [!abstract]- Description\n> A desert planet."
        f"\n\n## Notes\n\n{_FENCED_EXAMPLE}"
    )


def test_a_callout_inside_fenced_code_is_not_the_notes_callout():
    # Given a body whose only callout is inside a reader's code example
    body = f"# Dune\n\n## Key ideas\n{_FENCED_EXAMPLE}"

    # Then nothing reads it as the description
    assert not has_description_callout(body)
    assert description_callout_lines(body) == set()
    assert split_body(body, ("Dune",)) == (_FENCED_EXAMPLE.strip(), None)


def test_an_h1_inside_fenced_code_does_not_block_the_title_repair():
    # Given a body that lost its title, whose only H1 is in a code example
    body = "- Author(s): Frank Herbert\n\n## Key ideas\n```\n# not a heading\n```\n"

    # Then the title heading is still restored
    assert not has_title_heading(body)
    assert add_missing_title_heading(body, "Dune") == f"\n# Dune\n\n{body}"


def test_merging_keeps_a_legacy_description_heading_inside_fenced_code():
    # Given a body whose reader quoted the pre-ADR 0009 layout in a code block
    body = "## Notes\n\n```\n### Description\nan example\n```\n"

    # Then merging keeps the example whole
    assert merge_bodies(body, "") == body.strip()


@pytest.mark.parametrize(
    "body",
    [
        # the layout before ADR 0038, where no Author(s) line is Libris's
        "# Dune\n\n## Notes\n## References\n- Author(s): Ursula K. Le Guin\n"
        "- Work: The Dispossessed\n",
        # OSK's layout, with the reader's own attribution under Key ideas
        "# Dune\n\n- Author(s): Frank Herbert\n- Link:\n\n## Key ideas\n"
        "- Author(s): Ursula K. Le Guin\n",
        # an old note opening with a heading the linter leaked, not the title:
        # the line below it is the reader's
        "# Notes\n\n- Author(s): Ursula K. Le Guin\n- Work: The Dispossessed\n",
    ],
)
def test_an_author_line_the_reader_wrote_is_kept(body):
    # When the reader's writing is separated from the blurb
    prose, _ = split_body(body, ("Dune",))

    # Then their attribution survives; only the layout's opening line is Libris's
    assert "- Author(s): Ursula K. Le Guin" in prose
    assert "Frank Herbert" not in prose


@pytest.mark.parametrize(
    "prose",
    [
        "### Key ideas\nNested.",
        "First.\n\n## Key ideas\nA second heading of my own.",
        "Before.\n\n## Notes\nA notes section of my own.",
    ],
)
def test_a_reader_heading_named_like_the_section_is_kept(prose):
    # Given an OSK body whose reader wrote a heading named like their section
    body = render_body("Dune", prose, None, ["Frank Herbert"])

    # When the reader's writing is separated from the blurb
    # Then only the layout's own heading goes
    assert split_body(body, ("Dune",)) == (prose, None)


def test_only_the_legacy_wrapper_heading_goes_from_an_old_note():
    # Given a note in the old layout whose reader wrote a Notes subsection
    body = "# Dune\n\n## Notes\n\nMine.\n\n### Notes\nMore.\n"

    # Then the subsection survives
    assert split_body(body, ("Dune",)) == ("Mine.\n\n### Notes\nMore.", None)


def test_an_added_blurb_does_not_run_into_the_readers_blockquote():
    # Given an OSK body whose reader put a quotation under Description
    body = render_body("Dune", "", None, ["Frank Herbert"]).replace(
        "## Description\n", "## Description\n> My own quotation.\n"
    )

    # When enrichment adds the blurb
    enriched = add_description_callout(body, "A desert planet.")

    # Then a blank line keeps them apart, so the quotation stays the reader's
    assert enriched is not None
    assert (
        "> [!abstract]- Description\n> A desert planet.\n\n> My own quotation.\n"
        in enriched
    )
    prose, description = split_body(enriched, ("Dune",))
    assert description == "A desert planet."
    assert "> My own quotation." in prose


# --- Libris IDs (moved from test_migrate.py, #247) ---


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


# --- Bodies, read from the layout before ADR 0038 (from test_migrate.py, #247) ---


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
