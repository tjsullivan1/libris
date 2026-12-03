"""`libris migrate osk`: move the Shelf from Exocortex into the OSK vault.

Reads every Book Note the Exocortex way - the field names ADR 0005 made
canonical, the `## Notes` body of ADR 0009 - and writes it the OSK way into a
new folder, keeping its filename (ADR 0038). The source is never written to.

The command refuses rather than guesses. A note it cannot read, or whose series
names more than one franchise, is listed and not converted. Every clean-up it
makes is counted and reported. Before anything is written, each converted note
is read back through the Book Note loader and compared with its source, field
by field and in its body; any difference the clean-ups do not account for
stops the run with nothing written.

The Exocortex reader is `_read_exocortex`, and it is the only code in the
package that names the retired fields: the vocabulary guard exempts it and
nothing else (`tests/test_one_vocabulary.py`). The earlier Exocortex migrations
- ADR 0009's body rewrite, the format migration and the ISBN repair - were
deleted with it: against OSK the first would rewrite bodies back to `## Notes`.
"""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .markdown import (
    NoteNameTaken,
    NoteWriteFailed,
    create_note,
    split_frontmatter,
)
from .note_format import (
    DATE_FIELDS,
    LINKABLE_FIELDS,
    MODELLED_FIELDS,
    READER_SECTION,
    UNTRIAGED_PRIORITY,
    dump_frontmatter_yaml,
    has_legacy_layout,
    load_book_frontmatter,
    migrate_legacy_fields,
    parse_frontmatter_yaml,
    plain_name,
    render_body,
    render_book_note,
    split_body,
)
from .service import _read_shelf

# Each clean-up, as the report names it. Every change the migration makes to a
# value is one of these, or a field renamed: nothing is changed silently.
RATING_ZERO = "rating 0 cleared (unrated)"
QUOTED_RATING = "a quoted rating read as a number"
NOT_TO_READ = "Not To Read became Abandoned"
UNSET_PRIORITY = f"an unset priority became {UNTRIAGED_PRIORITY}"
NULL_AUTHOR = "a [[null]] author removed"
AUTHOR_AS_TEXT = "an author held as text became a list"
BOOK_TAG = "the old Book tag dropped"
ONE_ITEM_SERIES = "a one-item series became a single franchise"
EMPTY_SERIES = "an empty series list became unset"

# OSK's spelling of the three priorities Exocortex used (ADR 0038).
_PRIORITIES = {"Low": "50 - Low", "Medium": "40 - Medium", "High": "30 - High"}

# A date that is ISO 8601 as far as it goes: a year, a month or a day. Anything
# else is carried as the text it is (ADR 0030), and reported.
_ISO_SHAPED = re.compile(r"\A\d{4}(?:-\d{2}(?:-\d{2})?)?\Z")
_REPORTED_DATES = (*DATE_FIELDS, "published_on")

# Keys the renderer adds or grows on every note, so the round-trip check
# expects them in the result whether or not the source held them.
_RENDERER_KEYS = frozenset({"aliases", "created", "tags"})


class RoundTripFailed(Exception):
    """A converted note did not read back as its source: nothing was written."""


@dataclass
class _Exocortex:
    """One note's fields under OSK's names, and what reading them changed."""

    fields: dict[str, Any]
    cleanups: list[str] = field(default_factory=list)
    renamed: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)


def _read_exocortex(raw: dict[str, Any]) -> _Exocortex:
    """Read a Book Note's fields the Exocortex way, into OSK's names.

    The one function that may name the fields ADR 0038 retired: the vocabulary
    guard exempts it by name. Links are left as they were written; the loader
    unlinks them, and the renderer keeps them.

    Args:
        raw: The note's frontmatter, as plain YAML parses it.

    Returns:
        The fields under their new names after the clean-ups, each clean-up and
        rename made, and why the note cannot be converted, if it cannot.
    """
    retired = {
        "page_count": "pages",
        "date_published": "published_on",
        "cover_thumbnail": "cover",
        "genres": "categories",
        "series": "franchise",
        "format": "consumed_via",
    }
    fields = dict(raw)
    found = _Exocortex(fields)
    # The names cleanup has always migrated (`Author`, `Referred From`), by
    # the same rule it uses.
    migrate_legacy_fields(fields)

    for old, new in retired.items():
        if old not in fields:
            continue
        if new in fields:
            # Both spellings: which one is the field is not ours to guess.
            found.refusals.append(f"holds both {old} and {new}")
            continue
        value = fields.pop(old)
        fields[new] = value
        if value not in (None, "", []):
            found.renamed.append(f"{old} -> {new}")

    franchise = fields.get("franchise")
    if isinstance(franchise, list):
        if len(franchise) > 1:
            names = ", ".join(str(entry) for entry in franchise)
            found.refusals.append(f"names {len(franchise)} series ({names})")
        elif len(franchise) == 1:
            fields["franchise"] = franchise[0]
            found.cleanups.append(ONE_ITEM_SERIES)
        else:
            fields["franchise"] = None
            found.cleanups.append(EMPTY_SERIES)

    rating = fields.get("rating")
    if isinstance(rating, str) and rating.strip().isdigit():
        rating = int(rating.strip())
        fields["rating"] = rating
        found.cleanups.append(QUOTED_RATING)
    if rating == 0 and not isinstance(rating, bool):
        fields["rating"] = None
        found.cleanups.append(RATING_ZERO)

    if fields.get("status") == "Not To Read":
        # No finish date is invented: when it was given up is not recorded.
        fields["status"] = "Abandoned"
        found.cleanups.append(NOT_TO_READ)

    priority = fields.get("priority")
    if isinstance(priority, (list, dict)):
        found.refusals.append(f"has a priority that is not one value ({priority!r})")
    elif priority in _PRIORITIES:
        fields["priority"] = _PRIORITIES[priority]
        found.cleanups.append(f"priority {priority} became {_PRIORITIES[priority]}")
    elif priority is None or (isinstance(priority, str) and not priority.strip()):
        fields["priority"] = UNTRIAGED_PRIORITY
        found.cleanups.append(UNSET_PRIORITY)

    authors = fields.get("authors")
    if isinstance(authors, str):
        # One name as text, as `Author:` held it: a list, as cleanup makes it.
        authors = fields["authors"] = [authors]
        found.cleanups.append(AUTHOR_AS_TEXT)
    if isinstance(authors, list):
        named = [
            a for a in authors if not (isinstance(a, str) and a.strip() == "[[null]]")
        ]
        if len(named) != len(authors):
            fields["authors"] = named
            found.cleanups.extend([NULL_AUTHOR] * (len(authors) - len(named)))

    if "tags" in fields:
        tags, dropped = _without_book_tag(fields["tags"])
        if dropped:
            fields["tags"] = tags
            found.cleanups.append(BOOK_TAG)
    return found


def _without_book_tag(tags: object) -> tuple[object, bool]:
    """The tags with every spelling of Exocortex's `Book` tag taken out.

    `Book`, `book`, `[Book]`, a list item, or one of a comma-separated pair
    (`book, review`) - each a spelling the Shelf holds. A comma-separated value
    is split as Obsidian reads it, but only when it holds the tag.

    Args:
        tags: The `tags` value as the note holds it.

    Returns:
        The tags without it - None when nothing else was there - and whether
        it was there to drop.
    """

    def is_book(tag: object) -> bool:
        return isinstance(tag, str) and tag.strip().lower() == "book"

    def parts(tag: object) -> list[object]:
        if isinstance(tag, str) and "," in tag:
            pieces = [piece.strip() for piece in tag.split(",") if piece.strip()]
            if any(is_book(piece) for piece in pieces):
                return pieces
        return [tag]

    items = (
        tags if isinstance(tags, list) else [tags] if isinstance(tags, str) else None
    )
    if items is None:
        return tags, False
    split = [piece for tag in items for piece in parts(tag)]
    kept = [tag for tag in split if not is_book(tag)]
    if len(kept) == len(split) and split == items:
        return tags, False
    return (kept or None), True


@dataclass
class OskConversion:
    """What `migrate osk` would do with one Book Note."""

    source: Path
    target: Path
    # The note's full text in OSK's shape, or None when it was refused.
    converted: str | None = None
    # Why it is not converted; empty when it is.
    refusals: list[str] = field(default_factory=list)
    cleanups: list[str] = field(default_factory=list)
    renamed: list[str] = field(default_factory=list)
    # Reader's writing beyond the blurb, moved under the reader's section.
    moved_writing: bool = False
    no_author: bool = False
    # Date fields whose value is carried as text but is not ISO-shaped.
    odd_dates: list[str] = field(default_factory=list)
    # How the converted note fails to read back as its source.
    mismatches: list[str] = field(default_factory=list)
    # The target holds exactly what would be written: a re-run.
    unchanged: bool = False

    @property
    def writes(self) -> bool:
        """Whether applying the migration writes this note."""
        return self.converted is not None and not self.refusals and not self.unchanged


@dataclass
class OskPlan:
    """The conversion of every note on a Shelf, worked out before any write."""

    conversions: list[OskConversion]

    @property
    def to_write(self) -> list[OskConversion]:
        """The notes applying the plan would write."""
        return [c for c in self.conversions if c.writes]

    @property
    def refused(self) -> list[OskConversion]:
        """The notes that are not converted, and why."""
        return [c for c in self.conversions if c.refusals]

    @property
    def mismatched(self) -> list[OskConversion]:
        """The notes that did not read back as their source."""
        return [c for c in self.conversions if c.mismatches]

    def counts(self, attribute: str) -> Counter[str]:
        """How many times each label in a list attribute was recorded.

        Args:
            attribute: `cleanups` or `renamed`.

        Returns:
            The count of each label across every note.
        """
        tally: Counter[str] = Counter()
        for conversion in self.conversions:
            tally.update(getattr(conversion, attribute))
        return tally


def find_vault(folder: Path) -> Path | None:
    """The Obsidian vault a folder is inside, if it is inside one.

    Args:
        folder: The folder to look from.

    Returns:
        The nearest folder at or above it holding an `.obsidian` folder.
    """
    for candidate in (folder, *folder.parents):
        if (candidate / ".obsidian").is_dir():
            return candidate
    return None


def plan_osk_migration(source: Path, target: Path) -> OskPlan:
    """Work out the conversion of every Book Note in `source` into `target`.

    Reads and writes nothing but `source`'s notes, and `target`'s where one of
    the same name is already there.

    Args:
        source: The Exocortex Book List.
        target: The OSK folder the notes are written into.

    Returns:
        One conversion per file in `source`, refused ones included.
    """
    return OskPlan(
        [
            _convert_or_refuse(shelf_file, target / shelf_file.path.name)
            for shelf_file in _read_shelf(source, load=parse_frontmatter_yaml)
        ]
    )


def _convert_or_refuse(shelf_file: Any, target: Path) -> OskConversion:
    """Convert one note, refusing it if a value in it is a shape nothing expects.

    A note holding, say, a list where one value belongs failed deep in the
    conversion and ended the plan for the whole Shelf, naming nothing (#258
    review). One odd note is that note's problem: it is refused and named,
    and the rest are planned.

    Args:
        shelf_file: The note as the damage-reporting reader found it.
        target: Where it would be written.

    Returns:
        The conversion, or a refusal saying what went wrong.
    """
    try:
        return _convert(shelf_file, target)
    except (TypeError, ValueError, AttributeError) as exc:
        conversion = OskConversion(source=shelf_file.path, target=target)
        conversion.refusals.append(
            f"could not be converted ({type(exc).__name__}: {exc})"
        )
        return conversion


def _convert(shelf_file: Any, target: Path) -> OskConversion:
    """Convert one note, check it reads back, and compare it with the target.

    Args:
        shelf_file: The note as the damage-reporting reader found it.
        target: Where it would be written.

    Returns:
        The conversion, refused when the note cannot be read or converted.
    """
    conversion = OskConversion(source=shelf_file.path, target=target)
    if shelf_file.unreadable:
        conversion.refusals.append("could not be read")
        return conversion
    if shelf_file.not_utf8:
        conversion.refusals.append("is not UTF-8, and would be written damaged")
        return conversion
    if not shelf_file.has_mapping:
        conversion.refusals.append("its frontmatter does not parse")
        return conversion

    exocortex = _read_exocortex(shelf_file.frontmatter)
    conversion.refusals = exocortex.refusals
    fields = exocortex.fields
    title = fields.get("title")
    if not isinstance(title, str) or not title.strip():
        conversion.refusals.append("has no title")
    if conversion.refusals:
        # Not converted, so nothing is counted as done to it.
        return conversion
    conversion.cleanups = exocortex.cleanups
    conversion.renamed = exocortex.renamed

    conversion.no_author = not fields.get("authors")
    conversion.odd_dates = [
        f"{name} = {fields[name]!r}"
        for name in _REPORTED_DATES
        if fields.get(name) not in (None, "")
        and not _ISO_SHAPED.match(str(fields[name]))
    ]

    # The source's fields under their new names, as text, so the renderer
    # finds the links a person made in them, as it does on any write (#245).
    on_disk = dump_frontmatter_yaml(fields)
    data = load_book_frontmatter(on_disk)
    # Read in the layout the body is in: an Exocortex note's, or OSK's for a
    # note converted already, so converting it again gives it back unchanged.
    prose, description = split_body(
        shelf_file.body, (title,), legacy=has_legacy_layout(shelf_file.body, (title,))
    )
    conversion.moved_writing = bool(prose)
    authors = [a for a in data.get("authors") or [] if isinstance(a, str)]
    body = render_body(title, prose, description, authors)
    conversion.converted = render_book_note(data, body, on_disk=on_disk)
    conversion.mismatches = _round_trip(
        fields, shelf_file.body, prose, description, conversion.converted
    )

    if target.exists():
        try:
            held = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            conversion.refusals.append(
                f"is in the target already, and unreadable ({exc})"
            )
            return conversion
        if held.replace("\r\n", "\n") == conversion.converted:
            conversion.unchanged = True
        else:
            conversion.refusals.append(
                "is in the target already, and differs: left alone"
            )
    return conversion


def _round_trip(
    source: dict[str, Any],
    source_body: str,
    prose: str,
    description: str | None,
    converted: str,
) -> list[str]:
    """How a converted note fails to read back as its source.

    Every modelled field is compared after the loader has read it, under its
    new name and after the clean-ups; names a person may link are compared
    unlinked on both sides, as the loader reads them. Every other field must
    come back exactly, `aliases` may only grow, and the body must hold the same
    writing and blurb.

    Args:
        source: The note's fields under OSK's names, after the clean-ups.
        source_body: The source's body, as it was read.
        prose: The reader's writing taken from the source body.
        description: The blurb taken from the source body.
        converted: The converted note's full text.

    Returns:
        One line per difference, empty when it reads back as its source.
    """
    split = split_frontmatter(converted)
    if split is None:
        return ["the converted note has no frontmatter"]
    got = load_book_frontmatter(split[0])
    if not isinstance(got, dict):
        return ["the converted note's frontmatter is not a mapping"]
    want = load_book_frontmatter(dump_frontmatter_yaml(source))

    differences = []
    # `created` is filled from `date_added` when unset, and otherwise kept: an
    # existing one that changed is a difference like any other (#258 review).
    want_created = want.get("created")
    if want_created is None:
        want_created = want.get("date_added")
    if got.get("created") != want_created:
        differences.append(
            f"created: {want_created!r} came back as {got.get('created')!r}"
        )
    for name in sorted(set(MODELLED_FIELDS) | (want.keys() - _RENDERER_KEYS)):
        expected = _comparable(name, want.get(name))
        actual = _comparable(name, got.get(name))
        if expected != actual:
            differences.append(f"{name}: {expected!r} came back as {actual!r}")
    for name in sorted(
        got.keys() - want.keys() - _RENDERER_KEYS - set(MODELLED_FIELDS)
    ):
        differences.append(f"{name}: not in the source, but in the result")

    title = want.get("title")
    aliases = _as_list(got.get("aliases"))
    for alias in [*_as_list(want.get("aliases")), title]:
        if alias not in aliases:
            differences.append(f"aliases: lost {alias!r}")

    read_prose, read_description = split_body(split[1], (str(title),))
    for line in _lost_lines(source_body, split[1]):
        differences.append(f"the body lost the line {line!r}")
    if read_prose != prose:
        differences.append(
            f"the {READER_SECTION} section does not hold the reader's writing"
        )
    if read_description != description:
        differences.append("the description did not come back")
    return differences


def _as_list(value: object) -> list[Any]:
    """A value that may be one item or a list of them, as a list."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


# The lines of an Exocortex body that are its layout rather than its content:
# the wrapper over the reader's section, and the heading a description sat
# under before it was a callout. Everything else must reach the new body.
_LAYOUT_LINE = re.compile(r"\A#{1,6}[ \t]*(Notes|Description)[ \t]*\Z")


def _lost_lines(source_body: str, converted_body: str) -> list[str]:
    """Lines of the source body that the converted body does not hold.

    Independent of `split_body`, so a fault in how the body was taken apart
    cannot also hide itself (#258 review). Each line of the source must appear
    in the result as many times as it appeared - as itself, or quoted, for a
    description that became a callout - apart from the old layout's own
    headings.

    Args:
        source_body: The body as it was read from the source.
        converted_body: The body as it was written.

    Returns:
        Each line lost, in the order the source holds them.
    """
    held = Counter(line.rstrip() for line in converted_body.splitlines())
    # One wrapper and one description heading: a second missing Notes heading
    # is the reader's, and lost (#258 review).
    layout_allowance = Counter({"Notes": 1, "Description": 1})
    lost = []
    for line in source_body.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        for form in (line, f"> {line}", f">{line}"):
            if held[form]:
                held[form] -= 1
                break
        else:
            layout = _LAYOUT_LINE.match(line.strip())
            if layout and layout_allowance[layout.group(1)]:
                layout_allowance[layout.group(1)] -= 1
            else:
                lost.append(line)
    return lost


def _comparable(name: str, value: object) -> object:
    """A field's value in the form two readings of it are compared in.

    Args:
        name: The field.
        value: Its value, as the loader read it.

    Returns:
        The value with link syntax removed from a name a person may link, and
        a list's order ignored where the renderer sorts it.
    """
    if name in LINKABLE_FIELDS:
        if isinstance(value, list):
            value = [plain_name(v) if isinstance(v, str) else v for v in value]
        elif isinstance(value, str):
            value = plain_name(value)
    if name == "tags" and value == []:
        value = None
    if isinstance(value, list) and name != "authors":
        return sorted(value, key=repr)
    return value


@dataclass(frozen=True)
class OskOutcome:
    """What applying an `OskPlan` wrote."""

    written: int
    # A file appeared at the target between planning and writing.
    taken: list[Path] = field(default_factory=list)
    # Could not be created: denied, or the disk refused.
    unwritten: list[Path] = field(default_factory=list)
    # A write failed partway and the partial note could not be removed.
    damaged: list[Path] = field(default_factory=list)


def apply_osk_migration(plan: OskPlan) -> OskOutcome:
    """Write every converted note the plan holds, creating each one.

    Nothing is overwritten: a note is created, and a file that appeared at its
    path since planning is left alone and named. Nothing is written at all if
    any note failed its round-trip check.

    Args:
        plan: A plan from `plan_osk_migration`.

    Returns:
        How many notes were written, and which were not.

    Raises:
        RoundTripFailed: If any note in the plan did not read back as its
            source. Nothing is written.
    """
    if plan.mismatched:
        raise RoundTripFailed(f"{len(plan.mismatched)} note(s) did not read back")
    written = 0
    taken: list[Path] = []
    unwritten: list[Path] = []
    damaged: list[Path] = []
    for conversion in plan.to_write:
        if conversion.converted is None:  # `writes` rules it out; for the checker
            continue
        try:
            create_note(conversion.target, conversion.converted)
        except NoteNameTaken:
            taken.append(conversion.target)
            continue
        except NoteWriteFailed:
            damaged.append(conversion.target)
            continue
        except OSError:
            unwritten.append(conversion.target)
            continue
        written += 1
    return OskOutcome(written, taken, unwritten, damaged)


def paths_overlap(first: Path, second: Path) -> bool:
    """Whether two folders are the same, or one is inside the other.

    Args:
        first: A folder.
        second: Another.

    Returns:
        True when writing into one could write into the other.
    """
    a, b = first.resolve(), second.resolve()
    return a == b or a in b.parents or b in a.parents


def describe(items: Iterable[str]) -> str:
    """Join a note's reasons for the report."""
    return "; ".join(items)
