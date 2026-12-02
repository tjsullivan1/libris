"""Tests for the Book Note loader, renderer and body layout (ADR 0038, #241).

The loader and renderer are the seam ADR 0038 builds the OSK vocabulary into.
Today they change nothing, and these tests hold them to that: a note read and
written back through them is the note that was there.
"""

import pytest

from libris.api import BookCandidate
from libris.markdown import (
    create_book_note,
    split_frontmatter,
    update_frontmatter_from_book,
)
from libris.note_format import (
    READER_HEADING,
    add_description_callout,
    add_missing_title_heading,
    description_callout_lines,
    has_description_callout,
    has_title_heading,
    load_book_frontmatter,
    merge_bodies,
    render_body,
    render_book_note,
    split_body,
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
