"""The MCP tools, with no logic in them.

ADR 0008 puts resolution, creation and querying in `service.py`, so this module
translates and nothing else: it turns tool arguments into service calls and
service answers into structured results. The REST adapter next door does the
same job for a different caller.

The tool surface is deliberately small and reaches frontmatter only. A Book
Note's body holds a reader's own writing and stays in Obsidian (ADR 0023), so
there is no tool that reads one and none that writes one.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.auth.provider import OAuthAuthorizationServerProvider
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from . import config, installed_version, service
from .api import BookCandidate, GoogleBooksClient
from .cosmos_store import CountsMissing
from .markdown import BookNote, NoteNameTaken, NoteWriteFailed
from .note_format import (
    CONSUMED_VIA_VALUES,
    PRIORITY_VALUES,
    STATUS_VALUES,
    TAG_ADDITIONS,
    TAG_REMOVALS,
    InvalidFieldValue,
    read_consumed_via,
    read_tags,
)
from .store import LibraryStore, ShelfStore

# The vocabularies as the model sees them. Generated from note_format rather
# than restated, so the Library still defines its own values (ADR 0022): a tool
# schema is read before a call is composed, where a `fields` tool is one a model
# can simply not call.
#
# Subscripting Literal with a tuple is how Python passes it several arguments,
# so these are each exactly the four/three/three strings and not "the tuple" -
# `Literal[STATUS_VALUES] == Literal[*STATUS_VALUES]` is True. Written this way
# because the values are a runtime import; a reviewer has already read it as a
# bug once, hence this note.
Status = Literal[STATUS_VALUES]
Priority = Literal[PRIORITY_VALUES]
ConsumedVia = Literal[CONSUMED_VIA_VALUES]
# Bounded in the schema as the vocabulary bounds it on write, so a model reads
# the range from the tool rather than learning it from a refusal (#265).
Rating = Annotated[int, Field(ge=1, le=5, description="Out of 5.")]
# Free-form, as the reader's tags are: the Library defines no vocabulary for
# them. The pattern is Obsidian's rule for a tag, stated where a model reads it.
Tag = Annotated[
    str,
    Field(
        # Any character that is not a digit satisfies "not digits alone":
        # `2026-12` is a tag to Obsidian. Kept in step with read_tag_change by
        # a test that runs both over the same tags (#270 review).
        pattern=r"^#?[\w/-]*(?:[^\W\d]|[/-])[\w/-]*$",
        description="An Obsidian tag: letters, digits, _ - /, no spaces.",
    ),
]

INSTRUCTIONS = """\
Libris tracks which books someone has read, is reading, or means to read.

Search the Library before adding to it, and pass the words that identify a book
rather than the whole sentence someone said: "mistborn", not "that mistborn one
I just finished".

These tools reach a book's catalogue fields only. They cannot read or write the
notes someone has written about a book - those live in Obsidian.\
"""


# Deliberately no startup warm-up, unlike `libris serve`, which warms the index
# in `_warm_index`. The daemon can: it starts once, in the background, with
# nobody waiting. This server is spawned by an MCP client that is waiting for
# `initialize`, and parsing 3,063 notes takes 12-48 seconds (#94) - measured at
# 49.4s to connect with a blocking warm-up against 5s without one, of which
# about 2s is `uv run` and 4s is importing the SDK. A client that times out
# during initialize records the server as failed rather than slow, which is the
# worse failure: invisible, and indistinguishable from a broken adapter.
#
# So the cost sits on the first tool call, where a person can see it happening.
# Warming in a background thread would get both, but `ShelfIndex.notes()`
# mutates its caches unguarded, so a warm-up racing a tool call is a data race
# for a 40-second window - more machinery than this deserves while #94 is open.
# Fixing #94 (the loader swap alone takes the parse from 6.9s to 0.9s) makes a
# blocking warm-up affordable, and this comment obsolete.


def _shelf() -> Path:
    """Get the configured Shelf, or say how to configure one.

    The server starts without a Shelf on purpose. A stdio server that exits
    during startup reaches its client as a connection failure, with the reason
    on a stderr nobody reads; a tool that answers with the fix puts it in front
    of the person who can apply it.
    """
    try:
        if not config.is_vault_configured():
            raise config.VaultNotConfigured(
                "No Shelf is configured, so there is no Library to work with."
            )
        return config.get_vault_path()
    except config.VaultNotConfigured as exc:
        # Asked and caught, rather than either alone. get_vault_path refuses to
        # guess since #82, so the catch is what makes this correct; the question
        # in front of it keeps the message the tool's own, and covers a Shelf
        # unconfigured between the two calls. Getting this wrong is not a small
        # thing here: an MCP client spawns the server from whatever directory it
        # happens to be in, so a fallback to the working directory would write
        # Book Notes into a stranger's project folder.
        raise ToolError(f"{exc} Set one with: libris config --vault <path>") from None


def _text(value: object) -> str | None:
    """Render a frontmatter value as text, or None when it holds nothing.

    Frontmatter arrives from YAML, so a rating is an `int`. It is shown to a
    person rather than computed with. A date is already text (ADR 0030).
    """
    if value is None or value == "":
        return None
    return str(value)


def _names(value: object) -> str | None:
    """Render a field that names someone as text, or None when it names no one.

    `referred_by` is one name in 927 Shelf notes and a list in 6, one of them
    holding two (`[Ali Abdaal, White Coat Investor]`). A list is joined rather
    than shown as Python's repr of it, so both referrers reach the person.
    """
    if isinstance(value, list):
        return ", ".join(str(item) for item in value if item not in (None, "")) or None
    return _text(value)


ReferredBy = Annotated[
    str | None,
    Field(
        description=(
            "Who or what recommended the book, as the person names it: a "
            "friend, a podcast, a list. Replaces any referral already recorded."
        )
    ),
]


class Book(BaseModel):
    """A Book Note as a tool reports it.

    Carries the reading state as well as the identity, so a model choosing
    between six Sandersons can tell them apart without six more calls.
    """

    libris_id: str | None
    title: str | None
    authors: list[str]
    status: str | None = None
    priority: str | None = None
    rating: str | None = None
    franchise: str | None = None
    # None where the note was not read - a queued write's answer - rather than
    # an empty list, which would say the book has none (#270 review).
    consumed_via: list[str] | None = None
    date_started: str | None = None
    date_finished: str | None = None
    referred_by: str | None = None
    tags: list[str] | None = Field(
        default=None,
        description=(
            "The reader's own tags; OSK's type tags are left out. Null when the "
            "note was not read, as for a queued change."
        ),
    )
    path: str | None = Field(
        default=None,
        description="Where the note lives. To show a person, not to pass back.",
    )

    @classmethod
    def of(cls, note: BookNote) -> "Book":
        """Build the tool form of a Book Note."""
        frontmatter = note.frontmatter
        # Read through the vocabulary's own reader rather than trusting the
        # shape on disk. `consumed_via` is a list in most notes and a bare string in
        # some - two on the Shelf today - and Obsidian writes the field where
        # Libris cannot guard it (ADR 0017), so the shape is not ours to assume.
        # Testing `isinstance(..., list)` reported no medium at all for those
        # notes, and dropped the case repair besides.
        consumed_via = read_consumed_via(frontmatter.get("consumed_via"))
        return cls(
            libris_id=note.libris_id,
            title=note.title,
            authors=note.authors,
            status=_text(frontmatter.get("status")),
            priority=_text(frontmatter.get("priority")),
            rating=_text(frontmatter.get("rating")),
            franchise=_text(frontmatter.get("franchise")),
            consumed_via=consumed_via,
            date_started=_text(frontmatter.get("date_started")),
            date_finished=_text(frontmatter.get("date_finished")),
            referred_by=_names(frontmatter.get("referred_by")),
            tags=read_tags(frontmatter.get("tags")),
            path=str(note.path),
        )


class SearchAnswer(BaseModel):
    """What the Library holds for a query, and how much of it was returned."""

    total: int = Field(description="Every match, not just the ones returned.")
    books: list[Book]


class Candidate(BaseModel):
    """A Book Candidate offered for adding.

    Deliberately without the description and cover: they are the two heaviest
    fields and neither helps anyone choose between editions. `add_book` fetches
    the volume again by id, so nothing here needs to survive the round trip
    (ADR 0025).
    """

    google_books_id: str = Field(description="Pass this to add_book.")
    title: str
    authors: list[str]
    published_on: str | None = None
    pages: int | None = None
    isbn: str | None = None


class WriteAnswer(BaseModel):
    """What a write did, and what stands behind it."""

    outcome: str = Field(
        description=(
            "created, already_present, needs_confirmation, updated, or queued. "
            "Queued means recorded for the computer holding the Library to "
            "apply at its next sync: say it was queued, not done."
        )
    )
    book: Book | None = None
    guarantee: str = Field(
        default=service.Guarantee.LIVE_SHELF.value,
        description=(
            "What the duplicate check was made against: live_shelf, or replica "
            "- a copy no fresher than the last sync."
        ),
    )
    intent_id: str | None = Field(
        default=None,
        description="Names a queued change until sync gives the book a libris_id.",
    )
    near_matches: list[Book] = Field(
        default=[],
        description="Books that stopped the write. Ask which, then set confirm.",
    )
    near_match_check: str | None = Field(
        default=None,
        description=(
            "Whether near matches were looked for: checked, no_author or "
            "no_title. When it is not checked, tell the person the Library "
            "could not look for a copy it may already hold."
        ),
    )
    derived: dict[str, str] = Field(
        default={},
        description="Fields the Library set that you did not ask for.",
    )


REMOTE_WRITES_UNAVAILABLE = (
    "This Library is a copy, kept up to date from the computer that "
    "holds the Shelf. This change can't be made from here yet. Nothing was written. "
    "Make the change on that computer instead."
)


def _shelf_store() -> LibraryStore:
    return ShelfStore(_shelf())


def create_server(
    name: str = "libris",
    *,
    store_provider: Callable[[], LibraryStore] = _shelf_store,
    shelf_provider: Callable[[], Path] | None = _shelf,
    intent_recorder: Callable[[], service.IntentRecorder] | None = None,
    auth_server_provider: "OAuthAuthorizationServerProvider | None" = None,
    auth: AuthSettings | None = None,
) -> "MCPServer":
    """Build the MCP server and its tools.

    A factory rather than a module-level server, for the reason `create_app` is
    one: configuration is read at start rather than at import, and a test can
    build a server per configuration.

    The tools are the same wherever they run (ADR 0020). What changes is where
    they read and whether they can write, so the location is passed in rather
    than the tools being written twice.

    Args:
        name: The server's name as clients see it.
        store_provider: Called per read, returning the store that answers it: the Shelf
            on this computer, the replica on the Container App (ADR 0032).
            Called each time rather than once, so an unconfigured Shelf is
            reported by the tool that needed it, not at startup.
        shelf_provider: Called per write, returning the Shelf to write to. None where
            there is no Shelf, and then the writing tools say so and write
            nothing.
        intent_recorder: Called per write where there is no Shelf, returning
            where to record an Intent for sync to apply (ADR 0002). With it,
            `add_book` and `update_book` queue rather than refusing.
        auth_server_provider: Who signs clients in, on the hosted server
            (ADR 0035). None over stdio, where the client is the person.
        auth: How the hosted server's sign-in is advertised. Given with
            `auth_server_provider`.
    """

    def writable_shelf() -> Path:
        if shelf_provider is None:
            raise ToolError(REMOTE_WRITES_UNAVAILABLE)
        return shelf_provider()

    mcp = MCPServer(
        name=name,
        version=installed_version(),
        instructions=INSTRUCTIONS,
        auth_server_provider=auth_server_provider,
        auth=auth,
    )

    @mcp.tool()
    def search_library(
        query: Annotated[
            str | None,
            Field(
                description=(
                    "Words that identify a book - a title, an author, or both. "
                    "Omit to list by filter alone."
                )
            ),
        ] = None,
        status: Annotated[
            Status | None, Field(description="Narrow to one reading status.")
        ] = None,
        limit: Annotated[int, Field(ge=0, le=service.MAX_SEARCH_LIMIT)] = (
            service.DEFAULT_SEARCH_LIMIT
        ),
    ) -> SearchAnswer:
        """Find books already in the Library.

        Returns every plausible match rather than deciding between them, so
        check the titles before acting on one. `total` counts all matches; a
        large total with no obvious answer usually means the book is not held.
        """
        try:
            found = service.search_library(
                store_provider(), query=query, status=status, limit=limit
            )
        except InvalidFieldValue as exc:
            raise ToolError(str(exc)) from None
        except CountsMissing as exc:
            # A remote nobody has synced to yet. Its message ends with the fix.
            message = str(exc)
            raise ToolError(message[:1].upper() + message[1:]) from None
        return SearchAnswer(total=found.total, books=[Book.of(n) for n in found.books])

    @mcp.tool()
    def find_book(
        title: str | None = None,
        authors: list[str] | None = None,
        isbn: str | None = None,
    ) -> list[Candidate]:
        """Look up a book in Google Books, to add it to the Library.

        This searches the outside world, not the Library - use search_library
        for what is already held. Offer the candidates to the person and let
        them pick the edition; pass the chosen google_books_id to add_book.
        """
        try:
            candidates = service.lookup_candidates(
                isbn=isbn, title=title, authors=authors or None
            )
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            # Only the upstream failures, matching the REST adapter. Catching
            # every Exception would report a bug in this code as an outage, and
            # a tool that never fails loudly is one nobody debugs.
            raise ToolError(f"Google Books could not be reached: {exc}") from None

        return [
            Candidate(
                google_books_id=c.google_books_id,
                title=c.title,
                authors=c.authors,
                published_on=c.published_on,
                pages=c.pages,
                isbn=c.isbn,
            )
            for c in candidates
            if c.google_books_id
        ]

    @mcp.tool()
    def add_book(
        google_books_id: Annotated[
            str, Field(description="From find_book. Never invented.")
        ],
        status: Status | None = None,
        priority: Priority | None = None,
        rating: Rating | None = None,
        consumed_via: list[ConsumedVia] | None = None,
        date_started: Annotated[str | None, Field(description="YYYY-MM-DD.")] = None,
        date_finished: Annotated[str | None, Field(description="YYYY-MM-DD.")] = None,
        referred_by: ReferredBy = None,
        add_tags: Annotated[
            list[Tag] | None,
            Field(description="Tags to give it. Held tags are kept, if it is held."),
        ] = None,
        confirm: Annotated[
            bool,
            Field(
                description=(
                    "Set only after a person has seen near_matches and said "
                    "this is a different book."
                )
            ),
        ] = False,
    ) -> WriteAnswer:
        """Add a book to the Library.

        Stops and returns near_matches when the Library may already hold this
        book, because a duplicate found afterwards is a cleanup task rather than
        a question. Show them to the person, then call again with confirm.

        Where the Library is a remote copy, the add is queued and reaches the
        Library at its next sync: the outcome is queued, and there is no
        libris_id yet.

        A book added as Read is dated the day it was added unless you pass
        date_finished, and Reading likewise with date_started. `derived` says
        when that happened. For a book someone has already finished, ask when
        and pass the date here, and the rating if they gave one: a queued add
        has no libris_id until sync, so update_book cannot reach it before then.
        """
        # Decided before Google Books is asked, so a server that can do nothing
        # with the volume does not fetch it.
        queue = None
        if shelf_provider is None:
            if intent_recorder is None:
                raise ToolError(REMOTE_WRITES_UNAVAILABLE)
            queue = intent_recorder
        try:
            candidate = GoogleBooksClient().get_volume(google_books_id)
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            # Both causes are named because the API cannot tell them apart for
            # us. Measured against the live service: an id that is well formed
            # but names nothing answers 404, while a malformed one answers 503
            # "Service temporarily unavailable". Reporting only the outage would
            # send someone looking at Google's status page for their own typo.
            raise ToolError(
                f"Could not fetch volume {google_books_id!r}: {exc}. Either "
                f"Google Books is unreachable, or that id is malformed - it "
                f"answers 503 rather than 404 for an id of the wrong shape. "
                f"Use find_book to get an id rather than composing one."
            ) from None
        if candidate is None:
            raise ToolError(
                f"Google Books has no volume {google_books_id!r}. Use find_book "
                f"to get an id rather than composing one."
            )

        overrides: dict[str, object] = {}
        if status is not None:
            overrides["status"] = status
        if priority is not None:
            overrides["priority"] = priority
        if rating is not None:
            overrides["rating"] = rating
        if consumed_via is not None:
            overrides["consumed_via"] = list(consumed_via)
        if date_started is not None:
            overrides["date_started"] = date_started
        if date_finished is not None:
            overrides["date_finished"] = date_finished
        if referred_by is not None:
            overrides["referred_by"] = referred_by
        if add_tags:
            # An addition, not a value: a queued add sync finds already held
            # adds these to the note's tags rather than replacing them (#269).
            overrides[TAG_ADDITIONS] = list(add_tags)

        if queue is not None:
            return _queue_add(store_provider(), queue(), candidate, overrides, confirm)

        vault = writable_shelf()
        try:
            result = service.add_book(
                vault,
                candidate,
                overrides=overrides or None,
                stop_on_near_match=not confirm,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except service.ShelfUnreadable as exc:
            raise ToolError(f"{exc} Nothing was added.") from None
        except NoteNameTaken as exc:
            raise ToolError(f"{exc} Nothing was added.") from None
        except NoteWriteFailed as exc:
            # Not "nothing was added": a partial note may be on the Shelf.
            raise ToolError(str(exc)) from None

        return WriteAnswer(
            outcome=result.outcome.value,
            book=_written(vault, result),
            near_matches=[Book.of(n) for n in result.near_matches],
            near_match_check=(
                result.near_match_check.value if result.near_match_check else None
            ),
            derived={k: str(v) for k, v in result.derived.items()},
        )

    @mcp.tool()
    def update_book(
        libris_id: Annotated[
            str, Field(description="From search_library. Never invented.")
        ],
        status: Status | None = None,
        priority: Priority | None = None,
        rating: Rating | None = None,
        consumed_via: list[ConsumedVia] | None = None,
        date_started: Annotated[str | None, Field(description="YYYY-MM-DD.")] = None,
        date_finished: Annotated[str | None, Field(description="YYYY-MM-DD.")] = None,
        referred_by: ReferredBy = None,
        add_tags: Annotated[
            list[Tag] | None, Field(description="Tags to add. Held ones are kept.")
        ] = None,
        remove_tags: Annotated[
            list[str] | None,
            Field(description="Tags to take off. Tags not named are kept."),
        ] = None,
    ) -> WriteAnswer:
        """Change a book's reading state, its tags, or who recommended it.

        Only the fields given are changed; anything omitted is left alone.
        Tags are added and removed by name, never replaced: `tags` on a
        search result shows what the book holds.
        Marking a book Read dates it today unless you say otherwise, and says so
        in `derived` - relay that, because a person who finished it last week
        can only correct it now.

        Where the Library is a remote copy, the change is queued and reaches
        the Library at its next sync: the outcome is queued, not updated.
        """
        fields: dict[str, object] = {}
        for name, value in (
            ("status", status),
            ("priority", priority),
            ("rating", rating),
            (
                "consumed_via",
                list(consumed_via) if consumed_via is not None else None,
            ),
            ("date_started", date_started),
            ("date_finished", date_finished),
            ("referred_by", referred_by),
            (TAG_ADDITIONS, list(add_tags) if add_tags else None),
            (TAG_REMOVALS, list(remove_tags) if remove_tags else None),
        ):
            if value is not None:
                fields[name] = value

        if not fields:
            raise ToolError("No fields were given, so there is nothing to change.")

        if shelf_provider is None:
            if intent_recorder is None:
                raise ToolError(REMOTE_WRITES_UNAVAILABLE)
            return _queue_update(store_provider(), intent_recorder(), libris_id, fields)

        try:
            result = service.update_book(writable_shelf(), libris_id, fields)
        except (service.BookNotFound, service.ShelfUnreadable) as exc:
            raise ToolError(str(exc)) from None
        except ValueError as exc:
            # InvalidFieldValue subclasses ValueError, so this covers a value the
            # Library does not define and a field that is not the reader's.
            raise ToolError(str(exc)) from None
        except OSError as exc:
            # There, but locked or denied. Untranslated, the agent was told only
            # that the tool failed, with nothing to relay (#167).
            raise ToolError(
                f"{service.could_not_access(exc, 'The note')}. Nothing was written."
            ) from None
        except NoteWriteFailed as exc:
            raise ToolError(str(exc)) from None

        return WriteAnswer(
            outcome="updated",
            book=Book.of(result.note),
            derived={k: str(v) for k, v in result.derived.items()},
        )

    return mcp


def _queue_add(
    store: LibraryStore,
    intents: service.IntentRecorder,
    candidate: BookCandidate,
    overrides: dict[str, object],
    confirm: bool,
) -> WriteAnswer:
    """`add_book` where there is no Shelf: an Intent for sync, or why not."""
    try:
        result = service.queue_add(
            store,
            intents,
            candidate,
            overrides=overrides or None,
            stop_on_near_match=not confirm,
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    book = None
    if result.outcome is not service.Outcome.NEEDS_CONFIRMATION:
        book = Book(
            libris_id=result.libris_id,
            title=result.title,
            authors=result.authors,
        )
    return WriteAnswer(
        outcome=result.outcome.value,
        book=book,
        guarantee=result.guarantee.value,
        intent_id=result.intent_id,
        near_matches=[Book.of(n) for n in result.near_matches],
        near_match_check=(
            result.near_match_check.value if result.near_match_check else None
        ),
        derived={k: str(v) for k, v in result.derived.items()},
    )


def _queue_update(
    store: LibraryStore,
    intents: service.IntentRecorder,
    libris_id: str,
    fields: dict[str, object],
) -> WriteAnswer:
    """`update_book` where there is no Shelf: an Intent for sync, or why not."""
    try:
        result = service.queue_update(store, intents, libris_id, fields)
    except service.BookNotFound as exc:
        raise ToolError(f"{exc} Nothing was queued.") from None
    except ValueError as exc:
        raise ToolError(f"{exc} Nothing was queued.") from None
    return WriteAnswer(
        outcome=service.Outcome.QUEUED.value,
        book=Book(
            libris_id=result.libris_id,
            title=result.title,
            authors=result.authors,
        ),
        guarantee=service.Guarantee.REPLICA.value,
        intent_id=result.intent_id,
        derived={k: str(v) for k, v in result.derived.items()},
    )


def _written(vault_path: Path, result: "service.AddResult") -> Book | None:
    """Describe the Book Note a write points at, when it points at one."""
    if result.libris_id is None or result.path is None:
        return None
    note = BookNote.read(result.path)
    if note is not None:
        return Book.of(note)
    return Book(
        libris_id=result.libris_id,
        title=result.title,
        authors=result.authors,
        path=str(result.path),
    )


def run() -> None:
    """Serve the tools over stdio until the client disconnects."""
    create_server().run(transport="stdio")
