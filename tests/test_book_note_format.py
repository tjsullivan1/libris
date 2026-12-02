"""Tests for the Book Note loader, renderer and body layout (ADR 0038, #241).

The loader and renderer are the seam ADR 0038 builds the OSK vocabulary into.
Today they change nothing, and these tests hold them to that: a note read and
written back through them is the note that was there.
"""

from libris.markdown import split_frontmatter
from libris.note_format import (
    READER_HEADING,
    add_missing_title_heading,
    load_book_frontmatter,
    merge_bodies,
    render_body,
    render_book_note,
    title_heading,
)

# Spelled the way Obsidian spells a note on the Shelf: empty values with no
# `null`, an indented list, an ISBN-10 that YAML 1.2 would read as a number, a
# long title on one line, an apostrophe, and a date that must stay text. The
# body opens with an indented code block, the shape #99 broke.
_SHELF_NOTE = (
    "---\n"
    "libris_id: lb-2020-05-05-abc123\n"
    "title: \"Boys' Club: A Very Long Title That PyYAML Would Otherwise Fold Onto A "
    'Second Line At Eighty Columns"\n'
    "authors:\n"
    "  - Frank Herbert\n"
    "  - Brian Herbert\n"
    'isbn: "0786937521"\n'
    "pages: 412\n"
    'published_on: "1965"\n'
    "categories:\n"
    "  - Fiction\n"
    "franchise:\n"
    "status: Read\n"
    "priority:\n"
    "rating: 4\n"
    "consumed_via:\n"
    "  - Audiobook\n"
    "tags: Book\n"
    "date_added: 2020-05-05\n"
    "date_finished: 2021-01-02\n"
    "aliases:\n"
    "  - Boys' Club\n"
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
    written = render_book_note(load_book_frontmatter(frontmatter_yaml), body)

    # Then not a byte moves, in the frontmatter or the body
    assert written == _SHELF_NOTE


def test_the_body_is_rendered_exactly_as_given():
    # Given a body that opens with blank lines and an indented block
    body = "\n\n    indented\n"

    # When a note is rendered with it
    written = render_book_note({"title": "Dune"}, body)

    # Then the body follows the closing fence untouched (#99)
    assert written == "---\ntitle: Dune\n---\n" + body


def test_a_body_opening_at_the_readers_section_gains_the_title_heading():
    # Given a body that starts at the reader's section and has no H1
    body = f"\n\n{READER_HEADING}\n\nMy notes.\n"

    # When the missing heading is repaired
    repaired = add_missing_title_heading(body, "Dune")

    # Then the title heading goes above it, and the blank lines that opened the
    # body go rather than sitting between the heading and its section
    assert repaired == f"\n# Dune\n\n{READER_HEADING}\n\nMy notes.\n"


def test_a_body_with_any_h1_of_its_own_is_left_alone():
    # Given a body that starts at the reader's section but carries an H1 later,
    # which may be the reader's own heading
    body = f"{READER_HEADING}\n\n# Highlights\n\nA quote.\n"

    # Then there is nothing to repair
    assert add_missing_title_heading(body, "Dune") is None


def test_a_body_is_not_repaired_without_a_title_to_repair_it_with():
    # Given a body that would need the repair
    body = f"{READER_HEADING}\n\nMy notes.\n"

    # Then a missing or non-text title repairs nothing
    assert add_missing_title_heading(body, None) is None
    assert add_missing_title_heading(body, "") is None
    assert add_missing_title_heading(body, ["Dune"]) is None


def test_a_body_not_opening_at_the_readers_section_is_left_alone():
    # Given a body that opens with the reader's own prose
    body = "Some prose first.\n\n## Notes\n"

    # Then the repair does not apply
    assert add_missing_title_heading(body, "Dune") is None


def test_a_new_body_opens_with_the_title_heading_then_the_readers_section():
    # When a body is rendered for a new note
    body = render_body("Dune", "", None)

    # Then it is the title heading, then the reader's section
    assert body == f"{title_heading('Dune')}\n\n{READER_HEADING}\n"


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
