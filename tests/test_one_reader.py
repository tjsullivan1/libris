"""Tests enforcing ADR 0028: a Book Note is read through one reader.

These assert on the source rather than on behaviour, which is unusual and
deliberate. The defect ADR 0028 records is not a wrong answer that a normal
test would catch - it is a *second* reader, written later, that quietly knows
less than the first. Its symptom is a shorter list, not an error.

Five changes have fixed that defect (#92, #99, #101, #105, #75). Every one was
found after it shipped, and the last was written in ten minutes with the obvious
tool by somebody who had just spent two days consolidating readers. A document
does not catch that. This does.
"""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "libris"

# `markdown.py` defines the reader, so it is the one module allowed to know how
# a frontmatter fence is written.
#
# Only *reading* a fence counts. Composing one, to write a note back out, is not
# the defect this guards and several modules legitimately do it. What must not
# spread is code that decides whether some text *is* a fence, because that is
# the knowledge that drifted nine ways in #101.
#
# The two are told apart by metacharacters: a pattern that reads a fence
# anchors, escapes or groups, and a string that composes one does none of it.
# Written with chr(92) rather than a backslash so this file does not trip its
# own guard.
_PATTERN_TOKENS = ("^", chr(92) + "s", "(.*", "(?", "[^", chr(92) + "n(")

# Walking the whole Shelf to look for damage is what `_read_shelf` is for.
# `index_for` is a cached index for Library queries, and `BookNote.read` returns
# None for a note whose frontmatter will not parse - so the index omits exactly
# the notes a damage check exists to find (#75).
_DAMAGE_CHECKS = ("find_encoding_damage", "find_id_collisions", "inspect_shelf")


def _module_sources() -> dict[str, str]:
    """Every libris module, by filename."""
    return {
        path.name: path.read_text(encoding="utf-8") for path in sorted(SRC.glob("*.py"))
    }


def _fence_parsers(source: str) -> list[str]:
    """Find code that decides whether text is a frontmatter fence.

    Args:
        source: A module's source.

    Returns:
        A description of each offending expression, empty when there are none.
    """
    found: list[str] = []
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue

        # A fence literal at all. Not "compared against a fence" or "passed to
        # a call" - those were two spellings of this, and chasing spellings is
        # how three rounds of review each found one more. A module outside
        # markdown.py holding `"---"` is already carrying the knowledge ADR 0028
        # says lives in one place, whatever it goes on to do with it. That also
        # covers `FENCE = "---"` used a hundred lines later, which no check at
        # the point of use can see.
        #
        # Exactly `"---"`, not stripped to it. A piece of a composed note
        # carries its layout, newlines and all, and writing a note back out is
        # not the defect this guards - migrate builds one by concatenation. A
        # fence being *recognised* never carries the newline.
        if node.value == "---":
            found.append(f"line {node.lineno}: holds a --- fence literal")
            continue

        # A regex that reads a fence carries metacharacters; a string composing
        # one carries none.
        if "---" in node.value and any(
            token in node.value for token in _PATTERN_TOKENS
        ):
            found.append(f"line {node.lineno}: holds a --- fence pattern")

    return found


def test_only_markdown_knows_how_a_frontmatter_fence_is_written():
    # Given every module in the package but the one that defines the reader
    offenders = []
    for name, source in _module_sources().items():
        if name == "markdown.py":
            continue
        offenders.extend(f"{name}:{where}" for where in _fence_parsers(source))

    # Then none of them decides for itself what a fence is. Nine hand-rolled
    # splits in three disagreeing dialects is what #101 removed; this is what
    # stops the tenth being written. Read through `markdown.split_frontmatter`,
    # or `markdown.unterminated_frontmatter` for a block that is never closed.
    assert offenders == [], "; ".join(offenders)


def test_a_damage_check_does_not_read_the_shelf_through_the_index():
    # Given the service module, where the Shelf-wide checks live
    source = (SRC / "service.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    functions = {
        node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }

    offenders = []
    for name in _DAMAGE_CHECKS:
        assert name in functions, f"{name} has been renamed; update ADR 0028's test"
        # Both spellings: `index_for(...)` and `shelf.index_for(...)`. A guard
        # that only sees the bare name is undone by an import style change.
        called = set()
        for call in ast.walk(functions[name]):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name):
                called.add(call.func.id)
            elif isinstance(call.func, ast.Attribute):
                called.add(call.func.attr)
        if "index_for" in called:
            offenders.append(name)

    # Then no damage check reaches for the index. `BookNote.read` returns None
    # for a note whose frontmatter will not parse, so the index silently omits
    # precisely the notes these checks exist to find (#75). Use `_read_shelf`.
    assert offenders == [], (
        f"{', '.join(offenders)} read the Shelf through index_for, which drops "
        "unparseable notes. See ADR 0028."
    )


@pytest.mark.parametrize("check", _DAMAGE_CHECKS)
def test_every_damage_check_is_named_in_the_test_that_guards_them(check):
    # Given the list this test file guards
    source = (SRC / "service.py").read_text(encoding="utf-8")

    # Then each name in it still exists. The guard is only worth as much as its
    # list, and a check renamed or added without updating this is how the list
    # silently stops covering the module.
    assert f"def {check}(" in source


# The plain YAML layer beneath the Book Note loader and renderer (ADR 0038).
# Parsing or dumping a Book Note through it directly skips whatever the loader
# and renderer know about how a field is written on disk - the same defect as a
# tenth fence reader, one layer up.
_PLAIN_YAML = frozenset({"parse_frontmatter_yaml", "dump_frontmatter_yaml"})

# `note_format` defines both layers. `migrate` reads the Shelf as it was before
# a migration, which is precisely what the loader must not know about.
_MAY_USE_PLAIN_YAML = frozenset({"note_format.py", "migrate.py"})


def _plain_yaml_uses(source: str) -> list[str]:
    """Find every reference to the plain YAML layer in a module.

    A reference, not a call: importing the name, aliasing it, or passing it as
    a callback all reach the plain layer without a call at the point of use.

    Args:
        source: A module's source.

    Returns:
        A description of each reference, empty when there are none.
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.alias) and node.name.split(".")[-1] in _PLAIN_YAML:
            found.append(f"line {node.lineno}: imports {node.name}")
        elif isinstance(node, ast.Name) and node.id in _PLAIN_YAML:
            found.append(f"line {node.lineno}: uses {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in _PLAIN_YAML:
            found.append(f"line {node.lineno}: uses {node.attr}")
    return found


def test_a_book_note_is_parsed_and_rendered_only_through_its_own_loader():
    # Given every module but the two allowed the plain YAML layer
    offenders = []
    for name, source in _module_sources().items():
        if name in _MAY_USE_PLAIN_YAML:
            continue
        offenders.extend(f"{name}:{where}" for where in _plain_yaml_uses(source))

    # Then none reaches past the Book Note loader and renderer. Use
    # `note_format.load_book_frontmatter` to read fields and
    # `note_format.render_book_note` to write a note back out.
    assert offenders == [], "; ".join(offenders)


def test_only_note_format_names_the_readers_own_section():
    # Given every module but the one that owns the body layout
    offenders = []
    for name, source in _module_sources().items():
        if name == "note_format.py":
            continue
        for node in ast.walk(ast.parse(source)):
            # The heading itself, as a value code compares or writes. Prose that
            # mentions it in a docstring is not layout knowledge.
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.strip() == "## Notes"
            ):
                offenders.append(f"{name}:line {node.lineno}")

    # Then the heading over the reader's writing is spelled in one place. Two
    # repair paths each spelled it, and ADR 0038 changes it.
    assert offenders == [], "; ".join(offenders)
