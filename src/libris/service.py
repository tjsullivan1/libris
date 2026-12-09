"""What the adapters do, with no adapter in it.

ADR 0008 puts resolution, creation and querying here so the REST surface and
the MCP tools cannot drift apart by reimplementing matching. Nothing in this
module knows about HTTP, and it raises rather than returning status codes: the
adapter decides what a failure looks like on the wire.
"""

import hashlib
import math
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

import yaml

from .api import UNKNOWN_AUTHOR, UNKNOWN_TITLE, BookCandidate, GoogleBooksClient
from .markdown import (
    EXCLUDED_GOOGLE_BOOKS_IDS,
    BookNote,
    FrontmatterUnreadable,
    NoteChanged,
    NoteWriteFailed,
    create_book_note,
    edit_note,
    list_books,
    note_fingerprint,
    refuse_template_syntax,
    set_frontmatter_fields,
    split_frontmatter,
    unterminated_frontmatter,
    verify_note_unchanged,
)
from .matching import best_match, normalize_for_match, titles_match
from .merge import (
    delete_secondary_file,
    get_primary_book,
    merge_two_books,
    write_merged_book,
)
from .note_format import (
    DISTINCT_FROM_FIELD,
    MODELLED_FIELDS,
    READER_FIELDS,
    TAG_ADDITIONS,
    TAG_CHANGES,
    TAG_REMOVALS,
    InvalidFieldValue,
    apply_tag_changes,
    description_callout_lines,
    is_isbn10,
    load_book_frontmatter,
    name_key,
    normalize_field_value,
    read_isbn,
    read_tag_change,
    title_heading,
    validate_field_value,
)
from .store import (
    LibraryStore,
    ShelfStore,
    WordCounts,
    by_libris_id,
    note_words,
    search_tokens,
)


class Outcome(Enum):
    """What a write did to the Library.

    Deliberately not ADR 0013's Intent vocabulary: an Intent is applied to the
    Shelf later by the CLI, whereas this writes now, so nothing is absorbed.
    """

    CREATED = "created"
    ALREADY_PRESENT = "already_present"
    # Nothing was written, and will not be until a person answers. Only a
    # Surface that asked to stop can receive this (ADR 0026).
    NEEDS_CONFIRMATION = "needs_confirmation"
    # Recorded as an Intent for the next sync to apply, by a Surface with no
    # Shelf to write to (ADR 0002). Not "created": what sync makes of it is an
    # Intent Outcome, and it may yet be absorbed (ADR 0013).
    QUEUED = "queued"


class Guarantee(Enum):
    """What a write's duplicate check was made against (ADR 0010, ADR 0020)."""

    LIVE_SHELF = "live_shelf"
    # No fresher than the last sync. A Book added on the Shelf since then is
    # not seen, and sync absorbs the Intent when it meets it.
    REPLICA = "replica"


class NearMatchCheck(Enum):
    """Whether a Near Match check ran, and if not, why not (ADR 0032).

    An empty list of Near Matches reads as "nothing resembles this". That is
    only true when the check ran, so the answer carries which it was rather
    than folding "could not look" into "found nothing" (ADR 0029).
    """

    CHECKED = "checked"
    # Near Matches are compared among notes by the same first author. With no
    # author there is no such set, and comparing titles across the whole Shelf
    # is mostly noise that the remote replica could not answer anyway.
    NO_AUTHOR = "no_author"
    NO_TITLE = "no_title"


@dataclass
class NearMatches:
    """The Book Notes that might be this Book, and whether anyone looked."""

    check: NearMatchCheck
    notes: list[BookNote] = field(default_factory=list)


@dataclass
class AddResult:
    """The answer to a write: identity first, path only for display (ADR 0016).

    Carries the title and authors of the note it points at, because they are
    what a Surface shows a person. A path is not something to show on a device
    that holds no Shelf (ADR 0019), and on an already-held Book the note's title
    can differ from the candidate's - matching on ISBN or Google Books ID says
    nothing about the two titles agreeing.
    """

    libris_id: str | None
    path: Path | None
    outcome: Outcome
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    # The Book Notes that stopped the write, when one was stopped. Empty in
    # every other case, including a write that went ahead past them.
    near_matches: list[BookNote] = field(default_factory=list)
    # Whether the Near Match check ran. None when it was not asked for, or the
    # exact check answered before it was reached.
    near_match_check: NearMatchCheck | None = None
    guarantee: Guarantee = Guarantee.LIVE_SHELF
    # The Intent a queued add recorded, which is all there is to name it by
    # until sync mints a Libris ID for it.
    intent_id: str | None = None
    # Fields the Library set that the caller did not ask for (ADR 0024): the
    # finish date of a Book added as Read, say. A Surface relays them.
    derived: dict[str, object] = field(default_factory=dict)


class IntentRecorder(Protocol):
    """Where a Surface with no Shelf records the changes sync will apply."""

    def record_add(self, candidate: BookCandidate, fields: dict[str, object]) -> str:
        """Record an add-Intent and return its identity."""
        ...

    def record_update(
        self, libris_id: str, fields: dict[str, object], title: str | None
    ) -> str:
        """Record an update-Intent and return its identity."""
        ...


# Amazon states the ASIN in the product URL itself, in one of two shapes. A
# scraper that cannot read the page - or reads a layout it does not know - still
# has this.
_AMAZON_ASIN = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?#]|$)")


def asin_from_source_url(source_url: str | None) -> str | None:
    """Read the ASIN out of an Amazon product URL.

    The source URL is used for this and nothing else: it is never written to a
    Book Note, because no modelled field records where a capture came from and
    adding one would write a null into every note on the Shelf to say nothing.

    Args:
        source_url: The page the scrape came from, if any.

    Returns:
        The ASIN the URL names, or None if it names none.
    """
    if not source_url:
        return None
    found = _AMAZON_ASIN.search(source_url)
    return found.group(1) if found else None


def build_lookup_query(
    isbn: str | None = None,
    asin: str | None = None,
    title: str | None = None,
    authors: list[str] | None = None,
) -> str | None:
    """Build a Google Books query from whatever a page yielded.

    Identifiers win over names: an ISBN names one edition, while a title and
    author name a book that may have twenty.

    Args:
        isbn: An ISBN scraped from the page.
        asin: An Amazon identifier, which is an ISBN-10 only for print editions.
        title: The title as scraped.
        authors: The authors as scraped.

    Returns:
        A query string, or None when nothing identifying was found - the caller
        is told rather than handed a search for everything.
    """
    if isbn:
        return f"isbn:{isbn}"
    if asin and is_isbn10(asin):
        return f"isbn:{asin}"

    parts = []
    if title:
        parts.append(f"intitle:{title}")
    if authors:
        parts.append(f"inauthor:{authors[0]}")
    return " ".join(parts) or None


def lookup_candidates(
    isbn: str | None = None,
    asin: str | None = None,
    title: str | None = None,
    authors: list[str] | None = None,
    source_url: str | None = None,
    client: GoogleBooksClient | None = None,
) -> list[BookCandidate]:
    """Find Book Candidates for what a page yielded, best described first.

    Args:
        isbn: An ISBN scraped from the page.
        asin: An Amazon identifier.
        title: The title as scraped.
        authors: The authors as scraped.
        source_url: The page the scrape came from. Read for an ASIN when the
            scraper found none, and never persisted.
        client: The Google Books client to search with.

    Returns:
        Candidates ordered so the best described comes first, or an empty list.
        A picker needs an order; it does not need a decision made for it, which
        is why this ranks rather than choosing (ADR 0003).
    """
    query = build_lookup_query(
        isbn=isbn,
        asin=asin or asin_from_source_url(source_url),
        title=title,
        authors=authors,
    )
    if query is None:
        return []

    results = (client or GoogleBooksClient()).search(query)
    if not results:
        return []

    ranked = []
    remaining = list(results)
    while remaining:
        pick = best_match(remaining)
        ranked.append(pick)
        remaining.remove(pick)
    return ranked


def _first(notes: list[BookNote]) -> BookNote | None:
    """The note a lookup answers with when several match: the lowest Libris ID.

    Every ordering ends on the Libris ID (ADR 0033). Without it the answer is
    whichever note the store happened to list first - directory order locally,
    query order remotely - and two locations holding the same notes could name
    different ones. A note with no Libris ID sorts last.
    """
    if not notes:
        return None
    return min(notes, key=by_libris_id)


def find_by_libris_id(store: LibraryStore, libris_id: str) -> BookNote | None:
    """Resolve a Libris ID to the Book Note that answers for it.

    A note merged away leaves its identity on the survivor (ADR 0014), so an
    Intent naming an ID that no longer lives anywhere still applies rather than
    being rejected for a note Libris itself destroyed.

    Args:
        store: Where the Library is held.
        libris_id: The identity to resolve.

    Returns:
        The Book Note holding that identity, the note that superseded it, or
        None. A live identity always wins over a superseded one.
    """
    wanted = libris_id.strip() if libris_id else ""
    if not wanted:
        # Checked before asking: a whitespace-only id would otherwise be
        # compared against every note on the Shelf to find nothing.
        return None

    return _first(store.with_libris_id(wanted)) or _first(store.superseding(wanted))


def find_existing(
    store: LibraryStore,
    isbn: str | None = None,
    google_books_id: str | None = None,
    title: str | None = None,
    authors: list[str] | None = None,
) -> BookNote | None:
    """Find a Book Note already in the Library describing this book.

    Asked of the live Shelf, the answer is true at the moment it is given - the
    stronger of the two duplicate guarantees (ADR 0010).

    The identifiers are asked in turn: ISBN, then Google Books id, then title
    and first author. Measured on the real Shelf in September 2026, that order
    changes no answer the old single pass gave (#159).

    Args:
        store: Where the Library is held.
        isbn: An ISBN to match exactly.
        google_books_id: A Google Books volume id to match exactly. Libris's
            placeholders are not ids and match nothing: 47 notes carry
            `_not_a_book` and 41 `_not_found_in_google_books_api`, and a lookup
            by one used to answer with whichever of them came first.
        title: A title to match after normalization.
        authors: Authors whose first entry is matched after normalization.

    Returns:
        The Book Note, or None. A miss is a miss (ADR 0003).
    """
    # Both sides go through the same reader. Comparing the raw frontmatter value
    # against the caller's string meant 31 notes holding an unquoted ISBN could
    # not be found at all - `786937521 == "786937521"` is False - so `add_book`
    # would have written a second note for a book already on the Shelf (#105).
    wanted_isbn = read_isbn(isbn)
    if wanted_isbn:
        found = _first(store.with_isbn(wanted_isbn))
        if found is not None:
            return found

    if google_books_id and google_books_id not in EXCLUDED_GOOGLE_BOOKS_IDS:
        found = _first(store.with_google_books_id(google_books_id))
        if found is not None:
            return found

    wanted_title = normalize_for_match(title) if title else None
    # A name handed over as a link is the name it stands for (#257 review).
    wanted_author = normalize_for_match(name_key(authors[0])) if authors else None
    if wanted_title and wanted_author:
        return _first(store.with_title_and_author(wanted_title, wanted_author))
    return None


def find_similar(
    store: LibraryStore,
    title: str | None = None,
    authors: list[str] | None = None,
    limit: int = 5,
) -> NearMatches:
    """Find Book Notes that might be the same Book, without deciding that they are.

    Title matching is fuzzy on purpose and cannot be trusted to decide. Some
    containment matches are genuine variants ("The Brass Verdict" and "The Brass
    Verdict: A Novel") and some are different books entirely ("Mercy" and "Long
    Road to Mercy"). Measured on the real Shelf in September 2026, containment
    finds 9 pairs among notes by the same first author and 1,208 across
    different authors, which is why the author filter matters (ADR 0032). Telling
    a person a Book is already held when it is not means it never gets added and
    nothing surfaces the error, which ADR 0003 refuses.

    So this decides nothing. It hands candidates back to the Surface, where a
    person is still present to say which one it is.

    Without an author nothing is compared (ADR 0032). The author filter is what
    makes containment worth offering, and it is an equality test a remote
    replica can answer; a title compared across every author is neither.

    Args:
        store: Where the Library is held.
        title: The title as scraped.
        authors: The authors as scraped. Only notes sharing the first of them
            are considered.
        limit: The most notes to return.

    Returns:
        Whether the check ran, and the Book Notes whose title plausibly
        describes the same Book, nearest first by title length, then by Libris
        ID so both locations cut a tie at the limit the same way.
    """
    # Libris's own placeholders count as nothing: every authorless note shares
    # "Unknown Author", so matching on it compares titles across all of them.
    wanted_title = normalize_for_match(title) if title else ""
    if not wanted_title or wanted_title == normalize_for_match(UNKNOWN_TITLE):
        return NearMatches(NearMatchCheck.NO_TITLE)

    # An author that normalizes to nothing ("-", a stray space) is no author,
    # not one that no note on the Shelf happens to share.
    wanted_author = normalize_for_match(name_key(authors[0])) if authors else ""
    if not wanted_author or wanted_author == normalize_for_match(UNKNOWN_AUTHOR):
        return NearMatches(NearMatchCheck.NO_AUTHOR)

    found = [
        note
        for note in store.by_first_author(wanted_author)
        if note.title and titles_match(title, note.title)
    ]
    found.sort(key=lambda n: (len(n.title or ""), by_libris_id(n)))
    return NearMatches(NearMatchCheck.CHECKED, found[:limit])


# What a search returns when the caller does not say, and the most it will
# return however loudly they ask. A Surface asking for everything is asking to
# read 1,452 To Read notes into a context window, which is what the ceiling
# exists to refuse; the total travels instead so the answer stays honest.
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 50

# Words that say how a person is talking rather than which book they mean. A
# query still scores them - "The Way of Kings" should outrank "Kings of the
# Wyld" partly on "of" - but a note matching nothing else is not a match, or
# searching for a title with "the" in it would report most of the Shelf.
#
# Curated rather than derived, because frequency cannot do this job: measured on
# the real Shelf, "poems" appears in 51 notes and "one" in 50. They are
# statistically identical and only one of them names a book. The list covers
# pronouns, determiners, common prepositions and the filler of a spoken request
# ("that mistborn one I just finished"), and holds no word that could title a
# book on its own.
_STOP_WORDS = frozenset(
    {
        "a",
        "about",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "i",
        "in",
        "is",
        "it",
        "its",
        "just",
        "me",
        "mine",
        "my",
        "of",
        "on",
        "one",
        "ones",
        "or",
        "some",
        "that",
        "the",
        "these",
        "this",
        "those",
        "to",
        "was",
        "were",
        "with",
    }
)


@dataclass
class SearchResult:
    """What the Library holds for a query, and how much of it was returned.

    `total` counts every match, not the returned slice. A Surface that shows
    five of 1,452 can then say so, rather than implying it saw them all.
    """

    total: int
    limit: int
    books: list[BookNote] = field(default_factory=list)


def _weights(counts: WordCounts) -> dict[str, float]:
    """Weigh each word in the Library by how few notes carry it.

    A word naming three notes says far more about which book was meant than one
    naming fifty, and scoring every matched word alike is what put "The Hot One"
    above "The Final Empire: Mistborn Book 1" for "that mistborn one".

    Args:
        counts: How many of the notes being searched carry each word.

    Returns:
        A weight per word: `log(1 + n/df)`. The log is what keeps one very rare
        word from swamping the ranking outright, and the `1 +` inside it is what
        keeps a word every note carries weighing something rather than zero, so
        a Shelf of near-identical titles does not score nothing at all.
    """
    return {
        token: math.log(1 + counts.total / count)
        for token, count in counts.counts.items()
    }


def _rank(
    query_tokens: set[str],
    note_tokens: set[str],
    weights: dict[str, float],
    distinctive: set[str],
) -> tuple[float, float] | None:
    """Score one Book Note against a query, or None when it does not match.

    Ranks rather than decides, for the reason find_similar does (ADR 0003):
    "Mercy" and "Long Road to Mercy" are different books that share a word, and
    only the person asking can say which they meant. Both are returned; the note
    the query describes best is put first.

    Args:
        query_tokens: The words the person used.
        note_tokens: The words in this note's title and authors.
        weights: What each word on this Shelf is worth.
        distinctive: The query's words that could name a book, so a note that
            matched only filler is never offered as an answer.

    Returns:
        The weight of what matched, and how much of the note that accounts for -
        so a short title matching one word outranks a long one matching the same
        word incidentally. None when nothing matched, or only filler did.
    """
    matched = query_tokens & note_tokens
    if not matched or not (matched & distinctive):
        return None

    scored = sum(weights.get(token, 0.0) for token in matched)
    available = sum(weights.get(token, 0.0) for token in note_tokens) or 1.0
    return scored, scored / available


def search_library(
    store: LibraryStore,
    query: str | None = None,
    status: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> SearchResult:
    """Find the Book Notes a person is describing, without deciding which.

    The free-text half is deliberately fuzzy and the filter half is not. A
    status belongs to a closed vocabulary the Library defines (ADR 0022), so it
    narrows exactly; the words someone actually said are matched loosely and
    ranked, and every plausible answer goes back for them to settle (ADR 0003).

    Args:
        store: Where the Library is held.
        query: What the person said, matched against titles and authors. When
            absent the filters answer alone - "what am I reading?" carries no
            query at all.
        status: A status to narrow to, from the Library's own vocabulary.
        limit: The most notes to return, clamped to MAX_SEARCH_LIMIT.

    Returns:
        The matching Book Notes, best first, and the total number of matches
        the limit may have cut short.

    Raises:
        InvalidFieldValue: If the status is not one the Library defines. Refused
            rather than quietly matching nothing, which would report an empty
            Library for a typo.
    """
    if status is not None:
        validate_field_value("status", status)

    limit = max(0, min(limit, MAX_SEARCH_LIMIT))
    query_tokens = search_tokens(query) if query else set()

    if not query_tokens:
        # Nothing was asked, so nothing is ranked. Alphabetical is the order a
        # person expects and, unlike relevance, is identical between two
        # identical calls.
        listing = store.listing(status, limit)
        return SearchResult(total=listing.total, limit=limit, books=listing.notes)

    # A query of nothing but filler is taken at face value - the alternative is
    # answering "the" with silence, when the Shelf may well hold "The Road".
    distinctive = query_tokens - _STOP_WORDS or query_tokens

    # Weighed across what the filter left, not the whole Shelf, so narrowing to
    # one status weighs words by how well they separate the books still in play.
    weights = _weights(store.word_counts(status))

    # Only the notes carrying a distinctive word are asked for. That is exact: a
    # note matching nothing but filler is never a result (ADR 0027, ADR 0033).
    scored: list[tuple[tuple, BookNote]] = []
    for note in store.carrying_words(distinctive, status):
        rank = _rank(query_tokens, note_words(note), weights, distinctive)
        if rank is None:
            continue
        matched, density = rank
        sort_title = normalize_for_match(note.title or "")
        # Ends on the Libris ID (ADR 0033). Notes tying on everything before it
        # are common - 19 on the real Shelf are titled "Poems" - and would
        # otherwise keep the order the store listed them in, which differs by
        # location, so a limit could cut a different book from each.
        key = (
            -matched,
            -density,
            len(note.title or ""),
            sort_title,
            by_libris_id(note),
        )
        scored.append((key, note))

    scored.sort(key=lambda pair: pair[0])
    return SearchResult(
        total=len(scored),
        limit=limit,
        books=[note for _, note in scored[:limit]],
    )


def add_book(
    vault_path: Path,
    candidate: BookCandidate,
    overrides: dict | None = None,
    stop_on_near_match: bool = False,
    added: date | None = None,
) -> AddResult:
    """Add a Book to the Library, unless it is already held.

    The duplicate check runs before the write and never overwrites: a Book Note
    holds a reader's own writing, and a second capture of the same book must not
    cost them that.

    Args:
        vault_path: The Shelf to write into.
        candidate: The Book Candidate accepted by whoever chose it.
        overrides: Frontmatter fields to set, validated by create_book_note.
        stop_on_near_match: Refuse to write when the Library holds a Near Match,
            returning the candidates instead. For a Surface whose caller is a
            model, where a near match reported after the write arrives too late
            to be a question (ADR 0026). Off by default, because the extension
            shows Near Matches to a person before they press the button and
            asking twice would be asking nobody.
        added: The day the Book joined the Library. Today unless given.

    Returns:
        The identity of the Book Note and what happened to it, or the Near
        Matches that stopped it.

    Raises:
        InvalidFieldValue: If an override carries a value the Library does not
            define.
        ValueError: If an override names a field the canonical schema has no
            place for.
        ShelfUnreadable: If no note it could read holds the Book, and some
            notes could not be read or will not parse. Nothing is written.
        NoteNameTaken: If the Book is not held, but a note that is not it
            already has its filename. Nothing is written (#169).
        NoteWriteFailed: If the new note's write failed and the partial note
            could not be removed.
    """
    # Writes land on the Shelf, so the duplicate check is asked of the live Shelf:
    # the stronger guarantee, true at the moment of the write (ADR 0010).
    store = ShelfStore(vault_path)
    existing = find_existing(
        store,
        isbn=candidate.isbn,
        google_books_id=candidate.google_books_id or None,
        title=candidate.title,
        authors=candidate.authors,
    )
    if existing is not None and existing.path not in store.unanswered().paths:
        # The exact check answers first, so a Book the Library provably holds is
        # reported as held rather than raised as a question with no useful answer.
        # Not when the match is a note that could not be read or no longer
        # parses: that is an earlier parse of it, and the note may no longer
        # say this (#168 review, #212).
        return AddResult(
            libris_id=existing.libris_id,
            path=existing.path,
            outcome=Outcome.ALREADY_PRESENT,
            title=existing.title,
            authors=existing.authors,
        )

    # The duplicate check did not see these, and any of them may be this Book:
    # written now, it would be a second note for it. A note that could not be
    # read (#168 review), or one whose frontmatter an edit broke (#212).
    _check_shelf_complete(store, "whether the Library already holds this book")

    check: NearMatchCheck | None = None
    if stop_on_near_match:
        check, stopped = _near_match_stop(store, candidate)
        if stopped is not None:
            return stopped

    # Asked again just before writing: the near-match lookup scanned the Shelf
    # once more, and a note it could not read or parse has not been ruled out
    # either (#168 review).
    _check_shelf_complete(store, "whether the Library already holds this book")

    # Stamped as an update stamps it (ADR 0024), so a Book added as Read and
    # one marked Read later are dated alike. It used to be left empty here,
    # and a queued add that sync absorbed into a held note got the day sync
    # ran instead, so one request dated two ways (#214).
    added = added or date.today()
    overrides, derived = _stamp_status_date(_fold_tag_additions(overrides), added)

    # A check that could not run does not stop the write: ADR 0026 stops on a
    # Near Match there is to show, and there is none. The result says the check
    # did not run, so the Surface can tell the person rather than imply that
    # nothing resembled this Book.
    path = create_book_note(
        candidate, vault_path, overrides=overrides or None, added=added
    )
    try:
        note = BookNote.read(path)
    except OSError:
        # Written, then locked by a sync client before it could be read back.
        # Raised, every Surface said "nothing was added" about a note on the
        # Shelf (#193 review). Answered from the candidate, as an unparseable
        # read-back already is.
        note = None
    return AddResult(
        libris_id=note.libris_id if note else None,
        path=path,
        outcome=Outcome.CREATED,
        # The candidate is what was just written, so it answers for a note that
        # cannot be read back rather than leaving the Surface with only a path.
        title=note.title if note else candidate.title,
        authors=note.authors if note else candidate.authors,
        near_match_check=check,
        derived=derived,
    )


def _fold_tag_additions(overrides: dict | None) -> dict:
    """An add's fields with its tag additions written as the new note's tags.

    A new note holds no tags to add to, so an addition is simply its tags. Kept
    an addition until here so that an add absorbed into a held note adds to its
    tags rather than replacing them (#269).

    Raises:
        InvalidFieldValue: If a tag is not one the Library will write.
        ValueError: If the fields both set the tags and add to them, or remove
            any.
    """
    overrides = dict(overrides or {})
    if TAG_REMOVALS in overrides:
        raise ValueError(
            "remove_tags changes a book already held. A new book has no tags to remove."
        )
    if TAG_ADDITIONS not in overrides:
        return overrides
    _check_tag_changes_agree(overrides)
    additions = _checked_tag_change(TAG_ADDITIONS, overrides.pop(TAG_ADDITIONS))
    overrides["tags"] = additions
    return overrides


def _stamp_status_date(overrides: dict, day: date) -> tuple[dict, dict[str, object]]:
    """The fields a new note is written with, and the date its status stamped.

    A status that implies a date fills that date with `day` when the fields
    do not give one. For a new note, so there is never a held value to keep.
    """
    stamp = _STATUS_STAMPS.get(str(overrides.get("status", "")))
    # Given at all, it is not stamped over: an empty or malformed date goes on
    # to be refused by validation, not quietly replaced with today (#217
    # review). The update path is the same, testing `in`, not truthiness.
    if not stamp or overrides.get(stamp) is not None:
        return overrides, {}
    derived: dict[str, object] = {stamp: day.isoformat()}
    return {**overrides, **derived}, derived


def _near_match_stop(
    store: LibraryStore, candidate: BookCandidate
) -> tuple[NearMatchCheck, AddResult | None]:
    """Whether the Near Match check ran, and the answer that stops the write if one does."""
    near = find_similar(store, title=candidate.title, authors=candidate.authors)
    if not near.notes:
        return near.check, None
    return near.check, AddResult(
        libris_id=None,
        path=None,
        outcome=Outcome.NEEDS_CONFIRMATION,
        title=candidate.title,
        authors=candidate.authors,
        near_matches=near.notes,
        near_match_check=near.check,
    )


def queue_add(
    store: LibraryStore,
    intents: IntentRecorder,
    candidate: BookCandidate,
    overrides: dict[str, object] | None = None,
    stop_on_near_match: bool = False,
) -> AddResult:
    """Record an add-Intent for sync to apply, unless the Library already holds the Book.

    `add_book` for a Surface with no Shelf (ADR 0002). The same exact check
    runs, and the same stop on a Near Match (ADR 0026), but against a replica
    no fresher than the last sync, and every answer says so (ADR 0020). A Book
    added on the Shelf since then is not seen here; sync absorbs the Intent
    when it meets it (ADR 0013).

    Args:
        store: The replica to check against.
        intents: Where the Intent is recorded.
        candidate: The Book Candidate accepted by whoever chose it.
        overrides: Frontmatter fields to set when the note is written.
        stop_on_near_match: Refuse to record when the replica holds a Near
            Match, returning the candidates instead.

    Returns:
        The Intent recorded, the Book already held, or the Near Matches that
        stopped it. A queued answer carries no Libris ID: sync mints that.

    Raises:
        InvalidFieldValue: If an override carries a value the Library does not
            define. Refused now rather than rejected at sync, while someone is
            still there to correct it.
        ValueError: If an override names a field the canonical schema has no
            place for.
    """
    fields = _checked_overrides(overrides or {})
    # Refused now, while someone is there to choose another edition, rather
    # than rejected by sync later. Sync's write refuses it too (#231).
    refuse_template_syntax(candidate)
    existing = find_existing(
        store,
        isbn=candidate.isbn,
        google_books_id=candidate.google_books_id or None,
        title=candidate.title,
        authors=candidate.authors,
    )
    if existing is not None:
        return AddResult(
            libris_id=existing.libris_id,
            # A path on the replica is a filename only, and the Surface asking
            # holds no Shelf to open it on.
            path=None,
            outcome=Outcome.ALREADY_PRESENT,
            title=existing.title,
            authors=existing.authors,
            guarantee=Guarantee.REPLICA,
        )

    check: NearMatchCheck | None = None
    if stop_on_near_match:
        check, stopped = _near_match_stop(store, candidate)
        if stopped is not None:
            stopped.guarantee = Guarantee.REPLICA
            return stopped

    # Not stamped into the Intent: a date recorded there would be a stated
    # one, and absorbed into a held note it would overwrite the date that note
    # has. Sync stamps the day this was asked instead, only where the date is
    # empty, as any add does. Which calendar day that is is the Shelf
    # computer's to say (ADR 0024), so it is disclosed as a rule, not a date.
    _, stamped = _stamp_status_date(fields, date.today())
    derived: dict[str, object] = {name: QUEUED_STAMP_DISCLOSURE for name in stamped}

    return AddResult(
        libris_id=None,
        path=None,
        outcome=Outcome.QUEUED,
        title=candidate.title,
        authors=candidate.authors,
        near_match_check=check,
        guarantee=Guarantee.REPLICA,
        intent_id=intents.record_add(candidate, fields),
        derived=derived,
    )


QUEUED_STAMP_DISCLOSURE = (
    "the day this was asked, set at sync unless the Library's note has one"
)


def _checked_overrides(overrides: dict[str, object]) -> dict[str, object]:
    """The fields an add-Intent records, judged now so sync can apply them either way.

    Sync writes them into a new note, or, when the Library already holds the
    Book, sets them on that note through `update_note` (ADR 0013). So they are
    held to the stricter of the two: reader fields only, and never empty. An
    empty value asks for nothing, and is dropped rather than recorded as a
    null `update_note` would refuse, which rejected an accepted add only
    because the Book was held by then (#211).
    """
    checked: dict[str, object] = {}
    for key, value in overrides.items():
        if key == TAG_REMOVALS:
            raise ValueError(
                "remove_tags changes a book already held. A new book has no "
                "tags to remove."
            )
        if key == TAG_ADDITIONS:
            # Recorded as an addition, not as `tags`: absorbed into a held note,
            # it adds to the tags there rather than replacing them (#269).
            if isinstance(value, list) and not value:
                continue
            checked[key] = _checked_tag_change(key, value)
            continue
        if key not in READER_FIELDS:
            raise ValueError(
                f"{key} is not a field this Surface may set. "
                f"Settable fields: {', '.join(sorted(READER_FIELDS))}."
            )
        value = normalize_field_value(key, value)
        if value is None or (isinstance(value, (str, list, dict)) and not value):
            continue
        validate_field_value(key, value)
        checked[key] = value
    _check_tag_changes_agree(checked)
    return checked


class ShelfUnreadable(Exception):
    """A question about the Shelf cannot be answered, because notes could not be read.

    Raised where an answer of "none" would be acted on: an update reporting a
    Book absent that a locked note holds, or an add creating a second note for
    it (#168 review). A note whose frontmatter will not parse is the same gap:
    read, but not understood, and it may be the Book in question (#212).

    Attributes:
        paths: The notes that could not be read.
        unparseable: The files that were read but whose frontmatter will not
            parse.
    """

    def __init__(
        self,
        paths: list[Path],
        question: str,
        unparseable: list[Path] | None = None,
    ) -> None:
        self.paths = paths
        self.unparseable = unparseable or []
        reasons = []
        if paths:
            reasons.append(
                f"{len(paths)} note(s) on the Shelf could not be read ({_names(paths)})"
            )
        if self.unparseable:
            reasons.append(
                f"{len(self.unparseable)} file(s) on the Shelf have frontmatter "
                f"that will not parse ({_names(self.unparseable)})"
            )
        super().__init__(f"{' and '.join(reasons)}, so {question} is not known.")


def _names(paths: list[Path]) -> str:
    return ", ".join(path.name for path in paths)


def _check_shelf_complete(store: ShelfStore, question: str) -> None:
    """Raise ShelfUnreadable if any note on the Shelf went unanswered for.

    A lookup that found nothing has ruled out only the notes it could read and
    parse. Where "nothing" would be acted on - a second note written, an
    update reported as a miss - the rest have to be ruled out too.
    """
    unanswered = store.unanswered()
    if unanswered.paths:
        raise ShelfUnreadable(
            unanswered.unreadable, question, unparseable=unanswered.unparseable
        )


class BookNotFound(Exception):
    """No Book Note answers for the identity a write named.

    A miss never writes and never creates (ADR 0003): an update that cannot find
    its book is a question for the person who named it, not an excuse to add one.
    """


class NoteMoved(BookNotFound):
    """The note an update resolved to went or changed before it was written.

    Still a miss for a Surface that is asked now. But it says nothing about
    whether the identity is held: renamed by Obsidian, or replaced by a sync
    client, the note is usually still there under another name. A queued update
    waits for the next sync on this, where a plain BookNotFound rejects it
    (#177).
    """


# The date a status implies when the note does not already carry one (ADR
# 0024). Abandoned stamps its finish as Read does, which is what OSK's own
# automations do, so a status Libris writes arrives with its date and OSK
# finds nothing to do (ADR 0038).
_STATUS_STAMPS = {
    "Read": "date_finished",
    "Abandoned": "date_finished",
    "Reading": "date_started",
}


@dataclass
class UpdateResult:
    """What an update did, including the parts nobody asked for.

    `derived` names the fields the Library set on its own. It travels because a
    stamped date is indistinguishable from a stated one afterwards, and a person
    who meant last Tuesday can only correct it while still in the conversation
    (ADR 0024).
    """

    note: BookNote
    written: dict[str, object] = field(default_factory=dict)
    derived: dict[str, object] = field(default_factory=dict)


def update_book(
    vault_path: Path,
    libris_id: str,
    fields: dict[str, object],
    today: date | None = None,
) -> UpdateResult:
    """Set fields on the Book Note holding an identity.

    Only the named fields change, so an update can never overwrite a field it
    knows nothing about. Only the reader's own fields may be named: a title
    belongs to Libris (ADR 0012) and the bibliographic fields come from
    enrichment rather than from someone talking.

    Args:
        vault_path: The Shelf to write into.
        libris_id: The identity to update. A superseded identity resolves to the
            note that absorbed it (ADR 0014), so an id picked up before a merge
            still applies.
        fields: Field names and the values to set them to. `add_tags` and
            `remove_tags` change the tags by name instead, against the tags
            the note holds when it is written (#269).
        today: The day a status stamps its date with. Today unless given: a
            queued change is dated the day it was asked, not the day sync
            applied it (#214).

    Returns:
        The updated Book Note, what was written, and anything the Library
        derived.

    Raises:
        BookNotFound: If no note answers for the identity, or its file is gone
            by the time it is written.
        InvalidFieldValue: If a value is not one the Library defines.
        ValueError: If a field is not the reader's to set, or a value is null.
        FrontmatterUnreadable: If the note's frontmatter cannot be parsed.
        ShelfUnreadable: If no note it could read holds the identity, and some
            notes could not be read or will not parse. Nothing is written.
    """
    store = ShelfStore(vault_path)
    note = find_by_libris_id(store, libris_id)
    if note is None:
        # Not a miss while a note could not be read or parsed: one of them may
        # hold it (#168 review, #212). A queued update that took this for a
        # miss would be rejected rather than wait for the note to be fixed.
        _check_shelf_complete(store, f"whether one of them holds the id {libris_id!r}")
        raise BookNotFound(f"No Book Note holds the id {libris_id!r}.")
    return _set_reader_fields(note.path, fields, holding=libris_id.strip(), today=today)


@dataclass
class QueuedUpdate:
    """An update recorded for sync to apply, and the Book it names.

    The title and authors are the replica's, to show a person which Book was
    meant. Not its other fields: they predate the change just queued, and shown
    beside it would read as the update having failed.
    """

    libris_id: str
    title: str | None
    authors: list[str]
    intent_id: str
    derived: dict[str, object] = field(default_factory=dict)


def queue_update(
    store: LibraryStore,
    intents: IntentRecorder,
    libris_id: str,
    fields: dict[str, object],
) -> QueuedUpdate:
    """Record an update-Intent for sync to apply (ADR 0002, #177).

    `update_book` for a Surface with no Shelf. The Intent names only the fields
    it changes, so an agent that knows one thing about a Book cannot erase what
    it does not know. The fields are judged as `update_book` judges them, now,
    while the person who asked can still be told.

    Args:
        store: The replica, to resolve the identity against.
        intents: Where the Intent is recorded.
        libris_id: The identity to update, as it was named. A superseded one is
            followed at sync as it is here (ADR 0014).
        fields: Field names and the values to set them to.

    Returns:
        The Intent recorded, and the Book the replica resolves the identity to.

    Raises:
        BookNotFound: If the replica holds no note for the identity. Nothing is
            recorded: an identity nothing answers for is a question for now,
            not for a sync that runs after the person has gone.
        InvalidFieldValue: If a value is not one the Library defines.
        ValueError: If a field is not the reader's to set, or a value is empty.
    """
    checked = _checked_update_fields(fields)
    note = find_by_libris_id(store, libris_id)
    if note is None:
        raise BookNotFound(f"No Book Note holds the id {libris_id!r}.")
    # Not stamped into the Intent, for the reason a queued add is not: a date
    # recorded there is a stated one, and would overwrite the one the note has.
    # Sync stamps the day this was asked, only where the note's date is empty.
    stamp = _STATUS_STAMPS.get(str(checked.get("status", "")))
    derived: dict[str, object] = {}
    if stamp and stamp not in checked:
        derived[stamp] = QUEUED_STAMP_DISCLOSURE
    named = libris_id.strip()
    return QueuedUpdate(
        # The live identity the replica resolved, which is what a person would
        # search for. The Intent keeps the one named; sync follows it again.
        libris_id=note.libris_id or named,
        title=note.title,
        authors=note.authors,
        intent_id=intents.record_update(named, checked, note.title),
        derived=derived,
    )


def update_note(path: Path, fields: dict[str, object]) -> UpdateResult:
    """Set fields on a Book Note a Surface already holds.

    The same update as `update_book`, reached by the file rather than by
    identity. `libris status` is handed a note, and resolving it by identity
    meant deriving an id from the note only to hand it straight back - which
    parsed the whole Shelf to find a file it already had (6 to 14 seconds on the
    real Shelf), and when two notes claimed one id, could land on the other of
    them (#75, #125). A write by path cannot reach a different note.

    The caller answers for the path being a Book Note on the Shelf; nothing here
    checks where it leads.

    Args:
        path: The Book Note to write.
        fields: Field names and the values to set them to.

    Returns:
        The updated Book Note, what was written, and anything the Library
        derived.

    Raises:
        BookNotFound: If there is no file at the path, or it stops being the
            file at that path before it is written.
        InvalidFieldValue: If a value is not one the Library defines.
        ValueError: If a field is not the reader's to set, or a value is null.
        FrontmatterUnreadable: If the note's frontmatter cannot be parsed, or
            the file is not UTF-8.
        OSError: If the note is there but cannot be opened - locked,
            read-only, or denied. Nothing is written.
        NoteWriteFailed: If the write failed partway and the note could not be
            put back. It may be damaged.
    """
    return _set_reader_fields(path, fields)


def _set_reader_fields(
    path: Path,
    fields: dict[str, object],
    holding: str | None = None,
    today: date | None = None,
) -> UpdateResult:
    """What an update means, however the note was reached (ADR 0008).

    The one definition of which fields a Surface may set, how a value is
    repaired and judged, and what is stamped and disclosed. Both entry points
    come through here, so resolving a note differently cannot mean updating it
    differently - which is how #97 happened.

    The values are judged before the note is opened, since none of that depends
    on the note. What does - whether a date is already there to keep - is
    decided from the note as read inside the write, so it describes the file the
    write lands in rather than one read a moment earlier (#127 review).

    Args:
        path: The Book Note to write.
        fields: Field names and the values to set them to.
        holding: The identity the note was resolved by, when it was. A file at
            that path that no longer answers for it is a different note, and is
            not written.
        today: The day a status stamps its date with. Today unless given.

    Returns:
        The updated Book Note, what was written, and anything the Library
        derived.

    Raises:
        BookNotFound: If the file is gone, has moved, or no longer holds the
            identity it was resolved by, by the time it is written.
        InvalidFieldValue: If a value is not one the Library defines.
        ValueError: If a field is not the reader's to set, or a value is null.
        FrontmatterUnreadable: If the note's frontmatter cannot be parsed,
            the file is not UTF-8, or a tag change meets tags that are not a
            list. Each is the note's to fix, and a queued change waits for it.
        OSError: If the note is there but cannot be opened - locked,
            read-only, or denied. Nothing is written.
        NoteWriteFailed: If the write failed partway and the note could not be
            put back. It may be damaged.
    """
    written = _checked_update_fields(fields)

    derived: dict[str, object] = {}
    stamp = _STATUS_STAMPS.get(str(fields.get("status", "")))

    # A tag change is not a field: it is applied to the tags the note holds as
    # the write reads them, so it can only touch the tags it names (#269).
    add: list[str] = written.pop(TAG_ADDITIONS, [])  # type: ignore[assignment]
    remove: list[str] = written.pop(TAG_REMOVALS, [])  # type: ignore[assignment]

    def _decide(current: dict[str, object]) -> dict[str, object]:
        if holding is not None:
            held = BookNote(path=path, frontmatter=current)
            if held.libris_id != holding and holding not in held.superseded_ids:
                # The index answered for this path, and something else is there
                # now - a note renamed away and another saved in its place.
                raise NoteMoved(f"No Book Note holds the id {holding!r}.")
        if add or remove:
            try:
                tags = apply_tag_changes(current.get("tags"), add, remove)
            except InvalidFieldValue as exc:
                # The note's tags, not the change asked for: a queued change
                # rejected for it could never be retried once the note is
                # fixed. Unreadable frontmatter is what waits (#270 review).
                raise FrontmatterUnreadable(f"{path.name}: {exc}") from None
            if tags != current.get("tags"):
                written["tags"] = tags
        if stamp and stamp not in fields and not current.get(stamp):
            # Only ever fills an empty field, so re-marking a dated book Read
            # leaves the original date alone. A re-read is not something the
            # Library models.
            derived[stamp] = (today or date.today()).isoformat()
            written[stamp] = derived[stamp]
        return written

    try:
        frontmatter = set_frontmatter_fields(path, _decide)
    except FileNotFoundError:
        # Gone or moved before the write - Obsidian renaming it, or a sync client.
        # Either entry point can lose this race: the index answered for a file
        # that has since moved, or the CLI picked one that has. Nothing was
        # written, so it is a miss (ADR 0003).
        raise NoteMoved(f"No Book Note is at {path.name}.") from None
    # Any other `OSError` - a locked or read-only note - and `NoteWriteFailed`
    # are left to the Surface, which says which happened (#167). Turned into a
    # miss here, a locked note would read as a Book the Library does not hold.

    # The frontmatter the write produced, rather than a read-back: a second read
    # is a second chance for the file to have gone, and would report a write
    # that happened as one that did not.
    return UpdateResult(
        note=BookNote(path=path, frontmatter=frontmatter),
        written=written,
        derived=derived,
    )


def _checked_update_fields(fields: dict[str, object]) -> dict[str, object]:
    """The fields an update writes, repaired and judged, or why it may not.

    One judgement for an update made now and one queued for sync (#177), so a
    remote update is refused for exactly what a local one would be, while the
    person who asked is still there to hear it.

    Raises:
        InvalidFieldValue: If a value is not one the Library defines.
        ValueError: If a field is not the reader's to set, or a value is empty.
    """
    written: dict[str, object] = {}
    for name, value in fields.items():
        if name in TAG_CHANGES:
            written[name] = _checked_tag_change(name, value)
            continue
        if name not in READER_FIELDS:
            raise ValueError(
                f"{name} is not a field this Surface may set. "
                f"Settable fields: {', '.join(sorted(READER_FIELDS))}."
            )
        if value is None or (isinstance(value, (str, list, dict)) and not value):
            # Null is the obvious way to erase a field by accident; the empty
            # string and the empty list are the quiet ones. `consumed_via: []` reaches
            # normalize_field_value and comes back None, and an empty string
            # writes an empty field - both are a clear, arrived at without
            # anyone asking for one. A model that emits any of the three for
            # "leave this alone" would erase a field nobody mentioned.
            #
            # Emptiness is tested by type rather than by truthiness, because a
            # rating of 0 and a False are values a reader can mean.
            raise ValueError(
                f"{name} was given no value. Omit a field to leave it unchanged; "
                f"this call cannot clear one."
            )
        # Repair the shape, then check the repaired value, then write exactly
        # what was checked. Validating first meant judging one value and writing
        # another: `consumed_via: "audiobook"` and `["physical", "EBOOK"]` were both
        # refused although normalization turns them into values the Library
        # defines, while `ensure_frontmatter_fields` repairs that same field on
        # every pass (ADR 0017). The MCP schema never sends those, but this is a
        # service-layer call and its two adapters do not agree on what they send.
        repaired = normalize_field_value(name, value)
        if repaired is None or (
            isinstance(repaired, (str, list, dict)) and not repaired
        ):
            # Normalization can empty a value that arrived non-empty - a medium
            # of unrecognised words comes back None - and that is a clear by
            # another route.
            raise ValueError(
                f"{name} was given {value!r}, which holds no value the Library "
                f"recognises. Omit a field to leave it unchanged."
            )
        validate_field_value(name, repaired)
        written[name] = repaired
    _check_tag_changes_agree(written)
    return written


def _checked_tag_change(name: str, value: object) -> list[str]:
    """The tags a tag change names, judged now, or why it may not run (#269).

    Args:
        name: `add_tags` or `remove_tags`.
        value: The tags as given.

    Returns:
        The tags, trimmed, each once.

    Raises:
        InvalidFieldValue: If a tag is not one the Library will write.
        ValueError: If it names no tag, which asks for nothing.
    """
    if isinstance(value, list) and not value:
        raise ValueError(
            f"{name} was given no tags. Omit it to leave the tags unchanged."
        )
    # No separate template-syntax check (#231): a tag holds no `<`.
    return read_tag_change(name, value)


def _check_tag_changes_agree(fields: dict[str, object]) -> None:
    """Refuse a change that both sets the tags and edits them, or adds and removes one tag.

    Either asks for two things at once, and only the person who asked knows
    which they meant.
    """
    if "tags" in fields and TAG_CHANGES & fields.keys():
        raise ValueError(
            "tags sets the tags whole, and add_tags and remove_tags change them "
            "tag by tag. Give one or the other."
        )
    additions = fields.get(TAG_ADDITIONS)
    removals = fields.get(TAG_REMOVALS)
    if not isinstance(additions, list) or not isinstance(removals, list):
        return
    added = {str(tag).casefold() for tag in additions}
    both = [str(tag) for tag in removals if str(tag).casefold() in added]
    if both:
        raise ValueError(
            f"{', '.join(both)} is both added and removed. Name it in one of "
            "add_tags and remove_tags."
        )


@dataclass
class ShelfExport:
    """An export of the Shelf, and an account of what it could not carry.

    An export is offered as a backup of the irreplaceable part (ADR 0009), so
    anything it leaves out has to be named rather than dropped quietly. Both
    lists are empty on the real 3,073-note Shelf; they exist so that a backup
    which is missing something says so.
    """

    rows: list[dict]
    # Files the Shelf lists that could not be parsed as a Book Note at all, so
    # appear nowhere in `rows`.
    unreadable: list[str] = field(default_factory=list)
    # Notes whose fields were exported but whose body could not be read back:
    # their row carries `"body": None`, which is not the `""` of an empty note.
    bodies_unread: list[str] = field(default_factory=list)


def export_notes(vault_path: Path, include_bodies: bool = True) -> ShelfExport:
    """Every Book Note on the Shelf, in a shape that can be written out (#12).

    Every note is read once to parse its frontmatter, whatever is asked for.
    Asking for bodies reads each file a *second* time, because `BookNote.read`
    keeps the frontmatter and not the text it came from - so `include_bodies`
    halves the reads rather than avoiding them: 8 against 4 on a four-note
    Shelf.

    Args:
        vault_path: The Shelf to export.
        include_bodies: Whether each note's own writing travels with it, at the
            cost of a second read per note. Every note on the real Shelf has a
            body, and ADR 0009 calls that writing the irreplaceable part, so an
            export meant as a backup keeps it.

    Returns:
        One row per readable note - its filename, its frontmatter with dates as
        ISO strings, and its body when asked for - together with every file
        that could not be carried whole. A caller writing a backup reports
        those rather than presenting the export as complete.
    """
    export = ShelfExport(rows=[])
    for path in list_books(vault_path):
        try:
            note = BookNote.read(path)
        except OSError:
            # Listed, then gone or locked before it could be opened.
            # `read_frontmatter` catches only a decoding error, so without this
            # one vanished file aborted the whole export (#144 review).
            note = None
        if note is None:
            export.unreadable.append(path.name)
            continue

        # Frontmatter goes out as read. Dates arrive as the text that spells
        # them (ADR 0030), so there is nothing here `json.dumps` refuses.
        row: dict = {"path": note.path.name, "frontmatter": dict(note.frontmatter)}
        if include_bodies:
            try:
                content = note.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                # Parsed a moment ago, so this is the note moving or being
                # replaced mid-export. The fields are already in hand, so the
                # row still goes out - but with a body of None rather than "",
                # which would pass for a note with nothing written in it.
                row["body"] = None
                export.bodies_unread.append(note.path.name)
            else:
                split = split_frontmatter(content)
                row["body"] = split[1] if split else content
        export.rows.append(row)
    return export


def csv_view(rows: list[dict]) -> list[dict[str, str]]:
    """Flatten exported rows into the spreadsheet view of the Library (#12).

    One column per modelled field, taken from the Library's own vocabulary
    rather than from whatever each note happens to hold, so every row has the
    same columns. Fields a plugin added, and the body, are not columns.

    Shaping lives here rather than in the command so that any Surface can offer
    the same view without re-deriving it (ADR 0008).

    Args:
        rows: Rows from `export_notes`.

    Returns:
        One dict per row, keyed by exactly the modelled fields, every value a
        string: several values joined on "; ", and nothing as "".
    """
    flattened: list[dict[str, str]] = []
    for row in rows:
        fields = row["frontmatter"]
        cells: dict[str, str] = {}
        for name in MODELLED_FIELDS:
            value = fields.get(name)
            if isinstance(value, list):
                # Joined rather than left as a list, which `csv` would write as
                # a Python repr - "['Frank Herbert']" in a cell.
                value = "; ".join(str(item) for item in value)
            cells[name] = "" if value is None else str(value)
        flattened.append(cells)
    return flattened


# The replacement character. It is what a decoder writes when it is handed bytes
# it cannot make sense of, so a note carrying one has already lost the letter
# that was there - the byte is gone, and no amount of reading the file back will
# say whether it was ø, ö or something else (#78).
LOST_CHARACTER = "�"

# Frontmatter fields worth reporting damage in. Deliberately not every field: a
# lost character in `google_books_id` would matter, but the id is what identifies
# the book to repair it, so a damaged one is a different problem.
_DAMAGE_FIELDS = ("title", "authors", "franchise", "referred_by", "categories")


@dataclass
class EncodingDamage:
    """A Book Note that has lost a character, and what could put it back.

    The damage cannot be repaired from the note alone. `LOST_CHARACTER` is what
    survived, not what was there, so the correct spelling has to come from
    somewhere that still knows it - the API, or the reader.
    """

    path: Path
    libris_id: str | None
    google_books_id: str | None
    isbn: str | None
    # Field name to the damaged strings it holds. "filename" and "body" are
    # included alongside the frontmatter fields, because a reader looking at a
    # report does not care which of the three the note keeps them in.
    fields: dict[str, list[str]] = field(default_factory=dict)
    # Whether a repair could be written to it at all: its frontmatter parses to
    # a mapping and the file is UTF-8. A note with no frontmatter reports its
    # damage under the body alone, so without this nothing said it was beyond
    # a repair, and the reader was asked for answers that were then refused
    # (#129 third review).
    writable: bool = True
    # The SHA-256 of the note's bytes when this report was read. A repair is
    # applied only if the note still has those bytes when it is read for
    # writing (#129 fifth review). None for a report built some other way,
    # which is applied unchecked.
    fingerprint: str | None = None

    @property
    def identifier(self) -> str | None:
        """What can be asked for the correct spelling, preferring the volume id.

        A sentinel id is not one. `_not_found_in_google_books_api` records that
        someone already looked and the API does not have this book, and
        `_not_a_book` that it is not one - 41 and 47 notes on this Shelf carry
        them. Read literally they are malformed ids, which Google answers with
        503 rather than 404, so asking costs three retries and a backoff to be
        told what the note already said.

        Returns:
            A Google Books volume id, an ISBN, or None when the note carries
            neither and only a person can say what the letter was.
        """
        volume_id = self.google_books_id
        if volume_id in EXCLUDED_GOOGLE_BOOKS_IDS:
            # The ISBN still stands: a book Google Books has no volume for may
            # be findable by its ISBN.
            volume_id = None
        return volume_id or self.isbn

    @property
    def touches_filename(self) -> bool:
        """Whether repairing this note would mean renaming its file.

        Renaming rewrites the wikilinks that point at a note, which is its own
        piece of work (#78), so a report separates these rather than mixing them
        in with the notes that can be repaired in place.
        """
        return "filename" in self.fields

    @property
    def repairable_in_place(self) -> list[str]:
        """The damaged fields that can be fixed without renaming anything."""
        return sorted(name for name in self.fields if name != "filename")


def _damaged_strings(value: object) -> list[str]:
    """Pick out the strings in a frontmatter value that have lost a character.

    Args:
        value: Whatever the frontmatter held - a string, a list of them, or
            something else entirely.

    Returns:
        The damaged strings, or an empty list when the value holds none.
    """
    if isinstance(value, str):
        return [value] if LOST_CHARACTER in value else []
    if isinstance(value, list):
        return [
            item for item in value if isinstance(item, str) and LOST_CHARACTER in item
        ]
    return []


def _raw_frontmatter_value(text: str, key: str) -> str | None:
    """Read one top-level scalar out of frontmatter that will not parse as YAML.

    Deliberately naive: it looks for the key at the start of a line and takes
    the rest of it. That is enough for the identifiers, which are short scalars
    every note writes on one line, and it is the only thing available when the
    block as a whole cannot be parsed. It is not a YAML parser and must not grow
    into one - anything needing more than this should be reading `frontmatter`.

    Args:
        text: The raw frontmatter text, or "" when the note parsed normally.
        key: The top-level key to read.

    Returns:
        The value with any surrounding quotes removed, or None when the key is
        absent or names nothing. Indented keys are ignored: a nested `isbn:` is
        not the note's own.
    """
    prefix = f"{key}:"
    for line in text.splitlines():
        if not line.startswith(prefix):
            continue
        return line[len(prefix) :].strip().strip("\"'") or None
    return None


# What a check may recover from frontmatter that will not parse. Scalars only,
# each written on one line by every note on the Shelf. A list cannot be read
# this way, so `authors` is deliberately absent: reporting no authors is honest
# where guessing at them is not.
_RECOVERABLE_SCALARS = ("libris_id", "title", "isbn", "google_books_id")


@dataclass
class _ShelfFile:
    """One file on the Shelf, in the parts a check can look at.

    A damaged note is the point of these checks, so this reads what it can
    rather than what it should be able to. Every check reads through here, so
    two of them cannot end up disagreeing about whether a note exists - which is
    how a collision involving an unparseable note went unreported (#75).
    """

    path: Path
    # The parsed mapping, or empty when there is none to parse.
    frontmatter: dict
    # The raw frontmatter text, but only when it would not parse to a mapping.
    # Empty otherwise, so a caller cannot read the same field from both.
    unparsed_frontmatter: str
    body: str
    # The file is not UTF-8, and was read with each undecodable byte replaced.
    # Its replacement characters are this reader's, not damage in the note: the
    # bytes are intact on disk, so a check for lost characters must not count
    # them.
    not_utf8: bool = False
    # The frontmatter parsed to a mapping - of any size. Kept apart from
    # `frontmatter` itself, which is empty both for a note with no frontmatter
    # and for one whose frontmatter is the empty mapping `{}`; only the second
    # can be written to (#129 fourth review).
    has_mapping: bool = False
    # The SHA-256 of the bytes read, so a repair decided from this reading can
    # prove the note has not changed before writing it (#129 fifth review).
    fingerprint: str = ""
    # The file is on the Shelf but could not be read - locked, denied, or a
    # failing disk - so nothing about its contents is known (#167).
    unreadable: bool = False

    def value(self, key: str) -> object:
        """Read a frontmatter field, whether or not the block parsed.

        Args:
            key: The frontmatter key to read.

        Returns:
            The parsed value when there is one, otherwise the raw text of that
            line, otherwise None.
        """
        if self.frontmatter:
            return self.frontmatter.get(key)
        return _raw_frontmatter_value(self.unparsed_frontmatter, key)

    def as_frontmatter(self) -> dict:
        """The best mapping available, for a check that needs a `BookNote`.

        Building a `BookNote` from `frontmatter` alone reads a damaged note as
        holding nothing: no title, no ISBN. That is not merely incomplete, it
        inverts an answer - two notes that plainly name one ISBN were reported
        as naming different books, and `doctor` recommended re-minting an id
        where merging was right.

        Recovering only scalars is the whole of what raw text can honestly give.
        A list - `authors` - cannot be read from one line, so a damaged note
        reports no authors rather than a guess at them.

        Returns:
            The parsed frontmatter when the block parsed, otherwise whichever of
            the identifying scalars the raw text states outright.
        """
        if self.frontmatter or not self.unparsed_frontmatter:
            return self.frontmatter

        recovered: dict = {}
        for key in _RECOVERABLE_SCALARS:
            found = _raw_frontmatter_value(self.unparsed_frontmatter, key)
            if found is not None:
                recovered[key] = found
        return recovered


def _read_shelf(
    vault_path: Path, load: Callable[[str], Any] = load_book_frontmatter
) -> Iterator["_ShelfFile"]:
    """Read every file on the Shelf, damaged ones included (ADR 0028).

    `index_for` cannot be used for this. It drops a note whose frontmatter will
    not parse - `BookNote.read` returns None - which is right for a Library
    query and wrong for a check whose subject is damage. A collision involving
    an unparseable note went unreported for exactly that reason.

    Args:
        vault_path: The Shelf to read.
        load: What reads a note's frontmatter text into its fields. The Book
            Note loader; `migrate osk` passes plain YAML instead, as it reads
            notes from before the loader's vocabulary (ADR 0038).

    Yields:
        One `_ShelfFile` per file, in the order `list_books` gives.
    """
    # Not re-sorted here. `list_books` already fixes the order, and sorting its
    # `Path`s again would reintroduce the platform difference it removes.
    for path in list_books(vault_path):
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            # Listed, then gone before it was read - Obsidian renaming it, or a
            # sync client. The Shelf no longer holds it, and one moved note must
            # not stop `doctor` for the rest (#127 review).
            continue
        except OSError:
            # There, but locked or denied. Not skipped as a vanished note is: the
            # Shelf still holds it, and a check that never read it would call it
            # sound. Raised, it stopped `doctor` for every note (#167).
            yield _ShelfFile(path, {}, "", "", unreadable=True)
            continue

        fingerprint = hashlib.sha256(raw).hexdigest()

        # Decoded from the one read. Reading again to decode leniently was a
        # second chance for the file to vanish or be replaced (#127 review).
        try:
            content = raw.decode("utf-8")
            not_utf8 = False
        except UnicodeDecodeError:
            # Decoded anyway, with each undecodable byte replaced, rather than
            # raised. Raised, one such file stopped `doctor` for the whole Shelf
            # (#127 review) - and a note nothing else can read is exactly what
            # this reader is for. Its ASCII survives, `libris_id` included, so
            # a collision it is part of is still found.
            content = raw.decode("utf-8", errors="replace")
            not_utf8 = True
        # The same line endings `read_text` would have produced, so nothing
        # below sees a stray carriage return it did not see before.
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        split = split_frontmatter(content)

        if split is None:
            unterminated = unterminated_frontmatter(content)
            if unterminated is not None:
                # A block was opened and never closed. There is no principled
                # place to end it, so everything after the fence is treated as
                # the frontmatter its author meant to write. That is a guess
                # about a malformed file, but a better one than calling it all
                # body: a note like this states its `libris_id` on the second
                # line, and reading it as prose lost the collision it was in.
                yield _ShelfFile(
                    path, {}, unterminated, "", not_utf8, fingerprint=fingerprint
                )
                continue

            # No fence at all, so the whole file is body - the same answer
            # `merge._extract_body_content` gives.
            yield _ShelfFile(path, {}, "", content, not_utf8, fingerprint=fingerprint)
            continue

        try:
            parsed = load(split[0])
        except yaml.YAMLError:
            parsed = None

        if isinstance(parsed, dict):
            yield _ShelfFile(
                path,
                parsed,
                "",
                split[1],
                not_utf8,
                has_mapping=True,
                fingerprint=fingerprint,
            )
        else:
            # The block is there but nothing reads it as a mapping, so there are
            # no fields to look through and the raw text is all a check has.
            yield _ShelfFile(
                path, {}, split[0], split[1], not_utf8, fingerprint=fingerprint
            )


def find_encoding_damage(vault_path: Path) -> list[EncodingDamage]:
    """Find every Book Note that has lost a character to a bad decode.

    Reads and reports; writes nothing and asks nothing of the network. What the
    correct spelling should be is deliberately not decided here - that needs the
    API or a person, and proposing a name for an author without checking is the
    silent wrongness ADR 0003 refuses.

    The body is searched as well as the frontmatter. On this Shelf every damaged
    body line is machine-written - a rendered `# Title` heading or a description
    callout from the API - rather than a reader's own prose, but the report says
    where the damage is and lets a person judge that rather than assuming it.

    A note that cannot be read is searched anyway, in the shape it can be. With
    no frontmatter block the whole file counts as body; with a block whose YAML
    will not parse, the raw frontmatter text is searched line by line, because
    there are no fields to look through. Neither is hypothetical carelessness:
    a file nothing can parse is where a lost character is most likely to be,
    and skipping it would have made the report quietest exactly where it should
    be loudest.

    Args:
        vault_path: The Shelf to inspect.

    Returns:
        One entry per affected note, ordered by filename. Notes that have lost
        nothing are left out entirely.
    """
    return _encoding_damage_in(_read_shelf(vault_path))


def _encoding_damage_in(files: Iterable["_ShelfFile"]) -> list[EncodingDamage]:
    """Find the lost characters among already-read Shelf files.

    Args:
        files: What `_read_shelf` yielded.

    Returns:
        One entry per affected note.
    """
    damaged: list[EncodingDamage] = []

    for shelf_file in files:
        path = shelf_file.path
        frontmatter = shelf_file.frontmatter
        unparsed_frontmatter = shelf_file.unparsed_frontmatter
        body = shelf_file.body
        fields: dict[str, list[str]] = {}

        # Checked for every file, whatever its contents are encoded as. A
        # filename is not decoded by this reader, so a lost character in one is
        # real damage wanting a rename - and a note can have that and be saved in
        # another encoding too (#127 review).
        if LOST_CHARACTER in path.name:
            fields["filename"] = [path.name]

        # The contents are searched only when they decoded cleanly. In a file
        # that is not UTF-8, every replacement character was put there by
        # reading it and the letters are still on disk; reported as lost, they
        # would send a person to the API for a spelling the file already holds.
        search_contents = not shelf_file.not_utf8

        for name in _DAMAGE_FIELDS if search_contents else ():
            found = _damaged_strings(frontmatter.get(name))
            if found:
                fields[name] = found

        # Named apart from the fields above, because it says something different:
        # not "the title lost a character" but "this frontmatter cannot be read,
        # and these lines of it have lost one".
        unparsed_lines = [
            line.strip()
            for line in unparsed_frontmatter.splitlines()
            if search_contents and LOST_CHARACTER in line
        ]
        if unparsed_lines:
            fields["frontmatter (unparseable)"] = unparsed_lines

        # Reported line by line rather than whole: a body is the longest thing a
        # note holds, and a reader checking 41 of them wants the line.
        body_lines = [
            line.strip()
            for line in body.splitlines()
            if search_contents and LOST_CHARACTER in line
        ]
        if body_lines:
            fields["body"] = body_lines

        if not fields:
            continue

        note = BookNote(path=path, frontmatter=frontmatter)

        # A note whose YAML will not parse still states its identifiers in plain
        # sight, and they are what decides whether the damage can be repaired
        # from the API or needs a reader. Reporting such a note as unidentifiable
        # because the block as a whole would not parse gets that backwards, and
        # would have sent a person to look up a book whose volume id is written
        # on the line above the damage.
        google_books_id = frontmatter.get("google_books_id") or _raw_frontmatter_value(
            unparsed_frontmatter, "google_books_id"
        )
        # Text, as the client needs it. Older notes can carry an id YAML reads as
        # a number, which reached URL quoting and raised TypeError - an error
        # `repair` does not catch, so one such note ended the run (#129 fifth
        # review).
        if google_books_id is None or isinstance(google_books_id, bool):
            google_books_id = None
        else:
            google_books_id = str(google_books_id).strip() or None
        isbn = note.isbn or read_isbn(
            _raw_frontmatter_value(unparsed_frontmatter, "isbn")
        )

        damaged.append(
            EncodingDamage(
                path=path,
                libris_id=note.libris_id
                or _raw_frontmatter_value(unparsed_frontmatter, "libris_id"),
                google_books_id=google_books_id,
                isbn=isbn,
                fields=fields,
                writable=shelf_file.has_mapping and not shelf_file.not_utf8,
                fingerprint=shelf_file.fingerprint or None,
            )
        )

    return damaged


def fits_lost_characters(damaged: str, candidate: str) -> bool:
    """Whether a candidate string is the damaged one with its letters restored.

    The test a proposal has to pass before anyone is offered it. `S?ren
    Kierkegaard` may be repaired to `Søren Kierkegaard`, because the two agree
    everywhere the file still knows what it held; `Anne Kierkegaard` is a
    different name and is not offered, however plausible the volume looks.

    A replacement character stands for one character that could not be decoded,
    which may have been written as one or two of them - the bytes of `ø` in
    UTF-8 read as Latin-1 are two characters, and both decode paths this Shelf
    has seen produce one or two replacements per lost letter.

    Args:
        damaged: The string as the note holds it, carrying `LOST_CHARACTER`.
        candidate: The string the API offers.

    Returns:
        True when the candidate agrees with everything the damaged string still
        states, and differs only where a character was lost.
    """
    if LOST_CHARACTER not in damaged or LOST_CHARACTER in candidate:
        return False
    pattern = ".{1,2}".join(re.escape(part) for part in damaged.split(LOST_CHARACTER))
    return re.fullmatch(pattern, candidate, re.DOTALL) is not None


@dataclass
class FieldRepair:
    """One damaged string and what it should be."""

    field: str
    damaged: str
    proposed: str
    # Which of the identical damaged strings in this field this answer is for,
    # counting from zero in the order the report lists them - skipped ones
    # included. Two authors or two lines can lose the same character in the
    # same place and still mean different things, and an answer matched by text
    # alone landed on the first of them (#129 second review).
    occurrence: int = 0


@dataclass
class EncodingRepair:
    """What could be put back into one note, and from where.

    Nothing here is written until a person says so (#78). The Library cannot
    tell `S?ren` from Søren, Sören or Suren on its own, so it asks the volume
    the note already names and offers the answer.
    """

    damage: EncodingDamage
    # The volume the note names, when one could be fetched. Usually there is
    # nothing useful in it: measured against the real Shelf, the volumes account
    # for 3 of 57 damaged strings, so most repairs are the reader's own (#78).
    source: BookCandidate | None = None
    fields: list[FieldRepair] = field(default_factory=list)
    body: list[FieldRepair] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        """Whether the API offered nothing that fits the damage."""
        return not self.fields and not self.body

    @property
    def unrepaired(self) -> list[str]:
        """Damaged strings nothing here can put back, filenames aside.

        A person deserves to know which damage a repair leaves behind rather
        than discovering it in the next report.
        """
        # Keyed by field, text and occurrence. A title and an author can hold
        # the same damaged string (#129 second review), and so can two authors -
        # repairing the second twin said nothing about the first (#129 fourth
        # review).
        offered = {
            (repair.field, repair.damaged, repair.occurrence)
            for repair in self.fields + self.body
        }
        left: list[str] = []
        for name, values in self.damage.fields.items():
            if name == "filename":
                continue
            seen: dict[str, int] = {}
            for value in values:
                occurrence = seen.get(value, 0)
                seen[value] = occurrence + 1
                if (name, value, occurrence) not in offered:
                    left.append(value)
        return left


def accept_correction(damaged: str, typed: str) -> str | None:
    """Whether what a reader typed can stand as the repaired string.

    The reader is the authority on a letter no source holds - measured against
    the real Shelf, the API accounts for 3 of 57 damaged strings, and the rest
    are obvious to a person and to nobody else (#78). So this refuses only what
    cannot be a repair, rather than judging the spelling.

    Args:
        damaged: The string as the note holds it.
        typed: What the reader typed, or an empty answer to skip it.

    Returns:
        The corrected string, or None when nothing should be written: an empty
        answer, one that changes nothing, or one still carrying a replacement
        character - which would write the damage back.
    """
    corrected = typed.strip()
    if not corrected or corrected == damaged:
        return None
    if LOST_CHARACTER in corrected:
        return None
    return corrected


def _proposed_field_repairs(
    damage: EncodingDamage, source: BookCandidate
) -> list[FieldRepair]:
    """Match each damaged frontmatter string against what the volume says.

    Only `title` and `authors` are proposed: they are what the API speaks for.
    A `referred_by` is the reader's own record of who recommended the book, and
    no volume knows it.

    Args:
        damage: The note's damage, as reported.
        source: The volume the note names.

    Returns:
        One repair per damaged string the volume can account for.
    """
    repairs: list[FieldRepair] = []

    # Numbered here, in report order, rather than left for a Surface to number:
    # a proposal applied as it stands must name each twin, or the first is
    # repaired twice and the second not at all (#129 third review).
    for name in ("title", "authors"):
        seen: dict[str, int] = {}
        candidates = [source.title] if name == "title" else source.authors
        for value in damage.fields.get(name, []):
            occurrence = seen.get(value, 0)
            seen[value] = occurrence + 1
            for candidate in candidates:
                if candidate and fits_lost_characters(value, candidate):
                    repairs.append(FieldRepair(name, value, candidate, occurrence))
                    break

    return repairs


def _proposed_body_repairs(
    damage: EncodingDamage, source: BookCandidate
) -> list[FieldRepair]:
    """Match each damaged body line against what the volume says.

    Both shapes this Shelf holds are machine-written: the `# Title` heading
    rendered from the title, and the description callout the API supplied. A
    line of the reader's own prose is never matched, because nothing here can
    speak for it - it is reported as unrepaired instead.

    Args:
        damage: The note's damage, as reported.
        source: The volume the note names.

    Returns:
        One repair per damaged line the volume can account for.
    """
    repairs: list[FieldRepair] = []
    if not damage.fields.get("body"):
        return repairs

    # Which lines the Library wrote is decided from where they sit in the note,
    # not from their text. A reader's own `# ...` heading or `> ...` quotation
    # can read exactly like a generated one, and offering it the volume's text
    # as the default would replace their words at a keystroke (#129 reviews).
    try:
        split = split_frontmatter(damage.path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return repairs
    if split is None:
        return repairs
    frontmatter_yaml, body = split

    try:
        data = load_book_frontmatter(frontmatter_yaml)
    except yaml.YAMLError:
        data = None
    title = data.get("title") if isinstance(data, dict) else None
    # The generated heading is the title written as a heading. Opening the note
    # does not make a heading one: a reader can open with their own (#129 third
    # review).
    generated_heading = (
        title_heading(title.strip())
        if isinstance(title, str) and title.strip()
        else None
    )

    lines = body.splitlines()
    opening = next((index for index, line in enumerate(lines) if line.strip()), None)
    callout = description_callout_lines(body)
    volume_lines = (source.description or "").splitlines()

    # Walked in order, numbering each damaged line the way the report lists
    # them, so every proposal names the occurrence it is for.
    seen: dict[str, int] = {}
    for index, raw in enumerate(lines):
        line = raw.strip()
        if LOST_CHARACTER not in line:
            continue
        occurrence = seen.get(line, 0)
        seen[line] = occurrence + 1

        if index == opening and line == generated_heading:
            if source.title and fits_lost_characters(line[1:].strip(), source.title):
                repairs.append(
                    FieldRepair("body", line, title_heading(source.title), occurrence)
                )
            continue

        if index not in callout or not line.startswith(">"):
            continue
        quoted = line[1:].strip()
        for candidate in volume_lines:
            if fits_lost_characters(quoted, candidate.strip()):
                repairs.append(
                    FieldRepair("body", line, f"> {candidate.strip()}", occurrence)
                )
                break

    return repairs


def propose_encoding_repair(
    damage: EncodingDamage, client: GoogleBooksClient | None = None
) -> EncodingRepair | None:
    """Ask the volume a damaged note names what its letters should be.

    Reads the API and nothing else; it writes nothing. The proposal is offered
    to a person, because no rule can tell which letter a replacement character
    ate and guessing at an author's name is the silent wrongness ADR 0003
    refuses.

    Args:
        damage: One note's damage, from `find_encoding_damage`.
        client: The Google Books client to ask.

    Returns:
        What the volume can put back, or None when the note names no identifier
        or the API has no such volume. An `EncodingRepair` whose `is_empty` is
        true means the volume answered but agreed with nothing damaged - a
        different book, or a spelling that moved on.

    Raises:
        httpx.HTTPStatusError: If the API failed for a reason other than the
            volume being absent.
        httpx.RequestError: If the request could not be made.
    """
    if damage.identifier is None:
        return None

    client = client or GoogleBooksClient()
    volume_id = damage.google_books_id
    if volume_id and volume_id not in EXCLUDED_GOOGLE_BOOKS_IDS:
        source = client.get_volume(volume_id)
    else:
        # A sentinel id reaches here only when the note also names an ISBN,
        # because `identifier` refuses it above. Asking for the sentinel itself
        # is a malformed lookup: three retries and a backoff to be told what the
        # note already recorded.
        found = client.search(f"isbn:{damage.isbn}")
        source = found[0] if found else None

    if source is None:
        return None

    return EncodingRepair(
        damage=damage,
        source=source,
        fields=_proposed_field_repairs(damage, source),
        body=_proposed_body_repairs(damage, source),
    )


def _nth_match(entries: list[object], target: str, occurrence: int) -> int | None:
    """The position of the given occurrence of a value in a list, if it is there.

    Args:
        entries: The list as the note holds it.
        target: The value to find.
        occurrence: Which match, counting from zero.

    Returns:
        Its index, or None when the list holds fewer matches than that.
    """
    seen = 0
    for index, entry in enumerate(entries):
        if entry == target:
            if seen == occurrence:
                return index
            seen += 1
    return None


def apply_encoding_repair(repair: EncodingRepair) -> int:
    """Write one confirmed repair, frontmatter and body together.

    Called only after a person has said yes to this note's proposal. The
    filename is deliberately untouched: renaming rewrites the wikilinks pointing
    at a note, which is its own piece of work (#78).

    Args:
        repair: The proposal a person confirmed.

    Returns:
        How many damaged strings were replaced. Zero when nothing was written:
        the proposal was empty, or the note had changed by the time it was read
        for writing (#129 fifth review) - an edit landing in the moment between
        that read and the write is not caught (#129 sixth review). Fewer than
        the answers given when some
        name a string the note does not hold - counting the answers instead
        reported repairs that never happened (#129 second review).

    Raises:
        BookNotFound: If the note is gone, or moved, by the time it is written.
        FrontmatterUnreadable: If its frontmatter cannot be parsed.
    """
    if repair.is_empty:
        return 0

    applied = 0

    def _decide(
        current: dict[str, object], body: str
    ) -> tuple[dict[str, object], str | None]:
        nonlocal applied
        applied = 0
        changes: dict[str, object] = {}

        # Every list field is corrected element by element - authors and categories
        # alike. Only authors was handled as a list, so a genre answer compared
        # a string to a list, matched nothing, and was dropped (#129 second
        # review). Positions come from the list as the note holds it now, so an
        # entry edited since the report is not replaced by a stale answer.
        originals: dict[str, list[object]] = {}
        working: dict[str, list[object]] = {}

        for item in repair.fields:
            value = current.get(item.field)
            if isinstance(value, list):
                original = originals.setdefault(item.field, list(value))
                entries = working.setdefault(item.field, list(value))
                # Occurrence numbers name entries in the note as reported; the
                # fingerprint checked by `edit_note` guarantees this is that note.
                index = _nth_match(original, item.damaged, item.occurrence)
                # Checked against the working copy too, so two answers naming the
                # same occurrence cannot both apply and both be counted.
                if index is not None and entries[index] == item.damaged:
                    entries[index] = item.proposed
                    applied += 1
            elif (
                item.occurrence == 0
                and item.field not in changes
                and value == item.damaged
            ):
                # A scalar - including an author written as a bare string, which
                # keeps its shape rather than becoming a list.
                changes[item.field] = item.proposed
                applied += 1

        for name, entries in working.items():
            if entries != originals[name]:
                changes[name] = entries

        new_body: str | None = None
        if repair.body:
            # Each answer is for one damaged line: the given occurrence of that
            # text in the order the report lists them, skipped ones included.
            # Queued by text alone, skipping the first of two identical lines put
            # the second's answer on the first (#129 second review).
            wanted = {
                (item.damaged, item.occurrence): item.proposed for item in repair.body
            }
            seen: dict[str, int] = {}

            repaired_lines = []
            for line in body.splitlines(keepends=True):
                content = line.rstrip("\r\n")
                ending = line[len(content) :]
                key = content.strip()
                if LOST_CHARACTER not in key:
                    repaired_lines.append(line)
                    continue

                occurrence = seen.get(key, 0)
                seen[key] = occurrence + 1
                proposed = wanted.get((key, occurrence))
                if proposed is None:
                    repaired_lines.append(line)
                    continue

                # Only the text changes. The indentation made that line a code
                # block or a nested quote, and losing it changes what the note
                # renders - the damage #99 fixed once already.
                lead = content[: len(content) - len(content.lstrip())]
                trail = content[len(content.rstrip()) :]
                repaired_lines.append(lead + proposed + trail + ending)
                applied += 1

            rebuilt = "".join(repaired_lines)
            if rebuilt != body:
                new_body = rebuilt

        return changes, new_body

    try:
        edit_note(
            repair.damage.path, _decide, expected_sha256=repair.damage.fingerprint
        )
    except FileNotFoundError:
        raise BookNotFound(f"No Book Note is at {repair.damage.path.name}.") from None
    except NoteChanged:
        # The note is not the one the answers were given against. Every check
        # narrower than this one - counts, then damaged sequences - met an edit
        # it could not see, and each let an answer land on a string the reader
        # never answered for (#129 third, fourth and fifth reviews).
        return 0
    return applied


class IsbnAgreement(Enum):
    """Whether the notes contesting an identity name the same book (ADR 0029).

    UNKNOWN is not a shade of DIFFERENT. A note carrying no ISBN says nothing
    about which book it is, and a report that treats silence as disagreement
    would send someone to re-mint an id for two copies of one book.
    """

    SAME = "same"
    DIFFERENT = "different"
    UNKNOWN = "unknown"


@dataclass
class IdCollision:
    """Book Notes that claim one identity, and what distinguishes them.

    ADR 0001 makes the Libris ID what identifies a note across replicas. Two
    notes holding one is not untidiness: `find_by_libris_id` returns the first of
    them by filename, so an Intent naming that id applies to that book whichever
    one the person meant, and sync pushes both under one identity and keeps
    whichever arrived last.
    """

    libris_id: str
    notes: list[BookNote] = field(default_factory=list)

    @property
    def titles(self) -> list[str]:
        """What each colliding note calls itself, for telling them apart."""
        return [note.title or "(untitled)" for note in self.notes]

    @property
    def isbn_agreement(self) -> "IsbnAgreement":
        """What the colliding notes' ISBNs say about whether they are one book.

        Three answers rather than two, because a boolean cannot tell "these name
        different books" from "one of these names no book at all", and reporting
        the second as the first states more than is known - which is the thing
        ADR 0003 refuses.

        A fact rather than a recommendation, but the one that most often decides
        which repair is right: notes agreeing on an ISBN are usually one book
        copied and lightly edited, where merging is the answer; notes naming
        different ones are two books that ended up sharing an identity, where
        re-minting is. Which it is remains a person's call.
        """
        isbns = {note.isbn for note in self.notes}
        if None in isbns:
            return IsbnAgreement.UNKNOWN
        if len(isbns) == 1:
            return IsbnAgreement.SAME
        return IsbnAgreement.DIFFERENT


def find_id_collisions(vault_path: Path) -> list[IdCollision]:
    """Find Libris IDs that more than one Book Note claims.

    Reads and reports; nothing is written and nothing is merged. What to do
    about a collision depends on whether the notes describe one book, which the
    Library cannot tell from the identity alone - so it offers rather than
    decides, as with a duplicate Book (ADR 0003).

    A note carrying no id at all is not a collision. It is a different problem,
    and `ensure_frontmatter_fields` already mints one.

    Args:
        vault_path: The Shelf to inspect.

    Returns:
        One entry per contested id, ordered by id, each holding the notes that
        claim it in filename order. Ids held by exactly one note - which is all
        but one of the 3,062 on the real Shelf - are left out.
    """
    return _id_collisions_in(_read_shelf(vault_path))


def _id_collisions_in(files: Iterable["_ShelfFile"]) -> list[IdCollision]:
    """Find the contested identities among already-read Shelf files.

    Args:
        files: What `_read_shelf` yielded.

    Returns:
        One entry per contested id.
    """
    by_id: dict[str, list[BookNote]] = {}
    for shelf_file in files:
        identity = shelf_file.value("libris_id")
        if not isinstance(identity, str) or not identity.strip():
            continue
        note = BookNote(path=shelf_file.path, frontmatter=shelf_file.as_frontmatter())
        by_id.setdefault(identity.strip(), []).append(note)

    return [
        IdCollision(libris_id=identity, notes=sorted(notes, key=lambda n: n.path.name))
        for identity, notes in sorted(by_id.items())
        if len(notes) > 1
    ]


@dataclass
class ShelfReport:
    """Everything `doctor` found, from one pass over the Shelf."""

    collisions: list[IdCollision] = field(default_factory=list)
    encoding_damage: list[EncodingDamage] = field(default_factory=list)
    # Notes that are not UTF-8 text. Nothing else in Libris can read them - the
    # index treats them as unparseable - so this is the one place they surface.
    not_utf8: list[Path] = field(default_factory=list)
    # Notes that could not be read, so no check above has seen them (#167).
    unreadable: list[Path] = field(default_factory=list)

    @property
    def is_clean(self) -> bool:
        """Whether nothing found anything worth a person's attention."""
        return not (
            self.collisions or self.encoding_damage or self.not_utf8 or self.unreadable
        )


def inspect_shelf(vault_path: Path) -> ShelfReport:
    """Run every check over the Shelf, reading it once.

    Each check is also available on its own, and each reads the Shelf itself
    when called that way. Running them separately meant reading 3,063 files
    twice and took nine seconds where one pass takes half that, so anything
    running all of them - which is `doctor` - comes through here.

    Args:
        vault_path: The Shelf to inspect.

    Returns:
        What every check found. Reads and reports; writes nothing.
    """
    files = list(_read_shelf(vault_path))
    return ShelfReport(
        collisions=_id_collisions_in(files),
        encoding_damage=_encoding_damage_in(files),
        not_utf8=[shelf_file.path for shelf_file in files if shelf_file.not_utf8],
        unreadable=[shelf_file.path for shelf_file in files if shelf_file.unreadable],
    )


@dataclass
class TwoBooksRecord:
    """What recording a pair as two books wrote.

    Attributes:
        written: The notes that gained an entry. Empty when both already held
            one, which is not a failure: the pair was settled before.
        one_sided: Why the second note was not written, when it was not, as a
            clause without closing punctuation. The pair is still settled -
            either side's record is read as enough - but only one note says so.
        damaged: The second note, when writing it failed partway and it could
            not be put back. Nothing more should be done to it this run.
    """

    written: list[Path] = field(default_factory=list)
    one_sided: str | None = None
    damaged: Path | None = None


class NotTwoNotes(ValueError):
    """A pair to record as two books is not two notes with identities."""


def _add_distinct_from(note: BookNote, other_id: str) -> bool:
    """Add one identity to a note's `distinct_from`, if the note is still itself.

    The note is checked inside the write, through the handle that writes it, so
    a file replaced at that path since it was read - a different book, carrying
    a different identity - is refused rather than told it is distinct from
    something it was never compared with.

    Args:
        note: The note as it was read. Its path is written.
        other_id: The Libris ID of the other book.

    Returns:
        True when the note was written; False when it already said so.

    Raises:
        NoteChanged: If the file at that path no longer answers for the note's
            Libris ID. Nothing is written.
        FileNotFoundError: If the note is gone. It is never recreated.
        FrontmatterUnreadable: If its frontmatter cannot be parsed.
    """
    wrote = False

    def _decide(data: dict, _body: str) -> tuple[dict, None]:
        nonlocal wrote
        now = BookNote(path=note.path, frontmatter=data)
        if note.libris_id not in now.identities:
            raise NoteChanged(
                f"{note.path.name} is no longer the note that was compared."
            )
        held = now.distinct_from
        if other_id in held:
            return {}, None
        wrote = True
        return {DISTINCT_FROM_FIELD: [*held, other_id]}, None

    edit_note(note.path, _decide)
    return wrote


def record_two_books(first: BookNote, second: BookNote) -> TwoBooksRecord:
    """Record on both notes that they are two different books (#142).

    `libris duplicates` recomputes its candidates on every run and has no memory
    of an answer, so a pair someone settled as two books came back every time.
    The answer is written where the books are, keyed by Libris ID - the only
    thing that survives a rename and, through `superseded_ids`, a merge
    (ADR 0014). A title or a path would not.

    Both notes are written, so reading either one shows the pair is settled.

    Args:
        first: One note of the pair, as read.
        second: The other.

    Returns:
        What was written.

    Raises:
        NotTwoNotes: If the two are one file, either has no Libris ID to
            record against, or they answer for an identity in common.
        NoteChanged: If the first note is no longer the one that was read.
            Nothing is written.
        FileNotFoundError: If the first note is gone. Nothing is written.
        OSError: If the first note cannot be written for any other reason -
            locked, read-only. Nothing is written.
        FrontmatterUnreadable: If the first note's frontmatter cannot be
            parsed. Nothing is written.
        NoteWriteFailed: If writing the first note failed partway and it could
            not be put back. It may be damaged; the second is not written.
    """
    check_two_books(first, second)

    record = TwoBooksRecord()
    if _add_distinct_from(first, second.libris_id):
        record.written.append(first.path)

    # The first write stands whatever happens here: either side's record settles
    # the pair, so a failure now leaves it settled, and says that only one note
    # carries it rather than reporting nothing recorded.
    try:
        if _add_distinct_from(second, first.libris_id):
            record.written.append(second.path)
    except (NoteChanged, OSError, FrontmatterUnreadable) as exc:
        # OSError, not only FileNotFoundError: a locked or read-only note is as
        # unwritable as a missing one, and raising here would report a failure
        # after the first note had already settled the pair (#164 review).
        # Without its closing period: both readers punctuate after it, and the
        # messages of NoteChanged and FrontmatterUnreadable end in one (#166
        # third review).
        record.one_sided = f"{second.path.name} was not written: {exc}".rstrip(".")
    except NoteWriteFailed as exc:
        # The pair is settled by the first note all the same, but the second
        # was not left as it was (#166 review).
        record.one_sided = str(exc).rstrip(".")
        record.damaged = second.path
    return record


def check_two_books(first: BookNote, second: BookNote) -> None:
    """Refuse a pair that cannot be recorded as two books, writing nothing.

    Apart from `record_two_books` so a dry run can ask the same questions. A
    preview that skipped them reported pairs as recordable that the real run
    then refused (#164 second review).

    Args:
        first: One note of the pair, as read.
        second: The other.

    Raises:
        NotTwoNotes: If the two are one file, either has no Libris ID to
            record against, or they answer for an identity in common.
    """
    if first.path == second.path:
        raise NotTwoNotes(f"{first.path.name} is one note, not two.")
    for note in (first, second):
        if note.libris_id is None:
            raise NotTwoNotes(
                f"{note.path.name} has no Libris ID to record against. "
                "Run `libris cleanup` to mint one."
            )
    # Two files can claim one identity (#75). Recorded as two books, each would
    # name that shared id - a record pointing back at itself, which settles
    # every other pair that answers for the id too (#164 review).
    shared = first.identities & second.identities
    if shared:
        raise NotTwoNotes(
            f"{first.path.name} and {second.path.name} both answer for "
            f"{', '.join(sorted(shared))}, so neither can name the other. "
            "`libris doctor` shows the collision."
        )


class DecisionStatus(Enum):
    """What became of one decision from an exported review."""

    MERGED = "merged"
    WOULD_MERGE = "would_merge"
    RECORDED = "recorded"
    WOULD_RECORD = "would_record"
    SKIPPED = "skipped"
    CONFLICTED = "conflicted"
    DRIFTED = "drifted"


@dataclass
class DecisionOutcome:
    """The result of applying one decision, and a line explaining it."""

    status: DecisionStatus
    detail: str


def failed_note_name(exc: OSError, fallback: str) -> str:
    """The name of the note an `OSError` was raised for, or `fallback`.

    Args:
        exc: The error, which names the file it failed on when the OS said.
        fallback: What to call the note when it did not.

    Returns:
        The note's file name, or `fallback`.
    """
    return Path(exc.filename).name if exc.filename else fallback


def could_not_access(exc: OSError, fallback: str) -> str:
    """Say that a note is there but could not be read or written, and why.

    For an `OSError` that is not a `FileNotFoundError`, which every per-note
    handler caught and nothing else did (#167). Most are a lock, a read-only
    file or a permission, but a write that ran out of disk and was put back
    raises one too, so the cause is only suggested when the error is a
    `PermissionError` - it is not asserted otherwise (#168 review). One sentence
    for every Surface, so the CLI and an agent are told the same thing.

    Args:
        exc: The error, which names the file it failed on when the OS said.
        fallback: What to call the note when it did not.

    Returns:
        A sentence naming the note and the reason, without a full stop.
    """
    message = (
        f"{failed_note_name(exc, fallback)} could not be accessed "
        f"({exc.strerror or exc})"
    )
    if isinstance(exc, PermissionError):
        message += " - locked, read-only, or denied by permissions"
    return message


def build_id_index(vault_path: Path) -> dict[str, BookNote]:
    """Map every Libris ID the Shelf answers for to the note that answers.

    Includes superseded IDs, so an identity merged away still resolves
    (ADR 0014). A live identity always wins over a superseded one.

    Reading the whole Shelf once and looking up in a dict is the difference
    between a bulk run finishing and not: resolving 83 decisions one
    `find_by_libris_id` at a time did not complete inside ten minutes, because
    each miss reads every note.

    Args:
        vault_path: The Shelf to index.

    Returns:
        A mapping from Libris ID to Book Note.
    """
    superseding: dict[str, list[BookNote]] = {}
    live: dict[str, list[BookNote]] = {}

    for book_path in list_books(vault_path):
        try:
            note = BookNote.read(book_path)
        except OSError:
            # Locked or gone. Left out, as `read_shelf_notes` leaves it out: one
            # note that cannot be opened stopped every decision in the file
            # before any was applied (#165). A decision naming it drifts.
            continue
        if note is None:
            continue
        for superseded in note.superseded_ids:
            superseding.setdefault(superseded, []).append(note)
        if note.libris_id:
            live.setdefault(note.libris_id, []).append(note)

    # Resolved by the rule `find_by_libris_id` uses, so a bulk run and a single
    # lookup cannot name different notes for one identity.
    index = {libris_id: _first(notes) for libris_id, notes in superseding.items()}
    index.update({libris_id: _first(notes) for libris_id, notes in live.items()})
    return index


def _forget(index: dict[str, BookNote], path: Path) -> None:
    """Drop every identity the index resolves to one note.

    For a note the run must not act on again: a later decision naming it
    drifts rather than reading or rewriting it.

    Args:
        index: The run's index, from `build_id_index`.
        path: The note to forget.
    """
    for key, note in list(index.items()):
        if note.path == path:
            del index[key]


def _record_decided_two_books(
    label: str,
    first: BookNote,
    second: BookNote,
    dry_run: bool,
    index: dict[str, BookNote],
) -> DecisionOutcome:
    """Carry out a decision that a pair is two books.

    Args:
        label: How the decision is named in its outcome.
        first: One note of the pair, resolved from the decision.
        second: The other.
        dry_run: Report what would be written, and write nothing.
        index: The run's index. A note left damaged is dropped from it.

    Returns:
        The decision's outcome.
    """
    if dry_run:
        # The same refusals and the same "already recorded" the real run gives,
        # so the preview says what the run will do (#164 second review). What
        # it cannot see is a note edited, locked or removed between the two.
        try:
            check_two_books(first, second)
        except NotTwoNotes as exc:
            return DecisionOutcome(DecisionStatus.DRIFTED, f"{label}: {exc}")
        if (
            second.libris_id in first.distinct_from
            and first.libris_id in second.distinct_from
        ):
            return DecisionOutcome(
                DecisionStatus.RECORDED, f"{label}: already recorded as two books"
            )
        return DecisionOutcome(
            DecisionStatus.WOULD_RECORD,
            f"{label}: would record {first.path.name} and {second.path.name} "
            "as two books",
        )
    try:
        record = record_two_books(first, second)
    except NotTwoNotes as exc:
        return DecisionOutcome(DecisionStatus.DRIFTED, f"{label}: {exc}")
    except NoteChanged:
        return DecisionOutcome(
            DecisionStatus.DRIFTED,
            f"{label}: {first.path.name} is no longer the note the decision "
            "named; nothing recorded",
        )
    except FileNotFoundError:
        return DecisionOutcome(
            DecisionStatus.DRIFTED,
            f"{label}: {first.path.name} is gone; nothing recorded",
        )
    except OSError as exc:
        # Locked or read-only. One note that cannot be written is this
        # decision's outcome, not the end of the batch (#164 review).
        return DecisionOutcome(
            DecisionStatus.DRIFTED,
            f"{label}: {first.path.name} could not be written "
            f"({exc.strerror or exc}); nothing recorded",
        )
    except FrontmatterUnreadable as exc:
        return DecisionOutcome(
            DecisionStatus.DRIFTED, f"{label}: {exc} Nothing recorded."
        )
    except NoteWriteFailed as exc:
        # Not "nothing recorded": the first note may be half-written (#166
        # review). Forgotten, so no later decision rewrites it (#166 second
        # review).
        _forget(index, exc.path)
        return DecisionOutcome(DecisionStatus.DRIFTED, f"{label}: {exc}")

    if record.damaged is not None:
        _forget(index, record.damaged)
    detail = f"{label}: recorded as two books"
    if not record.written:
        detail = f"{label}: already recorded as two books"
    if record.one_sided:
        detail += f" ({record.one_sided}; the first note's record still holds)"
    return DecisionOutcome(DecisionStatus.RECORDED, detail)


def apply_decisions(
    vault_path: Path,
    decisions: list[dict],
    allow_conflicts: bool = False,
    dry_run: bool = False,
) -> list[DecisionOutcome]:
    """Carry out an exported review: merge one Book, record two.

    The file records a judgement made against the Shelf as it was. Rather than
    trusting it, every pair is resolved against the Shelf as it is now, by
    Libris ID - which survives a rename and, since ADR 0014, a merge. A pair
    that no longer resolves has drifted and is reported rather than acted on.

    A pair answered "different" is recorded on both notes, so the candidate is
    not offered again (#142). It used to be skipped, which wrote nothing and
    left the same question waiting on the next run.

    Args:
        vault_path: The Shelf to act on.
        decisions: Decision records from the review export.
        allow_conflicts: Merge even when one of the reader's own values
            disagrees. Off by default: the file answered "is this one Book",
            not "which rating is yours".
        dry_run: Report what would happen without writing or deleting anything.
            This deletes Book Notes, so it can be previewed first.

    Returns:
        One outcome per decision, in the order given.
    """
    outcomes: list[DecisionOutcome] = []
    index = build_id_index(vault_path)

    for decision in decisions:
        verdict = decision.get("decision")
        shorter = (decision.get("shorter") or {}).get("libris_id")
        longer = (decision.get("longer") or {}).get("libris_id")
        label = (decision.get("shorter") or {}).get("title") or "unknown"

        if verdict not in ("same", "different"):
            outcomes.append(
                DecisionOutcome(DecisionStatus.SKIPPED, f"{label}: no answer given")
            )
            continue

        if not shorter or not longer:
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED, f"{label}: decision names no Libris ID"
                )
            )
            continue

        first = index.get(shorter.strip())
        second = index.get(longer.strip())
        if first is None or second is None or first.path == second.path:
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: no longer two readable notes on the Shelf",
                )
            )
            continue

        if verdict == "different":
            outcomes.append(
                _record_decided_two_books(label, first, second, dry_run, index)
            )
            continue

        try:
            primary = get_primary_book(first.path, second.path)
            secondary = second.path if primary == first.path else first.path

            # Taken before the merge reads the pair, so the write can tell that
            # the primary is still the note the merge was worked out from (#132),
            # and the deletion can tell the same about the secondary - which it
            # destroys rather than overwrites (#133 review).
            primary_fingerprint = note_fingerprint(primary)
            secondary_fingerprint = note_fingerprint(secondary)

            # The index resolved these ids to paths before any of this was read,
            # and a fingerprint taken here describes whatever sits at the path
            # now - including a different book written there since. A decision
            # names a book by its identity, not by where it sat, so the identity
            # is checked again at the point it is acted on: nothing else would
            # notice, and what follows merges one note into another and deletes
            # it (#133 third review). Superseded ids count, because a note that
            # absorbed another answers for it too (ADR 0014).
            # Each path against the id it resolved for, rather than against both
            # of them together. A note replaced at one path by one carrying the
            # *other* named id satisfies a check that asks only whether a path
            # holds one of the two, and the pair then merges and deletes a book
            # the decision never named while the note it did name sits elsewhere,
            # untouched (#133 fourth review).
            stale = None
            for path, wanted in (
                (first.path, shorter.strip()),
                (second.path, longer.strip()),
            ):
                note_now = BookNote.read(path)
                identities = note_now.identities if note_now is not None else set()
                if wanted not in identities:
                    stale = path
                    break
            if stale is not None:
                outcomes.append(
                    DecisionOutcome(
                        DecisionStatus.DRIFTED,
                        f"{label}: {stale.name} is no longer the note the "
                        "decision named; nothing merged",
                    )
                )
                continue

            merged_fm, merged_body, conflicts = merge_two_books(
                primary, secondary, allow_conflicts=allow_conflicts
            )
        except FileNotFoundError:
            # A note of the pair moved or was removed after the index was built -
            # found by the lookup, gone by the time the merge read it. Reported as
            # drifted rather than ending the batch. A later decision naming a note
            # that already drifted reaches here too, because the index still names
            # it (#131 review).
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: a note of the pair is gone; nothing merged",
                )
            )
            continue
        except OSError as exc:
            # There, but locked or denied. It ended the batch, taking every later
            # decision with it (#165).
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {failed_note_name(exc, 'a note of the pair')} could not "
                    f"be read ({exc.strerror or exc}); nothing merged",
                )
            )
            continue
        if conflicts and not allow_conflicts:
            fields = ", ".join(sorted({c.field for c in conflicts}))
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.CONFLICTED, f"{label}: {fields} disagree"
                )
            )
            continue

        if dry_run:
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.WOULD_MERGE, f"{label} -> {primary.name}"
                )
            )
            continue

        try:
            verify_note_unchanged(secondary, secondary_fingerprint)
        except NoteChanged:
            # Checked before the write, so the pair is left exactly as it stands.
            # Its entries stay in the index: only its text changed, and a note
            # that still answers for the identity a decision names is still the
            # note to act on. An earlier round of this PR forgot it here, which
            # drifted a later decision about a note that was present and was the
            # right one - identity is revalidated where a decision is acted on
            # instead, which is where a replacement does damage (#133 third
            # review).
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {secondary.name} changed since it was read; "
                    "nothing merged",
                )
            )
            continue
        except FileNotFoundError:
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {secondary.name} is gone; nothing merged",
                )
            )
            continue
        except OSError as exc:
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {secondary.name} could not be read "
                    f"({exc.strerror or exc}); nothing merged",
                )
            )
            continue

        try:
            write_merged_book(
                primary,
                merged_fm,
                merged_body,
                primary_fingerprint,
                secondary_path=secondary,
            )
        except NoteChanged:
            # The primary was edited after the merge read it. The merged text
            # describes a note that no longer says that, so nothing is written
            # and the secondary is kept: applying it would have traded the
            # reader's edit for a deletion (#132).
            # Left in the index for the same reason the changed secondary is: it
            # still answers for its identity, and that is what a decision names
            # (#133 third review).
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {primary.name} changed since it was read; "
                    "nothing merged",
                )
            )
            continue
        except FileNotFoundError:
            # The primary moved or was removed after the merge was worked out.
            # The write refuses rather than recreating it, and the secondary is
            # kept - deleted after a recreated primary, it would have been the
            # last copy of either note. The rest of the decisions still apply
            # (#128).
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {primary.name} is gone; nothing merged",
                )
            )
            continue
        except OSError as exc:
            # Read-only or locked, or failed partway and was put back: either
            # way the primary is as it was, so the secondary is kept and the
            # pair stands (#165).
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {primary.name} could not be written "
                    f"({exc.strerror or exc}); nothing merged",
                )
            )
            continue
        except NoteWriteFailed as exc:
            # Failed partway and could not be put back. The secondary is kept,
            # so what it said survives; the primary's own text may not have. Said
            # plainly, and the batch goes on (#166 review). The primary is
            # forgotten, so a later or repeated decision naming it drifts rather
            # than rewriting a damaged note; the secondary, untouched, stays
            # (#166 second review).
            _forget(index, primary)
            outcomes.append(
                DecisionOutcome(
                    DecisionStatus.DRIFTED,
                    f"{label}: {exc} {secondary.name} was kept; the merge did "
                    "not complete",
                )
            )
            continue
        notes: list[str] = []
        secondary_kept = False
        try:
            delete_secondary_file(secondary, secondary_fingerprint)
        except NoteChanged:
            secondary_kept = True
            # Edited between the check above and this instant. The merge is
            # written, so it happened, but the secondary holds writing the merged
            # note never saw and is kept rather than deleted (#133 review).
            notes.append(
                f"{secondary.name} changed just before it was deleted, so it was "
                "kept; its newer writing is not in the merged note"
            )
        except FileNotFoundError:
            # The merged note is written, so the merge is done - but a missing path
            # cannot tell a deleted secondary from a moved one, and a moved copy is
            # still on the Shelf carrying the merged note's identity. Said, rather
            # than reported as gone (#131 reviews).
            notes.append(
                f"{secondary.name} was not where it was, so it was not deleted; "
                "if it was moved, a copy remains"
            )
        except OSError as exc:
            secondary_kept = True
            # Locked or read-only. The merged note is written, so the merge
            # happened; the batch used to end here, reporting it nowhere (#165).
            # The kept secondary still claims the identity the merged note now
            # supersedes, which `libris doctor` shows as a collision.
            notes.append(
                f"{secondary.name} could not be deleted ({exc.strerror or exc}), "
                "so it was kept; `libris doctor` will show the pair"
            )

        # The Shelf just changed, so the index has to change with it: the
        # survivor now answers for the identities the deleted note held.
        try:
            survivor = BookNote.read(primary)
        except OSError as exc:
            # The merged note moved, was removed or was locked once written. The
            # merge still happened, so it is recorded as merged; and the index
            # forgets both paths, so a later decision naming them drifts rather
            # than reading a file it cannot (#131 second review, #165).
            survivor = None
            _forget(index, primary)
            _forget(index, secondary)
            if isinstance(exc, FileNotFoundError):
                notes.append(f"{primary.name} was then moved or removed")
            else:
                notes.append(
                    f"{primary.name} could not be read back ({exc.strerror or exc})"
                )
        if survivor is not None:
            for key, note in list(index.items()):
                if note.path == primary or (
                    note.path == secondary and not secondary_kept
                ):
                    index[key] = survivor
                elif note.path == secondary:
                    # Kept, because it changed under the merge. It is still its
                    # own note and the merged note does not answer for what it
                    # now says, so its identities are forgotten rather than
                    # pointed at the primary - a later decision naming it would
                    # otherwise have acted on the wrong file (#133 review).
                    del index[key]

        detail = f"{label} -> {primary.name}"
        if notes:
            detail += f" ({'; '.join(notes)})"
        outcomes.append(DecisionOutcome(DecisionStatus.MERGED, detail))

    return outcomes
