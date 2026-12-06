"""The Shelf's Book Notes, parsed once and revalidated against disk.

Every query used to read and YAML-parse all 3,061 notes. Measured against the
real Shelf that is about 8 seconds for one exact-match query and 13 for one
Near Match query, and `GET /api/v1/books` runs both - so a browser popup that
checks the Shelf twice in a flow spent the better part of a minute waiting.
Parsing is where it goes: reading all 4.6 MB takes 1.5 seconds and parsing the
frontmatter takes ten.

So the parse happens once per note per change, rather than once per note per
question.

This does not weaken the guarantee the daemon exists to give (ADR 0010). The
promise is that an answer is true at the moment it is given, and every call
re-reads the directory and re-parses whatever changed - it is a revalidated
index, never a cache with a lifetime. A note edited in Obsidian between two
questions is seen by the second one.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from .markdown import BookNote, is_book_note_name

# What distinguishes one version of a file from the next. `os.scandir` reports
# both without a second system call, which is what makes revalidating the whole
# Shelf cost about 30 milliseconds.
Fingerprint = tuple[int, int]

# What `_describe` answers for an entry that is there but could not be looked
# at: told apart from one that is gone, which is no note at all (#168 review).
_UNREADABLE = "unreadable"


def _describe(entry: os.DirEntry) -> Fingerprint | str | None:
    """Describe a file precisely enough to notice it changing.

    Args:
        entry: A directory entry from the Shelf.

    Returns:
        The fingerprint; None if this is not a file, or was removed while the
        Shelf was listed - ordinary on a vault Obsidian and a sync client also
        write to; or `_UNREADABLE` if it is there and could not be looked at.
        Folded into None, a note denied this way was left out of every answer
        with nothing saying so (#168 review).
    """
    try:
        if not entry.is_file():
            return None
        info = entry.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE
    return (info.st_mtime_ns, info.st_size)


@dataclass
class ShelfIndex:
    """Every Book Note on one Shelf, kept in step with the files.

    Held for the life of a process. A CLI command builds it, asks one question
    and throws it away, paying exactly what the old scan cost; the daemon keeps
    it and pays only for what changed.
    """

    vault_path: Path
    _notes: dict[str, BookNote] = field(default_factory=dict)
    _fingerprints: dict[str, Fingerprint] = field(default_factory=dict)
    # Files whose frontmatter would not parse. Remembered so a broken note is
    # not re-read on every question, and re-read the moment it is edited.
    _unparseable: dict[str, Fingerprint] = field(default_factory=dict)
    # Notes the last call could not read as they now stand - left out, or
    # answered for by an earlier parse of what they used to say. Either way a
    # question that found nothing has not ruled them out (#168 review).
    _unread: list[Path] = field(default_factory=list)
    # The `.md` files the last call found but could not parse as notes.
    _broken: list[Path] = field(default_factory=list)

    @property
    def unparseable(self) -> list[Path]:
        """The `.md` files the last `notes()` skipped because they would not parse.

        Not notes, as far as a search is concerned, but a note whose frontmatter
        was broken by an edit is still a Book someone owns, and a caller that
        reads absence as "left the Shelf" must not read it from these.

        Returns:
            Their paths, empty when every file parsed.
        """
        return list(self._broken)

    @property
    def unreadable(self) -> list[Path]:
        """The notes the last `notes()` could not read as they now stand.

        Returns:
            Their paths, empty when every note was answered for as it is.
        """
        return list(self._unread)

    def notes(self) -> list[BookNote]:
        """Every Book Note on the Shelf, as it stands right now.

        Returns:
            The notes, in the order the directory listed them. Reparsed only
            where a file appeared, changed or went away since the last call.
        """
        seen: set[str] = set()
        found: list[BookNote] = []
        self._unread = []
        self._broken = []

        try:
            # Closed deterministically rather than left to exhaustion: if the
            # listing raises partway, the directory handle would otherwise be
            # held until the collector got to it.
            with os.scandir(self.vault_path) as scan:
                listing = [(entry.name, entry.path, _describe(entry)) for entry in scan]
        except FileNotFoundError:
            # A Shelf that has gone away holds no books, which is the truthful
            # answer and lets the caller report a miss rather than crash.
            self._notes.clear()
            self._fingerprints.clear()
            self._unparseable.clear()
            return []

        for name, path, fingerprint in listing:
            if fingerprint is None or not is_book_note_name(name, self.vault_path):
                continue
            seen.add(name)

            cached = self._notes.get(name)
            if fingerprint == _UNREADABLE:
                # Treated as a read that failed: the last parse stands, and the
                # answer says it is incomplete.
                if cached is not None:
                    found.append(cached)
                self._unread.append(Path(path))
                continue
            if cached is not None and self._fingerprints.get(name) == fingerprint:
                found.append(cached)
                continue
            if self._unparseable.get(name) == fingerprint:
                self._broken.append(Path(path))
                continue

            try:
                note = BookNote.read(Path(path))
            except FileNotFoundError:
                # Listed, then gone. Not answered for from the cache: it is not
                # on the Shelf under this name, and a lookup must not find a
                # deleted note (#168 review). But a rename looks exactly like
                # this, and the new name may not be in this listing, so the
                # answer is incomplete as well - an add waits for a retry
                # rather than writing a second note for a Book being renamed.
                self._notes.pop(name, None)
                self._fingerprints.pop(name, None)
                self._unread.append(Path(path))
                continue
            except OSError:
                # The file was locked or denied between the listing and the read
                # - Obsidian saving, a sync client, or Libris itself.
                # The last parse stands rather than the Book being reported
                # absent: a duplicate check that misses writes a second note and
                # nothing ever surfaces it, where a momentarily stale title
                # harms nobody. The fingerprint is left alone, so the next call
                # tries again rather than trusting what it could not read.
                if cached is not None:
                    found.append(cached)
                # Unread either way. A cached parse is of what the note used to
                # say: edited from Emma to Dune and then locked, it still answers
                # as Emma, and a check for Dune that trusted it would write a
                # second Dune (#168 review).
                self._unread.append(Path(path))
                continue

            if note is None:
                self._unparseable[name] = fingerprint
                self._notes.pop(name, None)
                self._fingerprints.pop(name, None)
                self._broken.append(Path(path))
                continue

            self._notes[name] = note
            self._fingerprints[name] = fingerprint
            self._unparseable.pop(name, None)
            found.append(note)

        for gone in self._notes.keys() - seen:
            del self._notes[gone]
            del self._fingerprints[gone]
        for gone in self._unparseable.keys() - seen:
            del self._unparseable[gone]

        return found


_INDEXES: dict[Path, ShelfIndex] = {}


def index_for(vault_path: Path) -> ShelfIndex:
    """Get the index for a Shelf, building it if this process has none.

    Keyed by path rather than held as one global, so a test pointing at a
    temporary Shelf never sees another one's notes.

    Args:
        vault_path: The Shelf to index.

    Returns:
        The index for that Shelf.
    """
    resolved = vault_path.resolve()
    index = _INDEXES.get(resolved)
    if index is None:
        index = ShelfIndex(vault_path=resolved)
        _INDEXES[resolved] = index
    return index


def forget_indexes() -> None:
    """Drop every index this process holds.

    For tests, which reuse one process across many temporary Shelves and can
    otherwise recreate a path a previous test already indexed.
    """
    _INDEXES.clear()
