"""Tests enforcing ADR 0038: one vocabulary, end to end.

The modelled fields took OSK's names everywhere a person or a client meets them:
the note, the replica, the REST API, the MCP tools and the extension. A rename
of this width leaves survivors, and a survivor is a second spelling of a field -
the defect ADR 0028 exists to prevent. These assert on the source, as that
ADR's tests do, because a survivor's symptom is a field that is quietly empty,
not an error.
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "libris"
EXTENSION = ROOT / "extension"

# The names ADR 0038 retired, and what each became.
RETIRED_FIELDS = {
    "page_count": "pages",
    "date_published": "published_on",
    "cover_thumbnail": "cover",
    "genres": "categories",
    "series": "franchise",
    "format": "consumed_via",
}
# A Book Candidate's own names for two of those fields. They are retired as
# attributes, not as strings: Google Books' JSON calls the cover `thumbnail`,
# and notes from before ADR 0005 carry `published_date` and `thumbnail` as keys
# that the cleanup still knows how to rename.
RETIRED_CANDIDATE_ATTRIBUTES = {"thumbnail": "cover", "published_date": "published_on"}

# The old format migration reads notes as they were before ADR 0038, so it has
# to name the old field. #247 deletes it along with the other Exocortex
# migrations; until then it is the one named exemption.
_EXEMPT = {"migrate.py": {"_render_formats", "plan_note_format_migration"}}


def _names_a_retired_field(text: str) -> str | None:
    """Whether a string literal names a retired field, as a key or a YAML line.

    A key is the whole string. A YAML line can be any line of it, indented or
    not: a composed note is one literal, or several adjacent ones that Python
    joins into one, with its keys on every line but the first.

    Args:
        text: The literal's value.

    Returns:
        The retired name, or None when the literal names none.
    """
    if text in RETIRED_FIELDS:
        return text
    for line in text.splitlines():
        stripped = line.lstrip()
        for old in RETIRED_FIELDS:
            if stripped.startswith(f"{old}:"):
                return old
    return None


def _retired_names_in(source: str, exempt: set[str]) -> list[str]:
    """Find every use of a retired name as a field in a Python module.

    Args:
        source: The module's source.
        exempt: Functions whose bodies are allowed the old names.

    Returns:
        A description of each use, empty when there are none.
    """
    tree = ast.parse(source)
    spans = [
        (node.lineno, node.end_lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in exempt
    ]

    def exempted(line: int) -> bool:
        return any(start <= line <= end for start, end in spans)

    attribute_names = RETIRED_FIELDS.keys() | RETIRED_CANDIDATE_ATTRIBUTES.keys()
    found: list[str] = []
    for node in ast.walk(tree):
        name = None
        # As a key or a YAML line: "format", or "format:" on any line of a
        # composed note.
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            name = _names_a_retired_field(node.value)
        # As a parameter, a keyword argument, an attribute or a declared field:
        # an MCP tool's `format=`, a model's `page_count: int`, `book.genres`.
        elif isinstance(node, ast.arg) and node.arg in attribute_names:
            name = node.arg
        elif isinstance(node, ast.keyword) and node.arg in attribute_names:
            name = node.arg
        elif isinstance(node, ast.Attribute) and node.attr in attribute_names:
            name = node.attr
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in attribute_names
        ):
            name = node.target.id
        if name is not None and not exempted(node.lineno):
            found.append(f"line {node.lineno}: {name!r}")
    return found


def test_no_module_uses_a_retired_field_name():
    # Given every module in the package
    offenders = []
    for path in sorted(SRC.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        exempt = _EXEMPT.get(path.name, set())
        offenders.extend(
            f"{path.name}:{hit}" for hit in _retired_names_in(source, exempt)
        )

    # Then none of them spells a field the way it was spelled before ADR 0038.
    # Use the new name: page_count -> pages, date_published -> published_on,
    # cover_thumbnail -> cover, genres -> categories, series -> franchise,
    # format -> consumed_via; a candidate's thumbnail -> cover and
    # published_date -> published_on.
    assert offenders == [], "; ".join(offenders)


def test_the_exemptions_still_exist():
    # Given the functions excused from the rule
    for module, functions in _EXEMPT.items():
        tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
        defined = {
            node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
        }

        # Then each is still there. An exemption outliving what it excused is a
        # hole in the rule that nothing reports.
        assert functions <= defined, f"{module}: {sorted(functions - defined)}"


# Every way a script reaches a field by name. The extension has no legacy keys
# to read, so a candidate's old names are retired there in every form.
_SCRIPT_NAMES = "|".join(
    sorted(RETIRED_FIELDS.keys() | RETIRED_CANDIDATE_ATTRIBUTES.keys())
)
_RETIRED_IN_SCRIPT = re.compile(
    # candidate.thumbnail
    rf"\.(?:{_SCRIPT_NAMES})\b"
    # "format" anywhere: a quoted key, or candidate["thumbnail"]
    rf"|[\"'`](?:{_SCRIPT_NAMES})[\"'`]"
    # { format: [...] }, an unquoted object key
    rf"|(?<![\w$.])(?:{_SCRIPT_NAMES})\s*:"
)


@pytest.mark.parametrize(
    "line",
    [
        "if (candidate.thumbnail) {",
        'const cover = candidate["thumbnail"];',
        "const year = candidate['published_date'];",
        'body.overrides = { "format": ["Audiobook"] };',
        'body.overrides = { format: ["Audiobook"] };',
        "  series: name,",
        "fields.genres.values",
    ],
)
def test_the_script_check_sees_each_way_a_field_is_named(line):
    # Then each spelling of a retired field in a script is caught
    assert _RETIRED_IN_SCRIPT.search(line)


@pytest.mark.parametrize(
    "line",
    [
        "if (candidate.cover) {",
        'body.overrides = { consumed_via: ["Audiobook"] };',
        "const information = 1;",
        "text.textContent = `${describe(candidate)}`;",
        "label: 'Formats',",
    ],
)
def test_the_script_check_passes_the_new_names(line):
    # Then a script using the new names, or a word that merely contains an old
    # one, is not flagged
    assert not _RETIRED_IN_SCRIPT.search(line)


@pytest.mark.parametrize(
    "text",
    [
        "format",
        "page_count: 412\n",
        "title: Dune\npage_count: 412\n",
        "---\ntitle: Dune\n  genres:\n    - Fiction\n",
        "title: Dune\nseries: Dune Chronicles\n",
    ],
)
def test_the_python_check_sees_a_retired_key_on_any_line(text):
    # Then a key, or a YAML key on any line of a composed note, is caught
    assert _names_a_retired_field(text) is not None


def test_the_module_check_sees_a_key_split_across_adjacent_literals():
    # Given a module composing a note from adjacent literals, a retired key in
    # the second. Held as source text, so a formatter cannot join them.
    source = 'NOTE = (\n    "title: Dune\\n"\n    "series: Dune Chronicles\\n"\n)\n'

    # Then the module check sees it: Python joins adjacent literals into one,
    # and the key sits on that one string's second line
    assert _retired_names_in(source, set()) == ["line 2: 'series'"]


@pytest.mark.parametrize(
    "text",
    [
        "consumed_via",
        "title: Dune\npages: 412\n",
        "No such format: 'xml'. Use json or csv.",
        "formats",
    ],
)
def test_the_python_check_passes_the_new_names(text):
    # Then new names, and prose that mentions an old word, are not flagged
    assert _names_a_retired_field(text) is None


def test_the_extension_uses_no_retired_field_name():
    # Given every script and page the extension ships or tests itself with
    files = [
        path
        for pattern in ("*.js", "*.html", "lib/*.js")
        for path in EXTENSION.glob(pattern)
    ]
    assert files, "found no extension files; the glob is wrong"

    offenders = [
        f"{path.relative_to(EXTENSION)}:{number}: {line.strip()}"
        for path in files
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if _RETIRED_IN_SCRIPT.search(line)
    ]

    # Then it reads and sends the fields by their new names. The extension
    # takes field names from the daemon, but a search result's cover and date
    # it reads by name, and those went silently empty when the daemon renamed
    # them.
    assert offenders == [], "; ".join(offenders)
