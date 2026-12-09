"""The canonical shape of a Book Note.

One definition of what a Book Note looks like: which fields it carries and in
what order, and how its body is written. Both note creation and the one-time
migration render through here, so a note written today and a note migrated from
2019 come out the same. The drift this project spent a refactor undoing began
with two places disagreeing about a field name.

See ADR 0005, ADR 0009, ADR 0011 and ADR 0012.
"""

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Any

import yaml

from libris import icu_order

# `yaml.safe_load` builds its parser in Python. libyaml does the same work in C,
# and parsing frontmatter is the single largest component of a cold index build:
# measured over this Shelf's 3,063 notes, 10.67s with the Python loader against
# 1.57s with the C one (#94).
#
# The two are meant to implement the same YAML subset, and the usual places they
# diverge are date coercion and duplicate keys. Rather than assume, both loaders
# were run over every note on the real Shelf and compared structurally, types
# included: 3,063 notes, zero disagreements, with 3,055 `date_added`, 2,200
# `published_on` and 686 `date_finished` values coerced to `date` identically.
# (They are now built into text instead, by both loaders alike - ADR 0030.)
#
# CSafeLoader exists only when PyYAML was built against libyaml, which the
# dependency does not guarantee, so the Python loader remains the fallback.
_HAVE_LIBYAML = hasattr(yaml, "CSafeLoader")

# A date field is text (ADR 0030). PyYAML resolves an unquoted `2020-05-05` to a
# `datetime.date` and leaves a quoted one a string, so the type a field held
# depended on who wrote it: 3,055 `date_added` values were dates and 13 strings,
# and comparing the two either raised or quietly disagreed (#143).
# `published_on` settles it, since 759 of its values are a year or a month
# that no `date` can hold. Resolution is left alone - the value is still
# recognised as a timestamp - and only what it is built into changes.
_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"


def _timestamp_as_text(loader: yaml.BaseLoader, node: yaml.ScalarNode) -> str:
    return loader.construct_scalar(node)


class _FrontmatterLoader(yaml.SafeLoader):
    """SafeLoader, with timestamps read as the text that spells them."""


_FrontmatterLoader.add_constructor(_TIMESTAMP_TAG, _timestamp_as_text)

if _HAVE_LIBYAML:

    class _FrontmatterCLoader(yaml.CSafeLoader):
        """CSafeLoader, with timestamps read as the text that spells them."""

    _FrontmatterCLoader.add_constructor(_TIMESTAMP_TAG, _timestamp_as_text)


# A string YAML 1.2 would read as a number. PyYAML resolves by YAML 1.1, where
# `0786937521` is not a number - an octal cannot hold an 8 - so it writes the
# ISBN bare. Obsidian reads by 1.2, where it is the integer 786937521 and the
# leading zero is gone (#146). 35 ISBNs on the Shelf have that shape. The 1.1
# resolvers already protect everything else the 1.2 core schema would take:
# booleans, nulls, and every number both versions agree on.
_YAML12_NUMBER = re.compile(
    r"[-+]?[0-9]+"
    r"|0o[0-7]+|0x[0-9a-fA-F]+"
    r"|[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)"
)


class _FrontmatterDumper(yaml.Dumper):
    """The writing half of the loaders above, in the style Obsidian writes.

    PyYAML quotes any string that would read back as another type, so a date
    held as text went to disk as `'2020-05-05'` while the 3,055 notes Obsidian
    and earlier imports wrote say `2020-05-05`. Without the timestamp resolver
    the dumper no longer thinks the text needs protecting: an unquoted note
    round-trips byte for byte, and Libris's own stamps come out spelled the same
    way. A year alone stays quoted, because unquoted it would read as a number.

    The rest is Obsidian's style rather than PyYAML's (ADR 0031). Every write
    used to restyle the whole block - 2,969 of 3,083 notes changed when written
    back with nothing edited - so changing one rating was a 20-line diff, and
    the two tools could flip a note between their styles on every edit. Lists
    are indented under their key, an empty value is left blank rather than
    `null`, a string that needs quotes gets double ones, and a long title stays
    on its line.
    """

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        # PyYAML writes a list inside a mapping flush with its key. Obsidian
        # indents it, and so do 2,936 notes on the Shelf.
        super().increase_indent(flow, False)

    def choose_scalar_style(self) -> str:
        style = super().choose_scalar_style()
        # A double-quoted scalar can spell anything a single-quoted one can.
        return '"' if style == "'" else style


def _represent_none(dumper: yaml.Dumper, _value: None) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:null", "")


def _represent_str(dumper: yaml.Dumper, value: str) -> yaml.ScalarNode:
    if _YAML12_NUMBER.fullmatch(value):
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"')
    return dumper.represent_str(value)


_FrontmatterDumper.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != _TIMESTAMP_TAG]
    for first, resolvers in yaml.Dumper.yaml_implicit_resolvers.items()
}
_FrontmatterDumper.add_representer(type(None), _represent_none)
_FrontmatterDumper.add_representer(str, _represent_str)


def parse_frontmatter_yaml(text: str) -> Any:
    """Parse the YAML of a note's frontmatter block.

    Both branches name their loader outright rather than passing one chosen
    above. `yaml.load` with a loader it cannot see is how an unsafe one gets
    used by accident, and a reader - or a linter - should be able to tell which
    loader this is from the call itself. Both are Safe loaders, differing only
    in how a timestamp is built, which the linter cannot see through a subclass.

    Args:
        text: The YAML between the two `---` fences.

    Returns:
        Whatever the block holds. A Book Note's is a mapping, but a damaged note
        can hold anything YAML expresses, so callers check before using it.
        Dates are strings, spelled as the note spells them (ADR 0030).

    Raises:
        yaml.YAMLError: If the block cannot be parsed.
    """
    if _HAVE_LIBYAML:
        return yaml.load(text, Loader=_FrontmatterCLoader)  # noqa: S506
    return yaml.load(text, Loader=_FrontmatterLoader)  # noqa: S506


def dump_frontmatter_yaml(data: dict[str, Any]) -> str:
    """Render frontmatter as YAML, the way every writer of a Book Note does.

    Args:
        data: The frontmatter mapping, in the order its fields are to appear.

    Returns:
        The YAML for between the `---` fences, ending in a newline.
    """
    # `width` is PyYAML's line length, past which it folds a long title onto a
    # second line. Obsidian never folds, and 277 notes carry a longer title.
    return yaml.dump(
        data,
        Dumper=_FrontmatterDumper,
        sort_keys=False,
        allow_unicode=True,
        width=float("inf"),
    )


def load_book_frontmatter(text: str) -> Any:
    """Read a Book Note's frontmatter into its fields.

    The one door every Book Note's fields come in through (ADR 0028, ADR 0038).
    `parse_frontmatter_yaml` beneath it only parses YAML; what a Book Note's
    fields *mean* on disk - and, once the Shelf is in the OSK vault, how they
    are spelled there - is decided here and nowhere else. A test holds every
    other module to it.

    Args:
        text: The YAML between a Book Note's two `---` fences.

    Returns:
        Whatever the block holds. A Book Note's is a mapping, but a damaged note
        can hold anything YAML expresses, so callers check before using it.

    Raises:
        yaml.YAMLError: If the block cannot be parsed.
    """
    data = parse_frontmatter_yaml(text)
    if not isinstance(data, dict):
        return data
    return _from_disk(data)


# OSK's spelling of a Rating on disk (ADR 0038): stars are a display, a number
# is a value, so only the disk sees them. Index n is the Rating n + 1.
RATING_STARS = tuple("★" * n + "☆" * (5 - n) for n in range(1, 6))
# The tags that make a note an OSK book note. Always on disk, never inside
# Libris, where `tags` means only the reader's own.
TYPE_TAGS = ("zone/areas", "zone/areas/literature_notes", "type/book")
# The line ending of a note that has none of its own yet: one Libris creates, or
# one with no line in it. Obsidian writes "\n" on every platform, so a note
# created with anything else changes bytes, and content hash (ADR 0015), the
# first time it is saved there, with nothing the reader wrote in the change
# (#255). This replaces #100's "a new note gets the platform's": that was about
# not translating twice, and holds either way. A note that already has a line
# ending keeps it (`markdown.note_newline`) - rewriting is not creating.
NEW_NOTE_NEWLINE = "\n"
# OSK's linter sorts every list on save except the ones it is told to leave;
# authors is one, because its order says who wrote the book first.
_LISTS_KEPT_IN_ORDER = frozenset({"authors"})

# Where each character sits in ICU's order: its group, and which variant of
# the group it is. icu_order is read out of ICU, not recalled (see its header).
_ICU_RANK: dict[str, tuple[int, int]] = {
    char: (group, variant)
    for group, chars in enumerate(icu_order.GROUPS)
    for variant, char in enumerate(chars)
}
# ICU sorts a script icu_order does not list after the ones it does, and a
# symbol it does not list among the other symbols, before currency. Coarser than
# ICU, but it only decides between two such characters at the same place.
_ICU_UNLISTED_LETTER = len(icu_order.GROUPS)
_ICU_UNLISTED_SYMBOL = (
    min(
        rank[0]
        for char, rank in _ICU_RANK.items()
        if unicodedata.category(char) == "Sc"
    )
    - 1
)

# ICU's secondary weights, on one scale: an unaccented character's own weight
# is the lowest (0, or 1 for half of an expansion such as ß's "ss"), and every
# accent and variant sits above it, where ICU ranks it: é before è, whatever
# their code points, and ø as o with a stroke among them.
_ICU_ACCENT_FLOOR = 10_000
_ICU_MARK_WEIGHT: dict[str, int] = {
    mark: _ICU_ACCENT_FLOOR + 100 * (2 * index + 2)
    for index, mark in enumerate(icu_order.MARKS)
}
_ICU_UNLISTED_MARK = _ICU_ACCENT_FLOOR + 100 * (2 * len(icu_order.MARKS) + 2)


@dataclass
class _Element:
    """One collation element: what ICU weighs a character as, at each level."""

    primary: tuple[int, ...]
    secondary: list[int]
    tertiary: tuple[int, int, int]


def _icu_elements(char: str) -> list[_Element]:
    """The collation elements ICU reads one base character as.

    Args:
        char: A single character that is not a combining mark.

    Returns:
        One element per character ICU reads it as - two for ß, which it reads
        as "ss" and sorts just after it. The primary is where the character
        sorts; the secondary its own weight and, for a variant such as ø or
        ’, the variant's; the tertiary its case, lower first as ICU's English
        order puts it, then which variant it is, then whether it is half
        of an expansion ICU tells apart only there. Accents are added to the
        secondary by the caller.
    """
    lower = char.lower()
    if len(lower) != 1:  # İ lowercases to two characters; ICU sorts it as I
        lower = char
    case = 1 if char != lower else 0
    if lower in icu_order.EXPANSIONS:
        parts = _icu_elements_of(icu_order.EXPANSIONS[lower])
        accented = lower in icu_order.ACCENTED_EXPANSIONS
        for element in parts:
            if accented:  # ß differs from ss as an accent would
                element.secondary[0] = 1
            else:  # ǳ differs from dz only as case would
                element.tertiary = (case, element.tertiary[1], 1)
                continue
            element.tertiary = (case, element.tertiary[1], 0)
        return parts
    secondary = [0]
    variant = 0
    if lower in _ICU_RANK:
        group, variant = _ICU_RANK[lower]
        primary: tuple[int, ...] = (group,)
        if lower in icu_order.VARIANTS:
            secondary.append(_ICU_ACCENT_FLOOR + icu_order.VARIANTS[lower])
    elif lower.isdigit():
        primary = (_ICU_RANK[str(unicodedata.digit(lower, 0))][0],)
    elif lower.isspace():
        primary = (_ICU_RANK[" "][0],)
    elif unicodedata.category(lower).startswith("L"):
        primary = (_ICU_UNLISTED_LETTER, ord(lower))
    else:
        primary = (_ICU_UNLISTED_SYMBOL, 1 + ord(lower))
    return [_Element(primary, secondary, (case, variant, 0))]


def _icu_elements_of(text: str) -> list[_Element]:
    """The collation elements of a string, each accent on the letter before it.

    Args:
        text: The string, in any normal form: it is decomposed here.

    Returns:
        Its elements, in order.
    """
    elements: list[_Element] = []
    for char in unicodedata.normalize("NFD", text):
        if unicodedata.category(char).startswith("M"):
            weight = _ICU_MARK_WEIGHT.get(char, _ICU_UNLISTED_MARK)
            if not elements:  # an accent on nothing: weighed, with no primary
                elements.append(_Element((), [], (0, 0, 0)))
            elements[-1].secondary.append(weight)
            continue
        elements.extend(_icu_elements(char))
    return elements


def _icu_key(text: str) -> tuple[tuple[Any, ...], ...]:
    """A sort key that orders strings the way ICU's `localeCompare` does.

    All primary weights first, then secondary, then tertiary: ICU compares a
    whole string at one level before it looks at the next, and at each level
    as one run across the string - so `eá` sorts before `éa`. The text is
    decomposed first, so an accent counts as an accent on the letter before
    it however it was spelled: é as one character or as e and a combining
    acute. Checked against Node on 160,000 lists built to break it; the one
    order still missed is a digraph with a combining accent against the
    precomposed digraph (ǳ + caron against ǆ), which ICU tells apart by
    compatibility form.

    Args:
        text: The string to order.

    Returns:
        The key.
    """
    elements = _icu_elements_of(text)
    return (
        tuple(element.primary for element in elements if element.primary),
        tuple(weight for element in elements for weight in element.secondary),
        tuple(element.tertiary for element in elements),
    )


def _linter_list_key(item: str) -> tuple[Any, ...]:
    """The order OSK's linter sorts a list into (`sort-yaml-array-values`).

    It compares the lowercased items with `localeCompare`, and on a tie the
    items as written. Read from the linter's own source (ADR 0038, #244).

    Args:
        item: One list item, as the YAML spells it - quotes included, because
            the linter sorts the text it finds.

    Returns:
        The key.
    """
    return (_icu_key(item.lower()), _icu_key(item))


def _yaml_item_text(value: object) -> str:
    """A list item as the renderer will write it, which is what the linter sorts.

    Args:
        value: One list item.

    Returns:
        Its YAML text, quotes included when the dumper adds them.
    """
    dumped = dump_frontmatter_yaml({"k": [value]})
    return dumped.splitlines()[1][len("  - ") :]


# Fields that name a person, a series or a source, which a person may link to
# that thing's own note in Obsidian. Inside Libris each is a plain name: the
# loader unlinks them, and the renderer puts back every link whose name has
# not changed (ADR 0038, #245). `referred_by` is not in the ADR's list, but 4
# Shelf notes link it (`[[Reddit]]`), and it is the same kind of value.
LINKABLE_FIELDS = ("authors", "franchise", "referred_by")
_WHOLE_LINK = re.compile(r"\A\[\[([^\[\]]+)\]\]\Z")


def plain_name(value: str) -> str:
    """The name a wikilink stands for, or the value itself if it is not one.

    `[[Frank Herbert (Person)|Frank Herbert]]` is `Frank Herbert`, as Obsidian
    shows it; `[[Firefly]]` is `Firefly`. Only a value that is one link and
    nothing else is unlinked: `[[A]] and [[B]]` is left alone, since no one
    name is meant.

    Args:
        value: A field value as the note holds it.

    Returns:
        The plain name.
    """
    stripped = value.strip()
    match = _WHOLE_LINK.match(stripped)
    if match is None:
        return value
    target, _, shown = match.group(1).partition("|")
    return (shown or target).strip()


def name_key(value: str) -> str:
    """What makes two spellings of a name the same name.

    The plain name with its runs of whitespace collapsed, so that
    `[[Frank   Herbert]]` and `Frank Herbert` are one person. Every
    comparison of names goes through this: matching an author, and finding
    the link on disk that stands for a name (#257 review).

    Args:
        value: A name as written, possibly a wikilink.

    Returns:
        The name's identity.
    """
    return " ".join(plain_name(value).split())


def _map_names(value: object, change: Callable[[str], str]) -> object:
    """Apply `change` to every name in a linkable field's value.

    Args:
        value: A single name, a list of them, or anything else.
        change: What to do to one name.

    Returns:
        The value with each string in it changed; anything else unchanged.
    """
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [change(item) if isinstance(item, str) else item for item in value]
    return value


# Maps legacy/extraneous field names to their canonical counterparts.
FIELD_MIGRATIONS = {
    "Type Read": "consumed_via",
    "Rating out of 5": "rating",
    "Referred From": "referred_by",
    "Date Read": "date_finished",
    "Date Added": "date_added",
    "Status": "status",
    "Author": "authors",
    # Names this code wrote before ADR 0005 settled the canonical vocabulary.
    "author": "authors",
    "published_date": "published_on",
    "thumbnail": "cover",
}


def migrate_legacy_fields(data: dict[str, Any]) -> bool:
    """Move each legacy field's value to its canonical name, in place.

    A canonical field that already holds a value keeps it; otherwise the first
    legacy name holding one, in `FIELD_MIGRATIONS` order, supplies it. Every
    legacy name is removed either way. The one statement of that precedence:
    cleanup migrates by it, and the links kept on write are read by it, so a
    link under `Author` survives the move to `authors` (#257 review).

    Args:
        data: Frontmatter, as read.

    Returns:
        Whether any legacy name was found.
    """
    migrated = False
    for old_name, new_name in FIELD_MIGRATIONS.items():
        if old_name in data:
            if data.get(new_name) is None:
                data[new_name] = data[old_name]
            del data[old_name]
            migrated = True
    return migrated


def _links_on_disk(on_disk: Sequence[str]) -> dict[str, dict[str, str]]:
    """The links the note on disk holds, per field, by the name each stands for.

    Args:
        on_disk: The frontmatter text of each note being written over - one,
            or two for a merge. Text that does not parse holds no links.

    Returns:
        For each linkable field, a map from plain name to the link written for
        it, keyed by `name_key`. The first note's link wins where two link
        the same name.
    """
    links: dict[str, dict[str, str]] = {field: {} for field in LINKABLE_FIELDS}
    for text in on_disk:
        try:
            raw = parse_frontmatter_yaml(text)
        except yaml.YAMLError:
            continue
        if not isinstance(raw, dict):
            continue
        # A link written under a legacy name is the field's link once cleanup
        # has moved it, and only if cleanup would move that value.
        raw = dict(raw)
        migrate_legacy_fields(raw)
        for field in LINKABLE_FIELDS:
            values = raw.get(field)
            for value in values if isinstance(values, list) else [values]:
                if isinstance(value, str) and plain_name(value) != value:
                    links[field].setdefault(name_key(value), value)
    return links


def _aliases_on_disk(on_disk: Sequence[str]) -> list[str]:
    """The aliases the notes being written over hold.

    Args:
        on_disk: The frontmatter text of each note being written over.

    Returns:
        Each alias found, in order.
    """
    found: list[str] = []
    for text in on_disk:
        try:
            raw = parse_frontmatter_yaml(text)
        except yaml.YAMLError:
            continue
        aliases = raw.get("aliases") if isinstance(raw, dict) else None
        if isinstance(aliases, str):
            aliases = [aliases]
        if isinstance(aliases, list):
            found.extend(alias for alias in aliases if isinstance(alias, str))
    return found


def _keep_links_and_aliases(
    data: dict[str, Any], on_disk: Sequence[str]
) -> dict[str, Any]:
    """Put back the links a person made, and grow `aliases` (ADR 0038, #245).

    A name whose link is on disk is written as that link, so a link survives
    every write that leaves its name alone; a name that changed, or that
    Libris set on a new note, has no link to find and is written plain.

    `aliases` gains the title being written, and loses nothing - not even
    to a write that sets them outright, which only adds to what is on disk
    (#257 review) - so a link to an old title keeps resolving. Only the title being written is added. The migration writes
    every note, so every note's title is in `aliases` before it can change;
    adding the title found on disk as well kept a title an encoding repair
    had just fixed (#245).

    Args:
        data: The fields as Libris holds them.
        on_disk: The frontmatter text of each note being written over.

    Returns:
        A new mapping.
    """
    fields = dict(data)
    links = _links_on_disk(on_disk)
    for field in LINKABLE_FIELDS:
        if field in fields:
            # Reduced to the plain name first, so the only links written are
            # ones a person made: link syntax handed to Libris is not one.
            known = links[field]
            fields[field] = _map_names(
                fields[field],
                lambda name, known=known: known.get(name_key(name), plain_name(name)),
            )

    aliases = fields.get("aliases")
    if isinstance(aliases, str):
        aliases = [aliases]
    if aliases is None or isinstance(aliases, list):
        grown: list[Any] = []
        for alias in [
            *_aliases_on_disk(on_disk),
            *(aliases or []),
            fields.get("title"),
        ]:
            if isinstance(alias, str) and alias and alias not in grown:
                grown.append(alias)
        if grown:
            fields["aliases"] = grown
    return fields


def _from_disk(data: dict[str, Any]) -> dict[str, Any]:
    """Turn a Book Note's fields as OSK spells them into Libris's.

    Stars become a Rating; a value that is not one of the five spellings - an
    old note's `0`, or a number - is left as it is, for a write to refuse.
    The type tags are taken out.

    Args:
        data: The parsed frontmatter mapping.

    Returns:
        A new mapping, in the same key order.
    """
    fields = dict(data)
    rating = fields.get("rating")
    if isinstance(rating, str):
        if rating in RATING_STARS:
            fields["rating"] = RATING_STARS.index(rating) + 1
        elif not rating.strip():
            fields["rating"] = None
    if "tags" in fields:
        fields["tags"] = _readers_tags(fields["tags"])
    for field in LINKABLE_FIELDS:
        if field in fields:
            fields[field] = _map_names(fields[field], plain_name)
    return fields


def _tag_list(tags: str) -> list[str]:
    """The tags a scalar `tags` names, as Obsidian reads it.

    `tags: book, review` is two tags to Obsidian, and was to Libris before
    every note's tags became a list (#256 review): `--tags Sci-Fi,Classic`
    has always meant two.

    Args:
        tags: The scalar value.

    Returns:
        Each comma-separated tag, trimmed, empty ones dropped.
    """
    return [tag.strip() for tag in tags.split(",") if tag.strip()]


# A tag change, rather than a value for `tags` (#269). A write that set `tags`
# replaced them whole, and a Surface whose caller is a model cannot see what it
# would replace: 260 notes carry the reader's own `review`. So the tools name
# tags to add and tags to remove, applied against the note as the write reads
# it - which is also what lets a queued change travel as a delta, applied at
# sync rather than against the replica's older copy.
TAG_ADDITIONS = "add_tags"
TAG_REMOVALS = "remove_tags"
TAG_CHANGES = frozenset({TAG_ADDITIONS, TAG_REMOVALS})

# Obsidian's own rule for a tag: letters, digits, `_`, `-` and `/`, and not
# digits alone - `#1984` is not a tag to Obsidian, which is why the Shelf's
# integer `tags: [1]` entries show as nothing there.
_TAG = re.compile(r"[\w/-]+")


def read_tag_change(field: str, value: object) -> list[str]:
    """Read the tags a tag change names, or refuse them.

    A leading `#` is dropped, as a person writing a tag in prose includes it.

    Args:
        field: `add_tags` or `remove_tags`.
        value: The tags as given: a list of strings.

    Returns:
        The tags, trimmed, each once.

    Raises:
        InvalidFieldValue: If the value is not a list of tags, a tag is not one
            Obsidian would read as a tag, or it is one of OSK's type tags, which
            every note carries and no write changes. Digits alone are refused
            for an addition only: a removal has to be able to name the stray
            numeric tags a note may already hold.
    """
    if not isinstance(value, list):
        raise InvalidFieldValue(f"{field} takes a list of tags, not {value!r}.")
    tags: list[str] = []
    for item in value:
        tag = item.strip().removeprefix("#") if isinstance(item, str) else item
        if not isinstance(tag, str) or not _TAG.fullmatch(tag):
            raise InvalidFieldValue(
                f"Invalid tag in {field}: {item!r}. A tag is letters, digits, "
                "'_', '-' and '/', with no spaces."
            )
        if field == TAG_ADDITIONS and tag.isdigit():
            raise InvalidFieldValue(
                f"Invalid tag in {field}: {item!r}. Obsidian does not read digits "
                "alone as a tag."
            )
        if tag.casefold() in (t.casefold() for t in TYPE_TAGS):
            raise InvalidFieldValue(
                f"{tag!r} is one of OSK's type tags, which every Book Note carries "
                "and Libris writes itself."
            )
        if tag.casefold() not in (t.casefold() for t in tags):
            tags.append(tag)
    return tags


def read_tags(value: object) -> list[str]:
    """Read a note's `tags` into the reader's tags, as text.

    For reporting them. The loader has already taken out OSK's type tags; a
    numeric tag YAML read as a number is given back as the text it was.

    Args:
        value: The `tags` value as loaded.

    Returns:
        Each tag as text, blanks dropped. Anything that is not a list or a
        string names none.
    """
    value = _readers_tags(value)
    if not isinstance(value, list):
        return []
    return [
        str(tag).strip()
        for tag in value
        if isinstance(tag, (str, int))
        and not isinstance(tag, bool)
        and str(tag).strip()
    ]


def _tag_key(tag: object) -> str:
    """What a tag is compared by: trimmed, without a leading `#`, case folded.

    A note may hold `#review`, as `libris add --tags '#review'` writes it, and
    a change names it as `review`. Compared as written, the removal missed it
    and an addition wrote a second spelling beside it (#270 review).
    """
    return str(tag).strip().removeprefix("#").casefold()


def apply_tag_changes(
    current: object, add: Sequence[str] = (), remove: Sequence[str] = ()
) -> list[object] | None:
    """A note's tags with a tag change applied.

    Matched without regard to case, as Obsidian matches tags, without a
    leading `#`, and by text, so removing `1` takes out a tag YAML read as the
    number 1. Every tag the change
    does not name is kept as it was, in its place.

    Args:
        current: The note's `tags` as loaded, type tags already taken out.
        add: Tags to add, unless the note has them.
        remove: Tags to take out.

    Returns:
        The tags, or None when none are left.

    Raises:
        InvalidFieldValue: If the note's `tags` is neither a list nor a string,
            so there is no list to change.
    """
    tags = _readers_tags(current)
    if tags is None:
        tags = []
    if not isinstance(tags, list):
        raise InvalidFieldValue(
            f"The note's tags hold {tags!r}, which is not a list of tags, so they "
            "cannot be changed tag by tag. Fix them in Obsidian first."
        )
    removing = {_tag_key(tag) for tag in remove}
    kept = [tag for tag in tags if _tag_key(tag) not in removing]
    held = {_tag_key(tag) for tag in kept}
    kept.extend(tag for tag in add if _tag_key(tag) not in held)
    return kept or None


def _readers_tags(tags: object) -> object:
    """The reader's own tags, with OSK's type tags taken out.

    Args:
        tags: The `tags` value as the note holds it.

    Returns:
        A list without the type tags - a comma-separated string split into
        its tags first - None when nothing else was there, or the value
        unchanged when it is neither a list nor a string.
    """
    if isinstance(tags, str):
        tags = _tag_list(tags)
    if not isinstance(tags, list):
        return tags
    own = [tag for tag in tags if tag not in TYPE_TAGS]
    return own or None


def _to_disk(data: dict[str, Any]) -> dict[str, Any]:
    """Turn a Book Note's fields into OSK's spelling and order (ADR 0038).

    The Rating as stars, the type tags added, `created` filled from
    `date_added` when the note has none, every list but `authors` sorted, and
    every key in alphabetical order - the shape OSK's linter would leave, so it
    has nothing to change when the note is saved in Obsidian.

    Args:
        data: The fields as Libris holds them.

    Returns:
        A new mapping, ready to dump.
    """
    fields = dict(data)
    rating = fields.get("rating")
    if isinstance(rating, int) and not isinstance(rating, bool) and 1 <= rating <= 5:
        fields["rating"] = RATING_STARS[rating - 1]
    # Any other rating was on the note already: setting one is refused upstream
    # (`validate_field_value`). It is carried as found rather than refused here,
    # because refusing would block every unrelated write to the note - 266
    # Exocortex notes say `rating: 0` until `migrate osk` decides what it
    # meant (#247) - and dropping it would decide that in passing (#256 review).

    own = fields.get("tags")
    if isinstance(own, str):
        own = _tag_list(own)
    if own is None or isinstance(own, list):
        fields["tags"] = [*(own or []), *(t for t in TYPE_TAGS if t not in (own or []))]

    if fields.get("created") is None and fields.get("date_added") is not None:
        fields["created"] = fields["date_added"]

    for key, value in fields.items():
        if isinstance(value, list) and key not in _LISTS_KEPT_IN_ORDER:
            fields[key] = sorted(
                value, key=lambda item: _linter_list_key(_yaml_item_text(item))
            )
    # Keys as the linter's `yaml-key-sort` compares them: lowercased, then by
    # character code, with ties left in place (ADR 0038, #244).
    return dict(sorted(fields.items(), key=lambda pair: str(pair[0]).lower()))


def render_book_frontmatter(
    data: dict[str, Any], *, on_disk: str | Sequence[str] | None = None
) -> str:
    """Render a Book Note's fields as the YAML that sits between its fences.

    The one door every Book Note's fields go out through (ADR 0031, ADR 0038),
    and the counterpart of `load_book_frontmatter`. Written in OSK's shape.

    Args:
        data: The fields as Libris holds them. Their order does not matter:
            the keys are written alphabetically.
        on_disk: The frontmatter text of the note being written over, or
            of both notes in a merge: the links a person made in it are
            kept, and its title stays among the aliases. None for a new
            note.

    Returns:
        The YAML for between the `---` fences, ending in a newline.
    """
    if on_disk is None:
        on_disk = ()
    elif isinstance(on_disk, str):
        on_disk = (on_disk,)
    return dump_frontmatter_yaml(_to_disk(_keep_links_and_aliases(data, on_disk)))


def render_book_note(
    data: dict[str, Any], body: str, *, on_disk: str | Sequence[str] | None
) -> str:
    """Render a whole Book Note: its frontmatter block, then its body.

    The body is written as given, except that a blank line always follows the
    closing fence, as OSK's linter would add one (ADR 0038). A body carries its
    own leading newlines, and a writer that tidied them cost an indented code
    block its indent once already (#99), so nothing else is touched.

    Args:
        data: The frontmatter mapping, in the order its fields are to appear.
        body: Everything that follows the closing fence.
        on_disk: The frontmatter text of the note being written over (both
            notes', in a merge), or None for a new note. Required, not
            defaulted: a writer that forgot it would drop every link a
            person made, silently (#245).

    Returns:
        The note's full text.
    """
    if body and not body.startswith(("\n", "\r\n")):
        body = "\n" + body
    frontmatter = render_book_frontmatter(data, on_disk=on_disk).strip()
    return f"---\n{frontmatter}\n---\n{body}"


IDENTITY_FIELDS = ("libris_id", "title", "authors")
BIBLIOGRAPHIC_FIELDS = (
    "isbn",
    "pages",
    "published_on",
    "google_books_id",
    "cover",
    "categories",
    "franchise",
)
READING_FIELDS = (
    "status",
    "priority",
    "rating",
    "consumed_via",
    "tags",
    "referred_by",
)

# The values these fields may hold. Status and priority are OSK's, spelled as
# OSK spells them, since a person sets them in Obsidian as well (ADR 0038).
# `Not To Read` is gone, not aliased: the migration makes it Abandoned.
# `consumed_via` held eleven shapes across two types and joined them once
# ADR 0017 settled what it is.
STATUS_VALUES = (
    "To Read",
    "To Read Again",
    "Reading",
    "On Hold",
    "Read",
    "Abandoned",
    "Reference",
)
PRIORITY_VALUES = (
    "10 - Top",
    "20 - Very High",
    "30 - High",
    "40 - Medium",
    "50 - Low",
    "60 - Very Low",
    "99 - TBD",
)
# A book nobody has triaged yet. A value, not an absence: OSK sorts on it.
UNTRIAGED_PRIORITY = "99 - TBD"
CONSUMED_VIA_VALUES = ("Physical", "Ebook", "Audiobook")
FIELD_VOCABULARIES = {
    "status": STATUS_VALUES,
    "priority": PRIORITY_VALUES,
    "consumed_via": CONSUMED_VIA_VALUES,
}

# Fields that hold several values at once. Everything else is a scalar, so a
# list arriving for one of them is the wrong shape rather than a set of values
# to check one by one - `status: [Read]` must be refused, not accepted - and a
# merge unions these rather than reporting a conflict and keeping one side.
# Fields whose value belongs to the reader rather than to the edition. A merge
# stops only for these: an ISBN or a page count differs because two editions of
# one work differ, and the surviving note's will do, but two different ratings
# means the reader rated the same book twice and only they can say which stands
# (ADR 0018). Measured on the real Shelf: under the old rule, where every
# modelled field could conflict, 0 of 83 candidate pairs merged cleanly.
READER_FIELDS = frozenset(
    {
        "status",
        "priority",
        "rating",
        "referred_by",
        "date_started",
        "date_finished",
        "consumed_via",
        "tags",
    }
)

# `aliases` is Obsidian's, not modelled here, but it genuinely holds several
# values and a merge should combine them rather than keep one side's.
MULTI_VALUED_FIELDS = frozenset(
    {"authors", "categories", "tags", "consumed_via", "aliases"}
)
DATE_FIELDS = ("date_added", "date_started", "date_finished")
# The dates a person states rather than the Library recording them, and so the
# ones a write is checked for (#214).
READER_DATE_FIELDS = frozenset({"date_started", "date_finished"})

# The identities of Book Notes merged into this one (ADR 0014). Deliberately
# NOT part of MODELLED_FIELDS: it is absent on a note that has never absorbed
# another, which is all but a handful, and adding it to the canonical shape
# would write `superseded_ids: null` into every note in the Shelf to say
# nothing. Both `ensure_frontmatter_fields` and the migration preserve keys
# they do not model, so a note that carries it keeps it.
SUPERSEDED_IDS_FIELD = "superseded_ids"

# The identities of Book Notes a person has said are a different book from this
# one, so `libris duplicates` stops offering the pair (#142). Outside
# MODELLED_FIELDS for the same reason as `superseded_ids`: it is absent on all
# but the few notes someone has settled against another.
DISTINCT_FROM_FIELD = "distinct_from"

MODELLED_FIELDS = IDENTITY_FIELDS + BIBLIOGRAPHIC_FIELDS + READING_FIELDS + DATE_FIELDS

# Headings the linter mistook for a title, and the values that leaked from them.
LEAKED_HEADINGS = ("Notes", "Description")

_DESCRIPTION_HEADING = re.compile(r"^#{1,6}[ \t]*Description[ \t]*$", re.MULTILINE)
_CALLOUT_HEADING = re.compile(
    r"^>[ \t]*\[!abstract\]-?[ \t]*Description[ \t]*$", re.MULTILINE
)
# The heading over the reader's own writing, the role `## Notes` had before the
# Shelf took OSK's layout (ADR 0038). Named once, here, with the rest of it.
READER_SECTION = "Key ideas"
READER_HEADING = f"## {READER_SECTION}"
# The reader's section in the layout before ADR 0038, still on notes the
# migration has not reached.
_LEGACY_READER_SECTION = "Notes"

# OSK's Book Note body, below the H1 (ADR 0038). Libris owns the H1 and the
# description callout; every other section is the reader's once it exists.
DESCRIPTION_HEADING = "## Description"
_AUTHOR_LINE_PREFIX = "- Author(s):"
_EMPTY_LINK_LINE = "- Link:"
# A live query, evaluated when read. Never OSK's `QueryToSerialize` comment: the
# dataview-serializer plugin expands that by writing into the file, so every
# note would change whenever it ran and the Shelf would never settle (ADR 0015).
QUOTES_SECTION = (
    "## Quotes\n```dataview\nLIST FROM #type/quote AND [[]] SORT file.name ASC\n```"
)
_EMPTY_LIST_SECTIONS = ("## References\n-", "## Related\n-")

# The heading over the reader's section, and only that one: a `### Key ideas`
# or a later `## Notes` the reader wrote is theirs. The legacy heading is
# matched at any level, as the linter corrupted it to `# Notes` (ADR 0012).
_READER_WRAPPER = re.compile(rf"^##[ \t]*{READER_SECTION}[ \t]*(?:\n|\Z)", re.MULTILINE)
_LEGACY_READER_WRAPPER = re.compile(
    rf"^#{{1,6}}[ \t]*{_LEGACY_READER_SECTION}[ \t]*(?:\n|\Z)", re.MULTILINE
)
# The Author(s) line, and an empty Link line, that open OSK's layout below its
# H1. Only there: an Author(s) line the reader wrote further down is theirs.
_OPENING_METADATA = re.compile(
    r"\A[ \t\n]*- Author\(s\):[^\n]*(?:\n|\Z)(?:- Link:[ \t]*(?:\n|\Z))?(?:[ \t]*\n)*"
)
_BARE_DESCRIPTION_HEADING = re.compile(r"^##[ \t]+Description[ \t]*$", re.MULTILINE)
_FIRST_SECTION = re.compile(r"^##[ \t]+\S", re.MULTILINE)
# The parts of OSK's layout that hold nothing of the reader's: Libris writes
# them, or they are still empty. Each is taken with the blank lines after it.
# A section is scaffolding only when the scaffold is all it holds - up to the
# next heading at its own level or above, or the end - so a References list
# with an entry or a `### Articles` of its own, Quotes the reader added under
# the query, or a Link they filled in, are theirs and stay.
_SCAFFOLD = [
    re.compile(
        rf"^{re.escape(piece)}[ \t]*(?:\n[ \t]*)*(?:\n(?=#{{1,2}}[ \t])|\Z)",
        re.MULTILINE,
    )
    for piece in (DESCRIPTION_HEADING, QUOTES_SECTION)
]
# The empty References and Related lists, which OSK's layout writes last. Only
# there are they Libris's: an empty `## References` the reader wrote further
# up is theirs, and taking it instead reordered their writing (#258 review).
# An empty Related is Libris's at the very end; an empty References is when
# nothing follows it but the Related section, filled in or not, to the end.
_REFERENCES, _RELATED = _EMPTY_LIST_SECTIONS
_TRAILING_SCAFFOLD = [
    re.compile(rf"(?:\A|\n){re.escape(_RELATED)}[ \t]*\Z"),
    re.compile(
        rf"(?:\A|\n){re.escape(_REFERENCES)}[ \t]*(?:\n[ \t]*)*"
        rf"(?:\Z|\n(?={re.escape(_RELATED.splitlines()[0])}[ \t]*\n"
        r"(?:(?!#{1,2}[ \t])[^\n]*(?:\n|\Z))*\Z))"
    ),
]
_H1 = re.compile(r"^#[ \t]+(.+?)[ \t]*$", re.MULTILINE)
# The line that opens or closes a fenced code block: three or more backticks or
# tildes, indented at most three spaces.
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _fenced_lines(lines: list[str]) -> set[int]:
    """Which lines sit inside a fenced code block, its fences included.

    A heading or callout inside a reader's code example is text, not structure,
    and every search of a body for its layout must look past it.

    Args:
        lines: The body's lines.

    Returns:
        The indices of every line inside a fence. An unclosed fence runs to
        the end, as Markdown renders it.
    """
    fenced: set[int] = set()
    opening: str | None = None
    for index, line in enumerate(lines):
        match = _FENCE.match(line)
        if opening is None:
            if match:
                opening = match.group(1)
                fenced.add(index)
            continue
        fenced.add(index)
        if (
            match
            and match.group(1)[0] == opening[0]
            and len(match.group(1)) >= len(opening)
            and not line.strip().strip(opening[0])
        ):
            opening = None
    return fenced


def _search_outside_fences(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    """The first match of a pattern that does not start inside fenced code.

    Args:
        pattern: A MULTILINE pattern over the body.
        text: The body, or part of it.

    Returns:
        The match, or None when every match is inside a fence or there is none.
    """
    lines = text.splitlines(keepends=True)
    fenced = _fenced_lines([line.rstrip("\r\n") for line in lines])
    starts = []
    offset = 0
    for line in lines:
        starts.append(offset)
        offset += len(line)
    for match in pattern.finditer(text):
        line_index = sum(1 for start in starts if start <= match.start()) - 1
        if line_index not in fenced:
            return match
    return None


def _remove_outside_fences(pattern: re.Pattern[str], text: str, count: int = 0) -> str:
    """Remove matches of a pattern, leaving any inside fenced code alone.

    Args:
        pattern: A MULTILINE pattern over the body.
        text: The body, or part of it.
        count: The most matches to remove; 0 removes them all.

    Returns:
        The text without those matches.
    """
    removed = 0
    while count == 0 or removed < count:
        match = _search_outside_fences(pattern, text)
        if match is None or match.end() == match.start():
            break
        text = text[: match.start()] + text[match.end() :]
        removed += 1
    return text


def _remove_trailing_outside_fences(pattern: re.Pattern[str], text: str) -> str:
    """Remove a section that ends the text, unless it is inside fenced code.

    The counterpart of `_remove_outside_fences` for the layout's trailing
    lists, whose patterns run to the end: a reader's Markdown example that
    ends in an empty `## References` is their example, not the layout's
    (#258 review).

    Args:
        pattern: A pattern matching from a newline, or the start, to the end.
        text: The prose, its trailing whitespace already removed.

    Returns:
        The text without the match, or unchanged when it starts in a fence.
    """
    match = pattern.search(text)
    if match is None:
        return text
    heading = match.start() + (1 if text.startswith("\n", match.start()) else 0)
    lines = text.splitlines()
    if text.count("\n", 0, heading) in _fenced_lines(lines):
        return text
    return text[: match.start()] + "\n" + text[match.end() :]


# Any H1 at all, however it is spaced, which is what the title repair asks:
# whether the reader already has a top-level heading of their own.
_ANY_H1 = re.compile(r"^#\s+", re.MULTILINE)
# A description section from before descriptions moved into a callout (ADR 0009).
# It ends at the next `###` heading, which is how that layout wrote sections.
_LEGACY_DESCRIPTION_SECTION = re.compile(r"### Description\n.*?(?=\n###|\Z)", re.DOTALL)
# A section ends at the next heading or a thematic break. merge.py joins bodies
# with a "---" divider, and the reader's writing must not be swept into a blurb.
_SECTION_BREAK = re.compile(r"^(?:#{1,6}[ \t]+\S|-{3,}[ \t]*$)", re.MULTILINE)


class InvalidFieldValue(ValueError):
    """A Book Note field was given a value the Library does not define.

    Subclasses ValueError so callers that already guard against bad input keep
    working; the distinct type is what lets the CLI report it as a user error
    rather than a crash.
    """


# Templater, an Obsidian plugin, can run every `<% %>` command in a note the
# moment the note appears in the vault, whoever wrote it ("Trigger Templater on
# new file creation"). `<%* %>` is JavaScript with Node's `require`. A Book Note
# is written from a catalogue anyone can publish to, so text from it must never
# reach a note carrying the opener (#231).
TEMPLATE_OPENER = "<%"


class TemplateSyntaxInMetadata(ValueError):
    """A book's metadata carries template syntax, so no note is written from it.

    Subclasses ValueError, as InvalidFieldValue does, so every Surface reports
    it as a refusal and a queued add is rejected rather than retried.
    """


def carries_template_syntax(value: object) -> bool:
    """Whether a value, or any string nested anywhere in it, has the opener.

    Lists, tuples and mappings are searched all the way down, keys too: a
    reader's value arrives as JSON, and YAML writes a mapping's keys and
    values alike into the note (#259 review).

    Args:
        value: A field's value as a source gave it.

    Returns:
        True when the value would put `<%` into a note.
    """
    if isinstance(value, str):
        return TEMPLATE_OPENER in value
    if isinstance(value, (list, tuple)):
        return any(carries_template_syntax(item) for item in value)
    if isinstance(value, dict):
        return any(
            carries_template_syntax(key) or carries_template_syntax(item)
            for key, item in value.items()
        )
    return False


def escape_template_syntax(text: str) -> str:
    """Spell `<%` as `&lt;%` in text bound for a note's body.

    Obsidian renders the entity as `<`, so the reader sees the same text, and
    Templater does not see an opener. Frontmatter cannot do this: YAML does not
    decode entities, so a value there would change. There, a value with the
    opener is refused instead (`TemplateSyntaxInMetadata`).

    Args:
        text: Text from an external source.

    Returns:
        The text with every opener escaped.
    """
    return text.replace(TEMPLATE_OPENER, "&lt;%")


def validate_field_value(field: str, value: object) -> None:
    """Check a field value against the vocabulary the Library defines for it.

    Fields with no vocabulary, and values that are simply unset, always pass:
    absent is not the same as invalid, and 2,251 notes have no priority.

    Args:
        field: The frontmatter field being written.
        value: The value proposed for it.

    Raises:
        InvalidFieldValue: If the field has a vocabulary and the value is not
            in it, or if the value carries template syntax.
    """
    # Every value a reader hands a Surface passes here before it is written:
    # an add's overrides, a queued add's fields, an update. The frontmatter
    # cannot escape `<%`, so it is refused, as a catalogue value is (#231,
    # #253).
    if carries_template_syntax(value):
        raise InvalidFieldValue(
            f"The value given for {field.replace('_', ' ')} contains template syntax "
            "('<%'), which a note-taking plugin could run as code, so it was "
            "not written."
        )
    if field in READER_DATE_FIELDS and value is not None:
        _validate_reader_date(field, value)
        return
    if field == "rating" and value is not None:
        # 1 to 5, or unset. Zero is not a Rating: on the Shelf it meant
        # unrated, and OSK has no spelling for it (ADR 0038).
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
            raise InvalidFieldValue(
                f"Invalid rating: {value!r}. A rating is a whole number from 1 "
                "to 5, or unset."
            )
        return
    allowed = FIELD_VOCABULARIES.get(field)
    if allowed is None or value is None:
        return

    if isinstance(value, list):
        if field not in MULTI_VALUED_FIELDS:
            raise InvalidFieldValue(
                f"Invalid {field}: {value!r} is a list, but {field} holds a "
                f"single value. Valid values: {', '.join(allowed)}."
            )
        # A multi-valued field is checked entry by entry, so the message names
        # the value that is wrong rather than the whole list.
        proposed = list(value)
    else:
        proposed = [value]

    for item in proposed:
        if item not in allowed:
            raise InvalidFieldValue(
                f"Invalid {field}: {item!r}. Valid values: {', '.join(allowed)}."
            )


_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _validate_reader_date(field: str, value: object) -> None:
    """Refuse a reading date that is not a calendar day written YYYY-MM-DD.

    These two dates are the ones a person states, so they are the ones that
    arrive as prose: "last week", or "13/11/2026", which reads as two different
    days depending on who wrote it. Nothing checked them before #214, so either
    was written into the note as given. `date.fromisoformat` alone would also
    accept `20261113` and `2026-W46-5`, which no note on the Shelf is written
    in, hence the pattern as well.
    """
    # A datetime is a date to isinstance, but carries a time the field has no
    # place for.
    if isinstance(value, date) and not isinstance(value, datetime):
        return
    if isinstance(value, str) and _ISO_DAY.fullmatch(value):
        try:
            date.fromisoformat(value)  # 2026-02-30 matches the pattern
            return
        except ValueError:
            pass
    raise InvalidFieldValue(
        f"Invalid {field}: {value!r}. Give a calendar day as YYYY-MM-DD."
    )


def read_libris_ids(value: object) -> list[str]:
    """Read a list-of-identities value into the Libris IDs it means.

    For `superseded_ids` and `distinct_from` alike: both hold Libris IDs, and a
    second reader for the second field would be a second place for the
    bare-string trap below to be forgotten.

    Frontmatter arrives from YAML and may hold any shape. This vault writes
    list-shaped fields as bare strings often enough to matter - 1,341 notes do
    it with `consumed_via` - and a bare string here is especially dangerous, because
    iterating one yields characters that each look like an identity.

    Args:
        value: Whatever the frontmatter held.

    Returns:
        The identities, with blanks dropped. Anything that is neither a string
        nor a list names no identity at all.
    """
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def read_isbn(value: object) -> str | None:
    """Read an `isbn` value into the identifier it names.

    An ISBN is an identifier that happens to be spelled in digits, and the Shelf
    holds it in shapes that are the same identifier written differently. Measured
    across 3,063 notes:

        2,599  a plain 13-digit string
           45  a plain 10-digit string, leading zero intact because it is quoted
           31  a bare number, which YAML hands back as an int
           12  a 10-character string ending in the X check digit
           12  a string carrying hyphens, "978-1440629570"
            4  a string carrying an invisible character - a no-break space, or
               a LEFT-TO-RIGHT MARK left behind by a copy-paste

    Two of those defeat a comparison against a caller's string. `786937521 ==
    "786937521"` is False, so `find_existing` could not see those 31 notes at
    all and would have added a second note for a book already held (#105). The
    hyphens fail the same way: they are group separators and carry no
    information, so they are removed rather than compared.

    Deliberately does not validate. Four notes hold an Amazon ASIN and one has a
    stray character, and this is the wrong place to judge that - a value nobody
    can parse still has to compare equal to itself.

    Args:
        value: Whatever the frontmatter or a caller held.

    Returns:
        The identifier as text, or None when the note names none. `bool` is
        excluded because it is an `int` in Python and `isbn: true` names nothing.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        return None

    # Everything that is not a letter or a digit is presentation: the hyphens
    # that group an ISBN, and - on four notes of this Shelf - a no-break space
    # and three LEFT-TO-RIGHT MARKs, invisible characters a copy-paste from a
    # retailer's page left behind. Keeping only what carries the identity is one
    # rule rather than a list of characters to remember to add to.
    #
    # Upper-cased for the X check digit, which a note may hold either way.
    cleaned = "".join(char for char in text if char.isalnum()).upper()
    return cleaned or None


def is_isbn10(value: str) -> bool:
    """Check whether a ten-character identifier is a valid ISBN-10.

    Amazon reuses the ISBN-10 as the ASIN for print books but mints its own for
    Kindle editions, and the two are indistinguishable by shape. The checksum
    is what separates them, so callers can treat an ASIN as an ISBN only when
    it passes the ISBN-10 check digit.

    Args:
        value: The identifier to check.

    Returns:
        True if the value passes the ISBN-10 check digit.
    """
    digits = read_isbn(value)
    if digits is None or len(digits) != 10:
        return False

    total = 0
    for position, char in enumerate(digits):
        if char.isdigit():
            digit = int(char)
        elif char == "X" and position == 9:
            digit = 10
        else:
            return False
        total += digit * (10 - position)
    return total % 11 == 0


def read_consumed_via(value: object) -> list[str]:
    """Read a `consumed_via` value into the list of media it means (ADR 0017).

    The Shelf holds this field in two shapes, written by two different tools:
    Libris wrote a bare string, Obsidian's property editor writes a list. Both
    read the same way here, and case is repaired, because "audiobook" names a
    real medium and refusing it would only punish the reader for the help text
    Libris used to print.

    Args:
        value: Whatever the frontmatter or a caller held.

    Returns:
        The media named, title-cased and without blanks. Anything that is
        neither a string nor a list names no medium at all.
    """
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []

    media: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        name = item.strip().title()
        if name and name not in media:
            media.append(name)
    return media


def normalize_field_value(field: str, value: object) -> object:
    """Put a value into the shape the Library stores it in.

    Shape and case are repaired; meaning is not guessed at. A value that names
    nothing the Library defines is left alone for validation to refuse.

    Args:
        field: The frontmatter field being written.
        value: The value proposed for it.

    Returns:
        The normalized value, or the original for fields with no shape rule.
    """
    if field != "consumed_via":
        return value
    media = read_consumed_via(value)
    return media or None


def mint_libris_id(date_added: object) -> str:
    """Mint a Libris ID whose timestamp comes from when the book was added.

    ULIDs sort lexicographically by their timestamp, so deriving it from
    `date_added` makes the Library sort in the order it was acquired rather than
    the order the migration happened to visit it (ADR 0011).

    Args:
        date_added: The note's `date_added` value, as a date, a datetime, an
            ISO-8601 string, or anything unparseable.

    Returns:
        A 26-character ULID string.
    """
    # Imported here rather than at module scope. `ulid` costs ~167ms, 113ms of
    # which is the `importlib.metadata` it pulls in, and this module is imported
    # by everything that touches a note - so every command paid it so that the
    # few that mint an identity could (#106).
    from ulid import ULID

    moment: datetime | None = None
    if isinstance(date_added, datetime):
        moment = date_added
    elif isinstance(date_added, date):
        moment = datetime.combine(date_added, time.min)
    elif isinstance(date_added, str) and date_added.strip():
        try:
            moment = datetime.fromisoformat(date_added.strip())
        except ValueError:
            moment = None

    if moment is None:
        return str(ULID())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return str(ULID.from_datetime(moment))


def render_description_callout(description: str) -> str:
    """Render a description as a collapsed Obsidian callout (ADR 0009).

    Args:
        description: The description text, without any callout markup.

    Returns:
        The callout block, with every line prefixed.
    """
    lines = ["> [!abstract]- Description"]
    # Every writer of a description goes through here (#231).
    for line in escape_template_syntax(description).strip().splitlines():
        lines.append(f"> {line}" if line.strip() else ">")
    return "\n".join(lines)


def split_body(
    body: str, titles: tuple[str, ...] = (), *, legacy: bool = False
) -> tuple[str, str | None]:
    """Separate the reader's own prose from the description supplied by an API.

    The description is the content under its own heading, ending at the next
    heading rather than at the end of the note — some notes carry the description
    above `## Notes` rather than below it, and running to the end would sweep the
    reader's own writing into the blurb.

    Understands the shapes this vault holds: with and without an H1, description
    under a heading or already inside a callout, in either order, and OSK's
    layout (ADR 0038), whose Author(s) line, Quotes query and still-empty lists
    are Libris's scaffolding rather than prose. Headings the reader added stay
    with their content in the prose.

    Args:
        body: Everything after the closing frontmatter fence.
        titles: Headings that count as the note's own title heading and may be
            consumed. Any other leading H1 belongs to the reader and is kept.
        legacy: The body is in the layout before ADR 0038, as `migrate osk`
            knows it is. Then only the `## Notes` wrapper is the layout's:
            a `## Key ideas` or a References list the reader wrote under
            it is theirs, and is kept (#258 review).

    Returns:
        The reader's prose, and the description if the note carries one.
    """
    description: str | None = None
    remainder = body

    callout = _search_outside_fences(_CALLOUT_HEADING, body)
    heading = _search_outside_fences(_DESCRIPTION_HEADING, body)

    if callout is not None:
        after = body[callout.end() :]
        quoted, rest = _take_callout(after)
        description = quoted
        remainder = body[: callout.start()] + rest
    elif heading is not None:
        after = body[heading.end() :]
        section_break = _search_outside_fences(_SECTION_BREAK, after)
        end = section_break.start() if section_break else len(after)
        description = after[:end].strip()
        remainder = body[: heading.start()] + after[end:]

    prose = _strip_title_heading(remainder, titles)
    # The linter corrupted the old wrapper to an opening `# Notes`, which
    # `_strip_title_heading` has just taken. Then the wrapper is gone, and a
    # `## Notes` further down is the reader's (#258 review).
    wrapper_taken = _opens_with_leaked_wrapper(remainder, titles)
    if legacy:
        if not wrapper_taken:
            prose = _remove_outside_fences(_LEGACY_READER_WRAPPER, prose, count=1)
        return prose.strip(), (description or None)
    if _opens_with_title_heading(remainder, titles):
        prose = _OPENING_METADATA.sub("", prose, count=1)
    for scaffold in _SCAFFOLD:
        prose = _remove_outside_fences(scaffold, prose, count=1)
    for scaffold in _TRAILING_SCAFFOLD:
        prose = _remove_trailing_outside_fences(scaffold, prose.rstrip())
    if _search_outside_fences(_READER_WRAPPER, prose) is not None:
        prose = _remove_outside_fences(_READER_WRAPPER, prose, count=1)
    elif not wrapper_taken:
        prose = _remove_outside_fences(_LEGACY_READER_WRAPPER, prose, count=1)
    return prose.strip(), (description or None)


def has_legacy_layout(body: str, titles: tuple[str, ...] = ()) -> bool:
    """Whether a body is in the layout before ADR 0038.

    Told by which wrapper over the reader's section comes first. In the old
    layout `## Notes` opens it, and a `## Key ideas` under it is the reader's;
    in OSK's, `## Key ideas` opens it, and a `## Notes` under it is the
    reader's (#258 review). The note's title heading is never a wrapper, so
    a book titled *Notes* is not mistaken for the old layout.

    Args:
        body: Everything after the closing frontmatter fence.
        titles: Headings that count as the note's own title heading.

    Returns:
        True when a `## Notes` wrapper comes before any `## Key ideas` one.
    """
    leading = body.lstrip("\n")
    title = _H1.match(leading)
    if title is not None and title.group(1).strip() in titles:
        body = leading[title.end() :]
    legacy = _search_outside_fences(_LEGACY_READER_WRAPPER, body)
    if legacy is None:
        return False
    current = _search_outside_fences(_READER_WRAPPER, body)
    return current is None or legacy.start() < current.start()


def _opens_with_leaked_wrapper(text: str, titles: tuple[str, ...]) -> bool:
    """Whether a body opens with the old wrapper the linter made an H1.

    Only when `# Notes` is not the title itself: a book titled *Notes* opens
    with its title, and its wrapper is still to come.

    Args:
        text: The note content with any description already removed.
        titles: Headings that count as the note's own title heading.

    Returns:
        True when the first line is `# Notes` and Notes is not the title.
    """
    match = _H1.match(text.lstrip("\n"))
    if match is None:
        return False
    heading = match.group(1).strip()
    return heading == _LEGACY_READER_SECTION and heading not in titles


def _opens_with_title_heading(text: str, titles: tuple[str, ...]) -> bool:
    """Whether a body opens with its title as H1, as OSK's layout does.

    Only then is an Author(s) line straight below it Libris's. A heading the
    linter leaked (`# Notes`) opens a note in the old layout, where every
    Author(s) line is the reader's.

    Args:
        text: The note content with any description already removed.
        titles: Headings that count as the note's own title heading.

    Returns:
        True when the first line is an H1 naming the title.
    """
    match = _H1.match(text.lstrip("\n"))
    return match is not None and match.group(1).strip() in titles


def _strip_title_heading(text: str, titles: tuple[str, ...]) -> str:
    """Remove a leading H1 only when it is the note's title heading.

    A note may open with a heading the reader wrote - a contents list, or
    "Notes from GetAbstract" - and removing it would destroy their writing. Only
    a first-line H1 naming the title, or one of the headings the linter leaked
    into the title, is the migration's to consume.

    Args:
        text: The note content with any description already removed.
        titles: Headings that count as the note's own title heading.

    Returns:
        The text, with the title heading removed if it was there.
    """
    leading = text.lstrip("\n")
    match = _H1.match(leading)
    if match is None:
        return text

    heading = match.group(1).strip()
    if heading in LEAKED_HEADINGS or heading in titles:
        return leading[match.end() :]
    return text


def _take_callout(text: str) -> tuple[str, str]:
    """Take the quoted lines of a callout, returning its content and what follows.

    Args:
        text: The note content immediately after a callout's heading line.

    Returns:
        The callout's text with its quote markers stripped, and the remainder of
        the note.
    """
    quoted: list[str] = []
    lines = text.splitlines(keepends=True)
    consumed = 0
    for line in lines:
        stripped = line.rstrip("\n")
        if stripped.startswith(">"):
            quoted.append(stripped[2:] if stripped.startswith("> ") else stripped[1:])
            consumed += 1
        elif not stripped.strip() and not quoted:
            consumed += 1
        else:
            break
    return "\n".join(quoted).strip(), "".join(lines[consumed:])


def render_body(
    title: str,
    prose: str,
    description: str | None,
    authors: Sequence[str] = (),
) -> str:
    """Render a Book Note body in OSK's layout (ADR 0038).

    The title, who wrote it, the blurb, a live query for the book's quotes, the
    reader's Key ideas, and empty References and Related lists for them to fill.

    Args:
        title: The book's title, which becomes the H1 the linter reads for an
            alias (ADR 0012). The title, never the filename.
        prose: Whatever the reader wrote, which goes under Key ideas.
        description: The description from an external source, if any.
        authors: The book's authors, for the Author(s) line.

    Returns:
        The body, ending in a single newline.
    """
    names = ", ".join(escape_template_syntax(a) for a in authors if a)
    author_line = f"{_AUTHOR_LINE_PREFIX} {names}" if names else _AUTHOR_LINE_PREFIX
    description_section = DESCRIPTION_HEADING
    if description:
        description_section += "\n" + render_description_callout(description)
    reader_section = READER_HEADING + (f"\n{prose}" if prose else "")
    sections = [
        # Escaped as the authors are: a title can come from an override as
        # well as the catalogue (#231).
        title_heading(escape_template_syntax(title)),
        f"{author_line}\n{_EMPTY_LINK_LINE}",
        description_section,
        QUOTES_SECTION,
        reader_section,
        *_EMPTY_LIST_SECTIONS,
    ]
    return "\n\n".join(sections) + "\n"


def add_description_callout(body: str, description: str) -> str | None:
    """Put a description callout into a note that has none.

    Changes nothing else in the body. The callout goes under the note's
    `## Description` heading; a note without one gets the heading and callout
    before its first section, or at the end when it has no sections.

    Args:
        body: Everything after the closing frontmatter fence.
        description: The description to add.

    Returns:
        The body with the callout added, or None when it already has one or
        there is no description.
    """
    if not description.strip() or has_description_callout(body):
        return None
    callout = render_description_callout(description)

    heading = _search_outside_fences(_BARE_DESCRIPTION_HEADING, body)
    if heading is not None:
        rest = body[heading.end() :]
        # Writing already under the heading is kept apart from the callout by
        # a blank line, or the two would read as one callout. An empty section
        # keeps its own spacing.
        held = rest.startswith("\n") and rest[1:2] not in ("", "\n")
        separator = "\n" if held else ""
        return f"{body[: heading.end()]}\n{callout}{separator}{rest}"

    section = _search_outside_fences(_FIRST_SECTION, body)
    if section is not None:
        start = section.start()
        return f"{body[:start]}{DESCRIPTION_HEADING}\n{callout}\n\n{body[start:]}"

    return f"{body.rstrip()}\n\n{DESCRIPTION_HEADING}\n{callout}\n"


def title_heading(title: str) -> str:
    """The heading a Book Note's body opens with.

    Args:
        title: The book's title.

    Returns:
        The title written as an H1, which the linter reads (ADR 0012).
    """
    return f"# {title}"


def add_missing_title_heading(body: str, title: object) -> str | None:
    """Put the title heading above a body that opens with the layout's own start.

    A note whose body starts where the layout does below its H1 - the Author(s)
    line, or the reader's section in the layout before ADR 0038 - with no H1
    anywhere lost its title heading somewhere, and the linter reads the first
    heading as the title (ADR 0012). A body that already has an H1 is left
    alone, because that heading may be the reader's own.

    Args:
        body: Everything after the closing frontmatter fence.
        title: The note's `title` field, whatever it holds.

    Returns:
        The repaired body, or None when there is nothing to repair. The repair
        composes the body afresh, so blank lines that opened it go rather than
        sitting between the heading and what it introduces.
    """
    stripped = body.lstrip()
    if (
        isinstance(title, str)
        and title
        and stripped.startswith((_AUTHOR_LINE_PREFIX, f"## {_LEGACY_READER_SECTION}"))
        and _search_outside_fences(_ANY_H1, stripped) is None
    ):
        return f"\n{title_heading(title)}\n\n{stripped}"
    return None


def merge_bodies(primary_body: str, secondary_body: str) -> str:
    """Combine the bodies of two Book Notes being merged into one.

    The reader's writing from both survives. A description section in the layout
    from before ADR 0009 is dropped from each, since it came from an API and not
    from the reader.

    Args:
        primary_body: The body of the note that survives the merge.
        secondary_body: The body of the note merged away.

    Returns:
        The combined body, with the secondary's writing below a marker.
    """
    primary = _remove_outside_fences(_LEGACY_DESCRIPTION_SECTION, primary_body).strip()
    secondary = _remove_outside_fences(
        _LEGACY_DESCRIPTION_SECTION, secondary_body
    ).strip()

    if primary and secondary:
        merged = f"{primary}\n\n---\n\n**Merged from duplicate entry:**\n\n{secondary}"
    elif secondary:
        merged = secondary
    else:
        merged = primary

    return merged.strip()


def has_title_heading(body: str) -> bool:
    """Whether a note body already opens with a heading.

    Args:
        body: Everything after the closing frontmatter fence.

    Returns:
        True when an H1 is present anywhere in the body.
    """
    return _search_outside_fences(_H1, body) is not None


def has_description_callout(body: str) -> bool:
    """Whether a note's description already sits in a collapsed callout.

    Args:
        body: Everything after the closing frontmatter fence.

    Returns:
        True when the callout is present.
    """
    return _search_outside_fences(_CALLOUT_HEADING, body) is not None


def description_callout_lines(body: str) -> set[int]:
    """Where a note's description callout sits, as line positions in the body.

    Positions rather than text: a reader's own quotation can say exactly what a
    line of the description says, and only the callout's copy came from the API
    (#129 third review). Read the way `split_body` reads a callout - blank lines
    may separate the heading from its first quoted line, and the callout ends at
    the first line after that which is not quoted.

    Args:
        body: Everything after the closing frontmatter fence.

    Returns:
        The indices, in `body.splitlines()`, of the callout's quoted lines - its
        heading excluded. Empty when the note carries no description callout.
    """
    lines = body.splitlines()
    fenced = _fenced_lines(lines)
    for heading_index, line in enumerate(lines):
        if heading_index not in fenced and _CALLOUT_HEADING.match(line):
            break
    else:
        return set()

    inside: set[int] = set()
    for index in range(heading_index + 1, len(lines)):
        line = lines[index]
        if line.startswith(">"):
            inside.add(index)
        elif not line.strip() and not inside:
            continue
        else:
            break
    return inside
