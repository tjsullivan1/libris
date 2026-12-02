"""One-time migration of the Shelf to the canonical Book Note shape.

Mints a Libris ID into every note, adds the fields promoted to first class,
regroups frontmatter, restructures the body, and repairs four flavours of damage
left by Obsidian Linter reading headings it should not have.

Frontmatter is manipulated as text blocks rather than round-tripped through YAML,
so a value that did not change renders exactly as it did before. The diff a
reader reviews then shows only what the migration actually decided to do.

See ADR 0001, ADR 0005, ADR 0009, ADR 0011 and ADR 0012.
"""

import difflib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .markdown import (
    BookNote,
    NoteChanged,
    NoteWriteFailed,
    list_books,
    read_note_with_fingerprint,
    rewrite_note,
    split_frontmatter,
)
from .note_format import (
    CONSUMED_VIA_VALUES,
    LEAKED_HEADINGS,
    MODELLED_FIELDS,
    dump_frontmatter_yaml,
    has_description_callout,
    has_title_heading,
    is_isbn10,
    mint_libris_id,
    parse_frontmatter_yaml,
    read_consumed_via,
    read_isbn,
    render_body,
    split_body,
)

_KEY_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_ \-]*):")


@dataclass
class NoteMigration:
    """What the migration would do to one Book Note."""

    path: Path
    original: str
    migrated: str
    changes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # The note this plan was worked out from, so applying it can refuse a note
    # edited since. The migration plans every note, prints the diffs and waits
    # for confirmation, so that gap is minutes long (#132).
    fingerprint: str | None = None

    @property
    def changed(self) -> bool:
        """Whether anything about the note would actually be rewritten."""
        return self.original != self.migrated

    def diff(self) -> str:
        """A unified diff of the rewrite, for review before anything is written."""
        return "".join(
            difflib.unified_diff(
                self.original.splitlines(keepends=True),
                self.migrated.splitlines(keepends=True),
                fromfile=f"a/{self.path.name}",
                tofile=f"b/{self.path.name}",
            )
        )


def split_frontmatter_blocks(frontmatter_text: str) -> list[tuple[str, str]]:
    """Split raw frontmatter into (key, raw lines) pairs.

    Continuation lines — the indented items of a sequence, or a wrapped scalar —
    stay attached to the key above them, so a block can be moved without
    disturbing how its value is written.

    Args:
        frontmatter_text: The text between the two `---` fences.

    Returns:
        One pair per key, in the order they appear.
    """
    blocks: list[tuple[str, str]] = []
    key: str | None = None
    lines: list[str] = []

    for line in frontmatter_text.splitlines():
        match = _KEY_LINE.match(line)
        if match:
            if key is not None:
                blocks.append((key, "\n".join(lines)))
            key = match.group(1)
            lines = [line]
        elif key is not None:
            lines.append(line)

    if key is not None:
        blocks.append((key, "\n".join(lines)))
    return blocks


def reorder_frontmatter(blocks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Group frontmatter blocks into identity, bibliographic, reading state, dates.

    Modelled fields the note lacks are added empty. Anything Libris does not
    model — fields a plugin added — keeps its relative order and follows the rest,
    unrewritten (ADR 0005).

    Args:
        blocks: Pairs from `split_frontmatter_blocks`.

    Returns:
        The same blocks, reordered, plus any modelled field that was missing.
    """
    by_key = dict(blocks)
    ordered = [(key, by_key.get(key, f"{key}:")) for key in MODELLED_FIELDS]
    ordered.extend((key, raw) for key, raw in blocks if key not in MODELLED_FIELDS)
    return ordered


def _render_scalar(key: str, value: str) -> str:
    """Render a scalar frontmatter line in the style the vault already uses.

    Args:
        key: The frontmatter key.
        value: The value to write.

    Returns:
        A single `key: value` line, quoted only when YAML requires it.
    """
    # Through the one writer rather than a quoting rule of its own. The rule
    # this replaced missed a title spelled in digits, and wrote `title: 1776`,
    # which every reader reads back as a number (#146).
    return dump_frontmatter_yaml({key: value}).rstrip("\n")


def recover_title(note: BookNote) -> tuple[str | None, str | None]:
    """Recover a title Obsidian Linter overwrote or polluted with the author.

    Two flavours of the same damage. Where there was no H1 the linter took the
    `## Notes` heading as the title; where `yaml-title` ran with `mode: filename`
    it wrote `Title - Author`, putting the author inside the title (ADR 0012).

    Args:
        note: The Book Note to inspect.

    Returns:
        The repaired title and a description of what was repaired, or
        (None, None) when the title needs no repair.
    """
    title = note.title
    author = note.first_author
    stem = note.path.stem

    if title in LEAKED_HEADINGS:
        recovered = stem
        if author and stem.endswith(f" - {author}"):
            recovered = stem[: -len(f" - {author}")]
        return recovered, f'title was "{title}"; recovered from filename'

    if title and author and title.endswith(f" - {author}"):
        return title[: -len(f" - {author}")].rstrip(), "removed author from title"

    return None, None


def leaked_alias_keys(blocks: list[tuple[str, str]]) -> list[str]:
    """Find alias blocks whose every value came from a misread heading.

    A block is only reported when all of its values leaked, so an alias the
    reader added by hand is never discarded.

    Args:
        blocks: Pairs from `split_frontmatter_blocks`.

    Returns:
        The keys of blocks safe to drop.
    """
    leaked: list[str] = []
    for key, raw in blocks:
        if key not in ("aliases", "linter-yaml-title-alias"):
            continue
        values = [
            part.strip().strip("-").strip().strip("\"'")
            for part in raw.split(":", 1)[1].splitlines()
        ]
        values = [v for v in values if v]
        if values and all(v in LEAKED_HEADINGS for v in values):
            leaked.append(key)
    return leaked


def plan_note_migration(path: Path) -> NoteMigration:
    """Work out what the migration would do to one Book Note, without writing.

    Args:
        path: The Book Note to plan for.

    Returns:
        The planned rewrite, the changes it represents, and anything about the
        note that wants a human eye before it is written.
    """
    original, fingerprint = read_note_with_fingerprint(path)
    split = split_frontmatter(original)
    if split is None:
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=["no parseable frontmatter; skipped"],
        )

    # This path recomposes the body rather than carrying it across - the
    # composition below supplies its own blank line after the fence - so the
    # leading newlines go here. `lstrip("\n")` rather than `lstrip()`, which
    # would take an indented first line's indentation with them (#99).
    frontmatter_text, body = split[0], split[1].lstrip("\n")
    # Parsed from the text already read, rather than by reading the file again.
    # A second read can land on a newer note, and the plan then paired this body
    # and this fingerprint with that note's frontmatter - a diff describing a
    # version that never existed, and a write refused later for a fingerprint
    # that was never going to match (#133 review).
    try:
        parsed = parse_frontmatter_yaml(frontmatter_text)
    except yaml.YAMLError:
        parsed = None
    note = BookNote(path=path, frontmatter=parsed) if isinstance(parsed, dict) else None
    if note is None:
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=["frontmatter is not a mapping; skipped"],
        )

    changes: list[str] = []
    warnings: list[str] = []
    blocks = split_frontmatter_blocks(frontmatter_text)

    repaired_title, repair_note = recover_title(note)
    title = repaired_title or note.title
    if repaired_title is not None:
        blocks = [
            (key, _render_scalar("title", repaired_title) if key == "title" else raw)
            for key, raw in blocks
        ]
        changes.append(repair_note)

    for key in leaked_alias_keys(blocks):
        blocks = [(k, raw) for k, raw in blocks if k != key]
        changes.append(f"dropped leaked {key}")

    if note.libris_id is None:
        blocks.append(
            (
                "libris_id",
                _render_scalar(
                    "libris_id", mint_libris_id(note.frontmatter.get("date_added"))
                ),
            )
        )
        changes.append("minted libris_id")

    existing_keys = {key for key, _ in blocks}
    for key in MODELLED_FIELDS:
        if key not in existing_keys:
            changes.append(f"added {key}")

    ordered = reorder_frontmatter(blocks)
    if [k for k, _ in ordered] != [k for k, _ in blocks]:
        changes.append("regrouped frontmatter")

    candidate_titles = tuple(value for value in (note.title, repaired_title) if value)
    prose, description = split_body(body, candidate_titles)
    if title is None:
        warnings.append("no title; body left alone")
        new_body = body
    else:
        new_body = render_body(title, prose, description, note.authors)
        if not has_title_heading(body):
            changes.append("added H1")
        if description and not has_description_callout(body):
            changes.append("description moved into a callout")

    if description and re.search(r"^#{1,6}\s", description, re.MULTILINE):
        warnings.append("heading found inside the description; check the split")

    migrated = "---\n" + "\n".join(raw for _, raw in ordered) + "\n---\n\n" + new_body
    return NoteMigration(
        path=path,
        original=original,
        migrated=migrated,
        changes=changes,
        warnings=warnings,
        fingerprint=fingerprint,
    )


def _planned(plan: Callable[[Path], NoteMigration], path: Path) -> NoteMigration:
    """Plan one note, or a plan that leaves it alone when it cannot be read.

    Every planner reads the whole Shelf, and read each note unguarded: one note
    moved, locked or denied ended the run before a single diff was shown (#167).
    Such a note is planned as unchanged and flagged, so it is named among the
    notes that need a look and nothing is written to it.

    Args:
        plan: The planner for one note.
        path: The note to plan.

    Returns:
        The plan, or an unchanged one carrying a warning saying why.
    """
    try:
        return plan(path)
    except FileNotFoundError:
        warning = "moved or removed while planning; skipped"
    except OSError as exc:
        warning = f"could not be read ({exc.strerror or exc}); skipped"
    return NoteMigration(path=path, original="", migrated="", warnings=[warning])


def plan_migration(vault_path: Path) -> list[NoteMigration]:
    """Plan the migration for every Book Note on the Shelf.

    Args:
        vault_path: The Shelf to migrate.

    Returns:
        One plan per note, including notes that need no change.
    """
    return [_planned(plan_note_migration, path) for path in list_books(vault_path)]


def _render_formats(formats: list[str]) -> str:
    """Render a format value the way the vault already writes lists."""
    if not formats:
        return "format:"
    # Two-space indent, which is how every list in this vault is already
    # written - anything else rewrites 873 notes to say the same thing.
    lines = ["format:"]
    lines.extend(f"  - {name}" for name in formats)
    return "\n".join(lines)


def plan_note_format_migration(path: Path) -> NoteMigration:
    """Plan the format rewrite for one Book Note (ADR 0017).

    Touches `format` and nothing else. Running the whole `cleanup` pass would
    also restandardise titles - measured at 41 notes on this Shelf, seven of
    them lowercasing a word that should not be - and a format migration is no
    place to decide that.

    Args:
        path: The Book Note to plan.

    Returns:
        The plan, unchanged when the note's format is already canonical.
    """
    # Read through universal newlines and write plain ones, exactly as
    # plan_note_migration does. The Shelf is stored CRLF, and the platform adds
    # that back on write - emitting it here too produced \r\r\n on 1,345 notes.
    original, fingerprint = read_note_with_fingerprint(path)

    split = split_frontmatter(original)
    if split is None:
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=["no parseable frontmatter"],
        )

    # Carried across rather than recomposed: this migration changes one field and
    # must leave the body identical, so `migrated == original` still holds for a
    # note whose format needs nothing.
    frontmatter_text, body = split

    # Parsed before anything else: one unparseable note must not abort a
    # 3,136-note run, so it is reported and left alone, the same way
    # plan_note_migration treats a note it cannot read.
    try:
        current = parse_frontmatter_yaml(frontmatter_text)
    except yaml.YAMLError as exc:
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=[f"frontmatter is not valid YAML: {type(exc).__name__}"],
        )
    if not isinstance(current, dict):
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=["frontmatter is not a mapping"],
        )

    blocks = split_frontmatter_blocks(frontmatter_text)
    if "format" not in current or not any(key == "format" for key, _ in blocks):
        # Nothing to migrate, or the key exists only in a shape this cannot
        # rewrite safely.
        return NoteMigration(path=path, original=original, migrated=original)

    formats = read_consumed_via(current.get("format"))

    unknown = [name for name in formats if name not in CONSUMED_VIA_VALUES]
    if unknown:
        # Guessing what an unknown format meant is exactly the silent wrongness
        # ADR 0003 refuses, so it is reported and left alone.
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=[f"format not in the vocabulary: {', '.join(unknown)}"],
        )

    rendered = _render_formats(formats)
    rebuilt = [(key, rendered if key == "format" else raw) for key, raw in blocks]
    new_frontmatter = "\n".join(raw for _, raw in rebuilt)
    migrated = f"---\n{new_frontmatter}\n---\n{body}"

    changes = ["format"] if migrated != original else []
    return NoteMigration(
        path=path,
        original=original,
        migrated=migrated,
        changes=changes,
        fingerprint=fingerprint,
    )


def plan_format_migration(vault_path: Path) -> list[NoteMigration]:
    """Plan the format rewrite for every Book Note on the Shelf.

    Args:
        vault_path: The Shelf to migrate.

    Returns:
        One plan per note, including notes that need no change.
    """
    return [
        _planned(plan_note_format_migration, path) for path in list_books(vault_path)
    ]


def _render_isbn(value: str) -> str:
    """Render an isbn line the way the Shelf already writes them.

    Double-quoted, which 2,569 of the 2,704 notes carrying an ISBN already use,
    and which states outright that the value is text. A restored ISBN begins
    with the zero that went missing, and while both YAML loaders happen to read
    a leading-zero digit string as a string today, relying on a resolver rule
    about octal is how the field became a number in the first place.
    """
    return f'isbn: "{value}"'


def plan_note_isbn_migration(path: Path) -> NoteMigration:
    """Plan the ISBN repair for one Book Note (#116).

    Touches `isbn` and nothing else, for the same reason the format migration
    does: a repair that also restandardises titles is not a repair anyone asked
    for.

    Restores the leading zero on a nine-character ISBN, and only when the
    ISBN-10 check digit agrees that the result is a real ISBN. Measured across
    the Shelf, all 27 such notes pass that check - but it is verified per note
    rather than assumed, because a value that fails is a value nobody has
    explained yet.

    Anything else that is not a well-formed ISBN is reported and left alone
    (ADR 0003): four notes hold an Amazon ASIN in this field, one has a stray
    trailing character, and one is seven digits and matches nothing.

    Args:
        path: The Book Note to plan.

    Returns:
        The plan, unchanged when the note's ISBN needs nothing or cannot be
        repaired without guessing.
    """
    original, fingerprint = read_note_with_fingerprint(path)

    split = split_frontmatter(original)
    if split is None:
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=["no parseable frontmatter"],
        )

    # Carried across rather than recomposed, so `migrated == original` holds for
    # every note whose ISBN needs nothing - which is all but 27 of them.
    frontmatter_text, body = split

    try:
        current = parse_frontmatter_yaml(frontmatter_text)
    except yaml.YAMLError as exc:
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=[f"frontmatter is not valid YAML: {type(exc).__name__}"],
        )
    if not isinstance(current, dict):
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=["frontmatter is not a mapping"],
        )

    blocks = split_frontmatter_blocks(frontmatter_text)
    if "isbn" not in current or not any(key == "isbn" for key, _ in blocks):
        return NoteMigration(path=path, original=original, migrated=original)

    value = read_isbn(current.get("isbn"))
    if value is None or len(value) == 13:
        # Nothing to repair. An ISBN-13 is left alone entirely: its check digit
        # is a different algorithm, and this migration is about a missing zero.
        return NoteMigration(path=path, original=original, migrated=original)

    if len(value) == 10:
        if is_isbn10(value):
            return NoteMigration(path=path, original=original, migrated=original)
        # Ten characters that fail the check digit are reported and left alone.
        # Measured across the Shelf this flags exactly four notes, all of them
        # an Amazon ASIN sitting in the isbn field - data in the wrong place
        # rather than damage, and not this migration's to move (ADR 0003).
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=[f"isbn is ten characters but fails the check digit: {value}"],
        )

    if len(value) != 9:
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=[
                f"isbn is {len(value)} characters and matches no ISBN shape: {value}"
            ],
        )

    restored = f"0{value}"
    if not is_isbn10(restored):
        # The theory holds for every note on this Shelf, so a note that fails
        # here is new information rather than an expected miss.
        return NoteMigration(
            path=path,
            original=original,
            migrated=original,
            warnings=[f"isbn is nine characters but 0{value} fails the check digit"],
        )

    rendered = _render_isbn(restored)
    rebuilt = [(key, rendered if key == "isbn" else raw) for key, raw in blocks]
    new_frontmatter = "\n".join(raw for _, raw in rebuilt)
    migrated = f"---\n{new_frontmatter}\n---\n{body}"

    changes = ["isbn: restored leading zero"] if migrated != original else []
    return NoteMigration(
        path=path,
        original=original,
        migrated=migrated,
        changes=changes,
        fingerprint=fingerprint,
    )


def plan_isbn_migration(vault_path: Path) -> list[NoteMigration]:
    """Plan the ISBN repair for every Book Note on the Shelf.

    Args:
        vault_path: The Shelf to repair.

    Returns:
        One plan per note, including notes that need no change.
    """
    return [_planned(plan_note_isbn_migration, path) for path in list_books(vault_path)]


@dataclass(frozen=True)
class MigrationOutcome:
    """What applying a set of plans did to the Shelf."""

    written: int
    gone: int
    changed: int
    # There, but locked or denied, so left as they were (#167).
    unopened: list[Path] = field(default_factory=list)
    # A write failed partway and could not be undone (#166 review).
    damaged: list[Path] = field(default_factory=list)


def apply_migration(plans: list[NoteMigration]) -> MigrationOutcome:
    """Write the planned rewrites to disk.

    A note that moved or was removed after it was planned is skipped: rewritten,
    never created from its plan, so it does not come back under its old name
    (#128). A note *edited* after it was planned is skipped too, and counted
    apart from it - the plan was worked out from text the note no longer holds,
    and writing it would discard the edit the reader made while reading the
    diffs (#132). The two are counted separately because they are different
    news: one note left the Shelf, the other is on it and newer than the plan.
    A note that could not be accessed, or whose write failed partway, is named
    and passed over too, rather than ending the run for every later note (#167).

    Args:
        plans: Plans from `plan_migration`.

    Returns:
        How many notes were rewritten, were gone, and had changed since they
        were planned, and which could not be accessed or may be damaged.
    """
    written = 0
    gone = 0
    changed = 0
    unopened: list[Path] = []
    damaged: list[Path] = []
    for plan in plans:
        if plan.changed:
            try:
                rewrite_note(plan.path, plan.migrated, plan.fingerprint)
            except FileNotFoundError:
                gone += 1
                continue
            except NoteChanged:
                changed += 1
                continue
            except OSError:
                unopened.append(plan.path)
                continue
            except NoteWriteFailed:
                damaged.append(plan.path)
                continue
            written += 1
    return MigrationOutcome(
        written=written,
        gone=gone,
        changed=changed,
        unopened=unopened,
        damaged=damaged,
    )
