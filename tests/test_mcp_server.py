"""The MCP adapter, driven as a client actually drives it.

These are deliberately thin. The behaviour lives in service.py and is tested
there; what cannot be tested there is whether a tool registers, whether its
schema is one a model can fill, and whether a failure comes back as something
readable rather than as a dead connection. Those are the ones that look fine in
a unit test and break on first use, so they go through a real tools/list and
tools/call over the SDK's in-memory transport.
"""

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import anyio  # noqa: E402
from cosmos_fake import FakeContainer  # noqa: E402
from mcp import Client  # noqa: E402
from mcp.server import MCPServer  # noqa: E402
from mcp.types import CallToolResult  # noqa: E402

from libris import config, shelf  # noqa: E402
from libris.api import UNKNOWN_AUTHOR, BookCandidate, GoogleBooksClient  # noqa: E402
from libris.intents import IntentQueue, apply_pending  # noqa: E402
from libris.markdown import BookNote, create_book_note  # noqa: E402
from libris.mcp_server import create_server  # noqa: E402
from libris.store import ReplicaStore  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_indexes():
    """No index survives into another test's temporary Shelf."""
    shelf.forget_indexes()
    yield
    shelf.forget_indexes()


@pytest.fixture
def shelved(tmp_path, monkeypatch):
    """A configured Shelf holding two books."""
    monkeypatch.setattr(config, "get_vault_path", lambda: tmp_path)
    monkeypatch.setattr(config, "is_vault_configured", lambda: True)
    create_book_note(
        BookCandidate(title="Dune", authors=["Frank Herbert"]),
        tmp_path,
        overrides={"status": "Reading"},
    )
    create_book_note(
        BookCandidate(title="Oathbringer", authors=["Brandon Sanderson"]),
        tmp_path,
        overrides={"status": "Read"},
    )
    return tmp_path


def call(
    tool: str, arguments: dict | None = None, server: MCPServer | None = None
) -> CallToolResult:
    """Run one tool through a real client, and hand back the result."""

    async def _run():
        async with Client(server or create_server()) as client:
            return await client.call_tool(tool, arguments or {})

    return anyio.run(_run)


def list_tools():
    """Ask the server what it offers, the way a client does."""

    async def _run():
        async with Client(create_server()) as client:
            return (await client.list_tools()).tools

    return anyio.run(_run)


def payload(result):
    """Read a tool result's structured content, or its text when it errored."""
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def text(result):
    """Read a tool result's text, which is where an error message lands."""
    return result.content[0].text


# --- what the model is shown ---


def test_every_tool_is_offered(shelved):
    # Given the server
    # When a client lists its tools
    names = {t.name for t in list_tools()}

    # Then all four are there, and nothing that reads a note body is (ADR 0023)
    assert names == {"search_library", "find_book", "add_book", "update_book"}
    assert not {n for n in names if "note" in n or "body" in n}


def test_the_vocabularies_ride_in_the_schemas(shelved):
    # Given the tools that write
    tools = {t.name: t for t in list_tools()}

    # When their schemas are read, as a model reads them before composing a call
    status = tools["update_book"].input_schema["properties"]["status"]
    enums = status.get("enum") or [
        e for branch in status.get("anyOf", []) for e in branch.get("enum", [])
    ]

    # Then the Library's own values are in them, generated rather than restated
    # (ADR 0022). "Finished" is the value the `libris status` prompt used to
    # offer from a hardcoded list, which no note has ever held - the drift a
    # served vocabulary exists to prevent, named here so a client that starts
    # keeping its own copy fails this test rather than repeating the mistake.
    assert enums == [
        "To Read",
        "To Read Again",
        "Reading",
        "On Hold",
        "Read",
        "Abandoned",
        "Reference",
    ]
    assert "Finished" not in enums


# --- one round trip per tool ---


def test_searching_the_library_answers_with_reading_state(shelved):
    # When the Library is searched
    answer = payload(call("search_library", {"query": "sanderson"}))

    # Then the book comes back with enough to tell it from another (Q4)
    assert answer["total"] == 1
    book = answer["books"][0]
    assert book["title"] == "Oathbringer"
    assert book["status"] == "Read"
    assert book["libris_id"]


def test_searching_by_status_alone_answers_what_am_i_reading(shelved):
    # When there is no query at all
    answer = payload(call("search_library", {"status": "Reading"}))

    # Then the filter answers it
    assert [b["title"] for b in answer["books"]] == ["Dune"]


def test_a_search_that_matches_nothing_is_not_an_error(shelved):
    # When nothing matches
    result = call("search_library", {"query": "neuromancer"})

    # Then it succeeded and says so in the body. A miss is a miss (ADR 0021).
    assert not result.is_error
    assert payload(result) == {"total": 0, "books": []}


def test_updating_a_book_reports_what_it_derived(shelved):
    # Given the book being read
    note = next(
        n
        for n in (BookNote.read(p) for p in Path(shelved).glob("*.md"))
        if n.title == "Dune"
    )

    # When it is marked Read without a date
    answer = payload(
        call("update_book", {"libris_id": note.libris_id, "status": "Read"})
    )

    # Then the stamped date travels back, so the agent can relay it and a person
    # who finished it last week can correct it (ADR 0024)
    assert answer["outcome"] == "updated"
    assert answer["book"]["status"] == "Read"
    assert list(answer["derived"]) == ["date_finished"]


# --- failures a person can act on ---


def test_an_unknown_book_comes_back_readable_not_as_a_crash(shelved):
    # When an identity nothing answers for is updated
    result = call(
        "update_book", {"libris_id": "01J0000000000000000000000A", "status": "Read"}
    )

    # Then the tool reports it in words rather than killing the connection
    assert result.is_error
    assert "01J0000000000000000000000A" in text(result)


def test_a_book_gone_before_the_write_comes_back_readable(shelved, monkeypatch):
    # Given a book the index can find, whose file is removed before the write
    # reaches it - Obsidian renaming it, or a sync client moving it
    from libris import service

    note = next(
        n
        for n in (BookNote.read(p) for p in Path(shelved).glob("*.md"))
        if n.title == "Dune"
    )
    real = service.set_frontmatter_fields

    def _removed_first(path, updates):
        path.unlink()
        real(path, updates)

    monkeypatch.setattr(service, "set_frontmatter_fields", _removed_first)

    # When it is updated
    result = call("update_book", {"libris_id": note.libris_id, "status": "Read"})

    # Then the tool reports a miss in words. A raw FileNotFoundError is not one
    # of the errors the tool translates (#127 review).
    assert result.is_error
    assert note.path.name in text(result)


def test_a_locked_book_comes_back_readable_and_not_as_a_miss(shelved, lock_note):
    # Given a book whose note is locked against writing - open in another
    # program, or read-only
    note = next(
        n
        for n in (BookNote.read(p) for p in Path(shelved).glob("*.md"))
        if n.title == "Dune"
    )
    lock_note(note.path, writes=True)

    # When it is updated
    result = call("update_book", {"libris_id": note.libris_id, "status": "Read"})

    # Then the tool names the note and says it could not be accessed - not that
    # the Library holds no such book, which would send an agent to add it again
    # (#167)
    assert result.is_error
    assert f"{note.path.name} could not be accessed" in text(result)
    assert "No Book Note" not in text(result)


def test_a_book_locked_against_reading_is_not_reported_absent(shelved, lock_note):
    # Given a book whose note is locked against reading, so the index cannot
    # see what it holds
    note = next(
        n
        for n in (BookNote.read(p) for p in Path(shelved).glob("*.md"))
        if n.title == "Dune"
    )
    lock_note(note.path, reads=True)

    # When it is updated by its identity
    result = call("update_book", {"libris_id": note.libris_id, "status": "Read"})

    # Then the tool says it could not tell, naming the note, rather than that
    # the Library holds no such book (#168 review)
    assert result.is_error
    assert "could not be read" in text(result)
    assert note.path.name in text(result)
    assert "No Book Note" not in text(result)


def test_an_add_is_refused_while_a_note_it_could_not_read_may_be_the_book(
    shelved, monkeypatch, lock_note
):
    # Given Dune on the Shelf, its note locked against reading
    held = next(p for p in Path(shelved).glob("*.md") if p.name.startswith("Dune"))
    lock_note(held, reads=True)
    item = {"id": "v1", "volumeInfo": {"title": "Dune", "authors": ["Frank Herbert"]}}
    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(item))
    before = sorted(Path(shelved).glob("*.md"))

    # When the model adds Dune
    result = call("add_book", {"google_books_id": "v1"})

    # Then nothing is added, and the model is told why: the duplicate check could
    # not see the note, and a second note for one Book is what it prevents
    assert result.is_error
    assert held.name in text(result)
    assert "Nothing was added" in text(result)
    assert sorted(Path(shelved).glob("*.md")) == before


def test_an_add_never_replaces_a_note_that_holds_another_book_under_its_name(
    tmp_path, monkeypatch
):
    # Given a note at Dune's filename that holds a different book
    monkeypatch.setattr(config, "get_vault_path", lambda: tmp_path)
    monkeypatch.setattr(config, "is_vault_configured", lambda: True)
    taken = tmp_path / "Dune - Frank Herbert.md"
    taken.write_text(
        "---\ntitle: Children of Dune\nauthors:\n  - Frank Herbert\n---\n\n"
        "My own notes.\n",
        encoding="utf-8",
    )
    before = taken.read_bytes()
    item = {"id": "v1", "volumeInfo": {"title": "Dune", "authors": ["Frank Herbert"]}}
    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(item))

    # When the model adds Dune, confirming past the Near Match
    result = call("add_book", {"google_books_id": "v1", "confirm": True})

    # Then the model is told the name is taken, and the note is untouched (#169)
    assert result.is_error
    assert taken.name in text(result)
    assert "Nothing was added" in text(result)
    assert taken.read_bytes() == before


def test_an_add_whose_write_cannot_be_undone_says_the_note_may_be_partial(
    tmp_path, monkeypatch
):
    # Given a new note whose write fails partway and cannot be removed
    from libris.markdown import NoteWriteFailed

    monkeypatch.setattr(config, "get_vault_path", lambda: tmp_path)
    monkeypatch.setattr(config, "is_vault_configured", lambda: True)
    item = {"id": "v1", "volumeInfo": {"title": "Dune", "authors": ["Frank Herbert"]}}
    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(item))

    def _fails(book, vault_path, **_kwargs):
        raise NoteWriteFailed(
            vault_path / "Dune - Frank Herbert.md",
            OSError(28, "No space left on device"),
            created=True,
        )

    monkeypatch.setattr("libris.service.create_book_note", _fails)

    # When the model adds Dune
    result = call("add_book", {"google_books_id": "v1"})

    # Then it is told which note may be partial, not that nothing was added
    # (#193 review)
    assert result.is_error
    assert "Dune - Frank Herbert.md" in text(result)
    assert "partial note" in text(result)
    assert "Nothing was added" not in text(result)


def test_a_value_the_library_rejects_names_what_is_allowed(shelved):
    # Given a status the schema would have caught, sent anyway
    result = call("update_book", {"libris_id": "x", "status": "Finished"})

    # Then the answer says which values are legal, rather than only refusing
    assert result.is_error
    assert "Finished" in text(result)


def test_an_update_naming_no_fields_says_so(shelved):
    # When nothing is asked to change
    result = call("update_book", {"libris_id": "anything"})

    # Then it says so rather than reporting a successful no-op
    assert result.is_error
    assert "nothing to change" in text(result)


def test_an_unconfigured_shelf_never_reaches_the_working_directory(
    tmp_path, monkeypatch
):
    # Given a server started with no Shelf configured, which is allowed (Q11)
    monkeypatch.setattr(config, "is_vault_configured", lambda: False)

    # When a tool is called
    result = call("search_library", {"query": "dune"})

    # Then the fix reaches the person who can apply it, in the conversation.
    # Exiting at startup would put this on a stderr nobody reads.
    assert result.is_error
    assert "libris config --vault" in text(result)


def test_connecting_does_not_read_the_shelf(shelved, monkeypatch):
    # Given a Shelf, and a count of how many notes get parsed
    reads = []
    original = BookNote.read
    monkeypatch.setattr(
        BookNote,
        "read",
        staticmethod(lambda path: (reads.append(path), original(path))[1]),
    )

    # When a client connects and lists the tools, but calls none
    async def _connect():
        async with Client(create_server()) as client:
            return (await client.list_tools()).tools

    assert len(anyio.run(_connect)) == 4

    # Then nothing was parsed. A blocking warm-up here measured 49.4 seconds to
    # connect against a real Shelf, and a client that times out during
    # initialize records the server as failed rather than slow (#94). The cost
    # belongs on the first tool call, where a person can see it happen.
    assert reads == []


def test_the_adapter_does_not_need_the_server_extra(monkeypatch):
    # Given an environment where the web stack is not installed, which is what
    # `uv sync --extra mcp` gives you
    import builtins

    real_import = builtins.__import__

    def _no_fastapi(name, *args, **kwargs):
        if name.split(".")[0] in {"fastapi", "uvicorn", "starlette"}:
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    for module in [m for m in list(sys.modules) if m.startswith("libris.server")]:
        monkeypatch.delitem(sys.modules, module)
    monkeypatch.setattr(builtins, "__import__", _no_fastapi)

    # When the MCP server is built
    server = create_server()

    # Then it builds. The two extras are independent, and reaching into
    # server.py for a version helper - which lives in libris/__init__.py anyway -
    # made `libris mcp` require FastAPI to start. CI caught it; this keeps it
    # caught, because a developer with both extras installed never sees it.
    assert server.name == "libris"


def test_a_bare_string_format_is_reported_not_dropped(shelved):
    # Given a note whose format is a bare string rather than a list
    note = next(
        n
        for n in (BookNote.read(p) for p in Path(shelved).glob("*.md"))
        if n.title == "Dune"
    )
    raw = note.path.read_text(encoding="utf-8")
    # The fixture edits the note as Libris spells it; a new spelling must fail here.
    assert "\nconsumed_via:\n" in raw
    note.path.write_text(
        raw.replace("\nconsumed_via:\n", "\nconsumed_via: physical\n", 1),
        encoding="utf-8",
    )

    # When the book is searched for
    answer = payload(call("search_library", {"query": "dune"}))

    # Then the format is reported, and in the Library's own casing. Reaching into
    # the frontmatter and testing isinstance(list) returned no format at all for
    # these notes, which would tell an agent a book has none recorded.
    assert answer["books"][0]["consumed_via"] == ["Physical"]


class _OneVolume:
    """A Google Books client that knows exactly one volume, as the API sends it.

    The item goes through the real conversion, so the candidate carries whatever
    placeholders Libris substitutes for missing fields. A fake that handed over
    authors=[] tested a volume Google Books can never produce.
    """

    def __init__(self, item: dict) -> None:
        self._item = item

    def get_volume(self, volume_id: str) -> BookCandidate:
        return GoogleBooksClient._to_candidate(self._item)


def test_an_add_with_no_author_writes_and_says_it_could_not_check(shelved, monkeypatch):
    # Given a volume Google Books lists with no author, and two notes a
    # comparison on the author placeholder would have stopped on: another
    # authorless book, and the one a title-only comparison would find
    create_book_note(
        BookCandidate(title="Dune Messiah: Deluxe Edition", authors=["Frank Herbert"]),
        shelved,
    )
    create_book_note(
        BookCandidate(title="Dune Messiah: A Study Guide", authors=[UNKNOWN_AUTHOR]),
        shelved,
    )
    item = {"id": "v1", "volumeInfo": {"title": "Dune Messiah"}}
    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(item))

    # When the model adds it
    answer = payload(call("add_book", {"google_books_id": "v1"}))

    # Then it is written, and the model is told the check could not run, so it
    # can say so rather than implying nothing resembled it (ADR 0032)
    assert answer["outcome"] == "created"
    assert answer["near_match_check"] == "no_author"


# --- the same tools, somewhere without a Shelf (ADR 0020) ---


def remote(replica: ReplicaStore) -> MCPServer:
    """The server as the Container App would build it: a replica, no Shelf."""
    return create_server(store_provider=lambda: replica, shelf_provider=None)


@pytest.mark.parametrize(
    "arguments",
    [{"query": "sanderson"}, {"query": "dune"}, {"status": "Read"}, {}],
    ids=["by author", "by title", "by status alone", "everything"],
)
def test_a_search_answers_the_same_from_the_replica(
    shelved: Path, arguments: dict
) -> None:
    # Given a replica built from the Shelf, as sync would build it
    replica = ReplicaStore.from_shelf(shelved)

    # When the same search runs against each
    here = payload(call("search_library", arguments))
    there = payload(call("search_library", arguments, server=remote(replica)))

    # Then the answers are identical, so a client cannot tell where it ran
    assert there == here
    assert here["total"] > 0


def test_a_remote_search_reads_the_replica_not_the_shelf(shelved: Path) -> None:
    # Given a replica taken before a book reached the Shelf
    replica = ReplicaStore.from_shelf(shelved)
    create_book_note(
        BookCandidate(title="Mistborn", authors=["Brandon Sanderson"]), shelved
    )

    # When each location is searched for it
    here = payload(call("search_library", {"query": "mistborn"}))
    there = payload(
        call("search_library", {"query": "mistborn"}, server=remote(replica))
    )

    # Then only the Shelf has it: the remote answers from what it holds
    assert here["total"] == 1
    assert there["total"] == 0


def test_without_a_shelf_an_add_writes_nothing_and_says_why(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a server with no Shelf, and a Google Books that must not be asked
    def no_google() -> None:
        raise AssertionError("Google Books was asked for a write that cannot happen")

    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", no_google)
    before = sorted(Path(shelved).glob("*.md"))

    # When the model tries to add a book
    result = call(
        "add_book",
        {"google_books_id": "v1"},
        server=remote(ReplicaStore.from_shelf(shelved)),
    )

    # Then it is told plainly that nothing was written, and nothing was
    assert result.is_error
    assert "Nothing was written" in text(result)
    assert sorted(Path(shelved).glob("*.md")) == before


def queuing(replica: ReplicaStore) -> tuple[MCPServer, FakeContainer]:
    """The server as the Container App builds it with an `intents` container."""
    intents = FakeContainer()
    queue = IntentQueue(intents)
    server = create_server(
        store_provider=lambda: replica,
        shelf_provider=None,
        intent_recorder=lambda: queue,
    )
    return server, intents


def test_a_remote_add_is_queued_and_says_so(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a remote server that can queue, and a volume Google Books knows
    item = {
        "id": "mist-1",
        "volumeInfo": {"title": "Mistborn", "authors": ["Brandon Sanderson"]},
    }
    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(item))
    server, intents = queuing(ReplicaStore.from_shelf(shelved))
    before = sorted(shelved.glob("*.md"))

    # When the model adds it, Reading
    answer = payload(
        call(
            "add_book",
            {"google_books_id": "mist-1", "status": "Reading"},
            server=server,
        )
    )

    # Then it is told the add is queued, on the replica's guarantee, and given
    # the Intent's identity - no Libris ID exists until sync mints one
    assert answer["outcome"] == "queued"
    assert answer["guarantee"] == "replica"
    assert answer["book"]["libris_id"] is None
    assert answer["book"]["title"] == "Mistborn"
    assert answer["intent_id"] in intents.items
    assert intents.items[answer["intent_id"]]["fields"] == {"status": "Reading"}
    # And the Shelf is untouched
    assert sorted(shelved.glob("*.md")) == before


_MISTBORN_VOLUME = {
    "id": "mist-1",
    "volumeInfo": {"title": "Mistborn", "authors": ["Brandon Sanderson"]},
}


def test_a_remote_add_carries_the_day_the_book_was_finished(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a remote server that can queue
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )
    server, intents = queuing(ReplicaStore.from_shelf(shelved))

    # When the model adds a book someone already finished, saying when
    answer = payload(
        call(
            "add_book",
            {
                "google_books_id": "mist-1",
                "status": "Read",
                "date_finished": "2026-11-13",
            },
            server=server,
        )
    )

    # Then the date travels in the Intent, and nothing is reported as derived.
    # Without it, finishing a book took a second call the hosted server could
    # not make (#214).
    assert answer["outcome"] == "queued"
    assert intents.items[answer["intent_id"]]["fields"] == {
        "status": "Read",
        "date_finished": "2026-11-13",
    }
    assert answer["derived"] == {}


def test_a_remote_add_as_read_with_no_date_says_how_it_will_be_dated(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a remote server that can queue
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )
    server, _ = queuing(ReplicaStore.from_shelf(shelved))

    # When the model adds a book as Read, naming no date
    answer = payload(
        call("add_book", {"google_books_id": "mist-1", "status": "Read"}, server=server)
    )

    # Then it is told a finish date will be set, so it can ask whether that
    # is right while the person is still there (ADR 0024)
    assert list(answer["derived"]) == ["date_finished"]


def test_a_local_add_as_read_reports_the_date_it_set(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a volume Google Books knows, and a Shelf to write to
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )

    # When the model adds it as Read, naming no date
    answer = payload(call("add_book", {"google_books_id": "mist-1", "status": "Read"}))

    # Then the note is dated, and the answer says the Library chose the date
    assert answer["outcome"] == "created"
    assert answer["book"]["date_finished"] == answer["derived"]["date_finished"]


def test_a_local_add_sets_the_rating_it_was_given(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a volume Google Books knows, and a Shelf to write to
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )

    # When the model adds a book someone finished and rated
    answer = payload(
        call(
            "add_book",
            {"google_books_id": "mist-1", "status": "Read", "rating": 5},
        )
    )

    # Then the note carries the rating, in one call (#265)
    assert answer["outcome"] == "created"
    found = payload(call("search_library", {"query": "mistborn"}))
    assert [b["rating"] for b in found["books"]] == ["5"]


def test_a_remote_add_carries_its_rating_through_sync(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a remote server that can queue
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )
    server, intents = queuing(ReplicaStore.from_shelf(shelved))

    # When the model adds a book someone finished and rated
    answer = payload(
        call(
            "add_book",
            {
                "google_books_id": "mist-1",
                "status": "Read",
                "date_finished": "2026-11-13",
                "rating": 5,
            },
            server=server,
        )
    )

    # Then the rating travels in the Intent - a queued add has no Libris ID
    # until sync, so update_book could not have set it in the same
    # conversation (#265)
    assert answer["outcome"] == "queued"
    assert intents.items[answer["intent_id"]]["fields"]["rating"] == 5

    # And when sync applies it, the note carries the rating
    shelf.forget_indexes()
    apply_pending(shelved, intents)
    shelf.forget_indexes()
    found = payload(call("search_library", {"query": "mistborn"}))
    assert [b["rating"] for b in found["books"]] == ["5"]


@pytest.mark.parametrize("tool", ["add_book", "update_book"])
def test_the_rating_range_rides_in_the_schema(shelved: Path, tool: str) -> None:
    # Given the tools that write
    tools = {t.name: t for t in list_tools()}

    # When the rating's schema is read, as a model reads it before a call
    rating = tools[tool].input_schema["properties"]["rating"]
    bounded = [rating, *rating.get("anyOf", [])]

    # Then it says 1 to 5, rather than the model learning it from a refusal
    assert any(b.get("minimum") == 1 and b.get("maximum") == 5 for b in bounded)


def test_add_book_takes_every_reading_field_update_book_does(shelved: Path) -> None:
    # Given the two tools that write
    tools = {t.name: t for t in list_tools()}
    adds = set(tools["add_book"].input_schema["properties"])
    updates = set(tools["update_book"].input_schema["properties"])

    # Then whatever can be changed can also be set on the way in. A queued add
    # cannot be updated until sync, so a field only update_book takes is one a
    # remote conversation cannot set at all - rating was (#265). Removing a tag
    # is the exception: a new book has none to remove.
    assert updates - {"libris_id", "remove_tags"} <= adds


@pytest.mark.parametrize("tool", ["add_book", "update_book"])
def test_the_write_tools_take_every_reader_field(shelved: Path, tool: str) -> None:
    # Given the Library's own list of what a reader may set
    from libris.note_format import READER_FIELDS, TAG_ADDITIONS

    # When a write tool's schema is read
    taken = set({t.name: t for t in list_tools()}[tool].input_schema["properties"])

    # Then it takes every one of them, so a field added to READER_FIELDS fails
    # here until a tool takes it. referred_by was missing for no stated reason
    # (#267). Tags are taken as additions, never whole: a write that set them
    # would drop the reader's `review` tag, which 260 notes carry (#269).
    assert READER_FIELDS - {"tags"} <= taken
    assert TAG_ADDITIONS in taken
    assert "tags" not in taken


def _libris_id(title: str) -> str:
    """The Libris ID search_library reports for the one book with this title."""
    found = payload(call("search_library", {"query": title}))
    (book,) = [b for b in found["books"] if b["title"] == title]
    return book["libris_id"]


def test_an_update_records_who_recommended_the_book(shelved: Path) -> None:
    # Given Dune, which nobody is recorded as recommending
    dune = _libris_id("Dune")

    # When the model records the referral
    answer = payload(
        call(
            "update_book",
            {"libris_id": dune, "referred_by": "The White Coat Investor"},
        )
    )

    # Then the note holds it, and the answer and a later search both report it
    assert answer["book"]["referred_by"] == "The White Coat Investor"
    note = BookNote.read(Path(answer["book"]["path"]))
    assert note.frontmatter["referred_by"] == "The White Coat Investor"
    shelf.forget_indexes()
    found = payload(call("search_library", {"query": "dune"}))
    assert [b["referred_by"] for b in found["books"]] == ["The White Coat Investor"]


def _link_the_referral(path: Path, line: str) -> None:
    """Write the referral as a person would in Obsidian, replacing Libris's."""
    content = path.read_text(encoding="utf-8")
    (old,) = [ln for ln in content.split("\n") if ln.startswith("referred_by:")]
    path.write_text(content.replace(old, line), encoding="utf-8", newline="")
    shelf.forget_indexes()


def _referral_on_disk(path: Path) -> object:
    """The referral as the file holds it, before the loader unlinks it."""
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])[
        "referred_by"
    ]


def test_a_linked_referral_survives_and_a_new_one_arrives_plain(
    shelved: Path,
) -> None:
    # Given Dune, whose referral the person linked to its note in Obsidian
    dune = _libris_id("Dune")
    path = Path(
        payload(call("update_book", {"libris_id": dune, "referred_by": "Reddit"}))[
            "book"
        ]["path"]
    )
    _link_the_referral(path, "referred_by: '[[Reddit]]'")

    # When an unrelated field changes
    answer = payload(call("update_book", {"libris_id": dune, "priority": "30 - High"}))

    # Then the link is kept on disk and the tool reports the plain name (ADR 0038)
    assert _referral_on_disk(path) == "[[Reddit]]"
    assert answer["book"]["referred_by"] == "Reddit"

    # And setting the same name again keeps the link, since the name has not changed
    call("update_book", {"libris_id": dune, "referred_by": "Reddit"})
    assert _referral_on_disk(path) == "[[Reddit]]"

    # But a new referral has no link to find, so it is written plain
    call("update_book", {"libris_id": dune, "referred_by": "Ali Abdaal"})
    assert _referral_on_disk(path) == "Ali Abdaal"


def test_a_referral_held_as_a_list_reports_every_name(shelved: Path) -> None:
    # Given a note naming two referrers, as one on the Shelf does
    dune = _libris_id("Dune")
    path = Path(
        payload(call("update_book", {"libris_id": dune, "referred_by": "x"}))["book"][
            "path"
        ]
    )
    _link_the_referral(
        path, "referred_by:\n  - Ali Abdaal\n  - '[[White Coat Investor]]'"
    )

    # When it is searched for
    found = payload(call("search_library", {"query": "dune"}))

    # Then both names reach the model, unlinked, rather than a Python list's repr
    assert [b["referred_by"] for b in found["books"]] == [
        "Ali Abdaal, White Coat Investor"
    ]


def test_a_remote_add_carries_its_referral_through_sync(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a remote server that can queue
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )
    server, intents = queuing(ReplicaStore.from_shelf(shelved))

    # When the model adds a book someone recommended
    answer = payload(
        call(
            "add_book",
            {"google_books_id": "mist-1", "referred_by": "The White Coat Investor"},
            server=server,
        )
    )

    # Then the referral travels in the Intent, since update_book cannot reach a
    # queued add before sync
    assert answer["outcome"] == "queued"
    fields = intents.items[answer["intent_id"]]["fields"]
    assert fields["referred_by"] == "The White Coat Investor"

    # And when sync applies it, the note carries the referral
    shelf.forget_indexes()
    apply_pending(shelved, intents)
    shelf.forget_indexes()
    found = payload(call("search_library", {"query": "mistborn"}))
    assert [b["referred_by"] for b in found["books"]] == ["The White Coat Investor"]


# --- tags, added and removed by name (#269) ---


def _tag(title: str, tags: list[object]) -> Path:
    """Give a book these tags, as a person would in Obsidian, and return its note."""
    from libris.markdown import set_frontmatter_fields

    found = payload(call("search_library", {"query": title}))
    (book,) = [b for b in found["books"] if b["title"] == title]
    path = Path(book["path"])
    set_frontmatter_fields(path, {"tags": tags})
    shelf.forget_indexes()
    return path


def _tags_on_disk(path: Path) -> list[object]:
    """The tags as the file holds them, type tags and all."""
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])["tags"]


def test_a_search_reports_the_readers_tags_and_not_the_type_tags(shelved: Path) -> None:
    # Given Dune, tagged by its reader, and carrying OSK's type tags as every note does
    path = _tag("Dune", ["review", "Sci-Fi"])
    assert "type/book" in _tags_on_disk(path)

    # When it is searched for
    found = payload(call("search_library", {"query": "dune"}))

    # Then the model sees the reader's tags, which a change would act on, and
    # nothing of OSK's
    assert [b["tags"] for b in found["books"]] == [["review", "Sci-Fi"]]


def test_adding_a_tag_keeps_the_ones_the_reader_set(shelved: Path) -> None:
    # Given Dune, which its reader tagged for review
    path = _tag("Dune", ["review"])

    # When the model adds a tag
    answer = payload(
        call("update_book", {"libris_id": _libris_id("Dune"), "add_tags": ["reread"]})
    )

    # Then the reader's tag is still there beside it, and so are OSK's - a write
    # that set tags whole would have dropped `review`
    assert sorted(answer["book"]["tags"]) == ["reread", "review"]
    assert {"review", "reread", "type/book"} <= set(_tags_on_disk(path))


def test_removing_a_tag_takes_only_that_one(shelved: Path) -> None:
    # Given Dune with the reader's tags, one of them a stray number YAML reads as
    # an int, as five notes on the Shelf hold
    path = _tag("Dune", ["review", "Reread", 1])

    # When the model removes two of them, spelled differently from the note
    answer = payload(
        call(
            "update_book",
            {"libris_id": _libris_id("Dune"), "remove_tags": ["reread", "1"]},
        )
    )

    # Then exactly those go, matched as Obsidian matches tags, and the rest stay
    assert answer["book"]["tags"] == ["review"]
    assert "type/book" in _tags_on_disk(path)


def test_removing_a_tag_the_book_does_not_have_changes_nothing(shelved: Path) -> None:
    # Given Dune, tagged for review
    path = _tag("Dune", ["review"])
    before = path.read_bytes()

    # When the model removes a tag it does not carry
    answer = payload(
        call("update_book", {"libris_id": _libris_id("Dune"), "remove_tags": ["x"]})
    )

    # Then the note is not rewritten
    assert answer["book"]["tags"] == ["review"]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"add_tags": ["type/book"]}, "type tags"),
        ({"add_tags": ["to read"]}, "add_tags"),
        ({"add_tags": ["1984"]}, "add_tags"),
        ({"add_tags": ["reread"], "remove_tags": ["Reread"]}, "both added and removed"),
        ({"remove_tags": ["type/book"]}, "type tags"),
    ],
    ids=["a type tag", "a space", "digits alone", "both ways", "removing a type tag"],
)
def test_a_tag_change_the_library_would_not_write_is_refused(
    shelved: Path, arguments: dict, said: str
) -> None:
    # Given Dune, tagged for review
    path = _tag("Dune", ["review"])
    before = path.read_bytes()

    # When the model asks for a tag change the Library refuses
    result = call("update_book", {"libris_id": _libris_id("Dune"), **arguments})

    # Then it is told why, and the note is untouched
    assert result.is_error
    assert said in text(result)
    assert path.read_bytes() == before


def test_a_remote_tag_change_applies_to_the_note_as_sync_finds_it(
    shelved: Path,
) -> None:
    # Given Dune tagged for review, and a replica that has seen that
    path = _tag("Dune", ["review", "Sci-Fi"])
    server, intents = queuing(ReplicaStore.from_shelf(shelved))
    dune = _libris_id("Dune")

    # When the model adds one tag and removes another, remotely
    answer = payload(
        call(
            "update_book",
            {"libris_id": dune, "add_tags": ["reread"], "remove_tags": ["Sci-Fi"]},
            server=server,
        )
    )

    # Then the change is queued as a change, not as the tags it would leave
    assert answer["outcome"] == "queued"
    assert intents.items[answer["intent_id"]]["fields"] == {
        "add_tags": ["reread"],
        "remove_tags": ["Sci-Fi"],
    }

    # And a tag the reader adds in Obsidian before sync runs survives it,
    # because the change is applied to the note, not to the replica's copy
    _tag("Dune", ["review", "Sci-Fi", "favourite"])
    apply_pending(shelved, intents)
    shelf.forget_indexes()
    assert sorted(t for t in _tags_on_disk(path) if "/" not in t) == [
        "favourite",
        "reread",
        "review",
    ]


def test_a_tag_written_with_its_hash_is_the_same_tag(shelved: Path) -> None:
    # Given Dune holding `#review`, as `libris add --tags '#review'` writes it
    path = _tag("Dune", ["#review", "Sci-Fi"])
    dune = _libris_id("Dune")

    # When the model adds `review`, then removes it
    added = payload(call("update_book", {"libris_id": dune, "add_tags": ["review"]}))
    removed = payload(
        call("update_book", {"libris_id": dune, "remove_tags": ["review"]})
    )

    # Then the add found it already held, and the removal took it out: compared
    # as written, one wrote a second spelling and the other missed (#270 review)
    assert added["book"]["tags"] == ["#review", "Sci-Fi"]
    assert removed["book"]["tags"] == ["Sci-Fi"]
    assert "#review" not in _tags_on_disk(path)


def test_a_queued_answer_does_not_claim_the_book_has_no_tags(shelved: Path) -> None:
    # Given Dune, tagged for review, and a remote server that can queue
    _tag("Dune", ["review"])
    server, _ = queuing(ReplicaStore.from_shelf(shelved))

    # When the model queues an unrelated change
    answer = payload(
        call(
            "update_book",
            {"libris_id": _libris_id("Dune"), "priority": "30 - High"},
            server=server,
        )
    )

    # Then the lists it did not read are unknown, not empty: an empty list says
    # the book has none, and Dune has `review` (#270 review)
    assert answer["book"]["tags"] is None
    assert answer["book"]["consumed_via"] is None


_TAGS_OBSIDIAN_READS = [
    "reread",
    "2026-12",
    "2026/12",
    "_",
    "a/b-c",
    "#review",
    "Sci-Fi",
]
_NOT_TAGS = ["1984", "#1984", "to read", "a!b", "a.b", ""]


@pytest.mark.parametrize("tag", _TAGS_OBSIDIAN_READS)
def test_any_tag_obsidian_reads_can_be_added(shelved: Path, tag: str) -> None:
    # Given Dune
    # When the model adds a tag Obsidian reads as one - not digits alone, so
    # `2026-12` is one, which the schema once refused (#270 review)
    answer = call("update_book", {"libris_id": _libris_id("Dune"), "add_tags": [tag]})

    # Then it is written
    assert not answer.is_error, text(answer)
    assert payload(answer)["book"]["tags"] == [tag.removeprefix("#")]


@pytest.mark.parametrize("tool", ["add_book", "update_book"])
def test_the_schema_and_the_library_agree_on_what_a_tag_is(
    shelved: Path, tool: str
) -> None:
    # Given the pattern a model reads, and the check the Library writes by
    import re

    from libris.note_format import InvalidFieldValue, read_tag_change

    schema = {t.name: t for t in list_tools()}[tool].input_schema["properties"]
    (branch,) = [b for b in schema["add_tags"]["anyOf"] if b.get("type") == "array"]
    pattern = re.compile(branch["items"]["pattern"])

    def library_accepts(tag: str) -> bool:
        try:
            read_tag_change("add_tags", [tag])
        except InvalidFieldValue:
            return False
        return True

    # Then for every tag, each says the same: two statements of one rule drift
    # unless something holds them together, and they had (#270 review)
    for tag in _TAGS_OBSIDIAN_READS + _NOT_TAGS:
        assert bool(pattern.search(tag)) == library_accepts(tag), tag


def test_a_queued_tag_change_waits_for_tags_the_note_must_fix(shelved: Path) -> None:
    # Given Dune, whose tags were saved as a number - no list to change
    path = _tag("Dune", [])
    from libris.markdown import set_frontmatter_fields

    set_frontmatter_fields(path, {"tags": 42})
    shelf.forget_indexes()
    server, intents = queuing(ReplicaStore.from_shelf(shelved))
    dune = _libris_id("Dune")
    answer = payload(
        call("update_book", {"libris_id": dune, "add_tags": ["reread"]}, server=server)
    )

    # When sync meets it
    report = apply_pending(shelved, intents)

    # Then it waits rather than being rejected: the change was fine, the note is
    # what needs fixing, and a rejected change is never tried again (#270 review)
    assert report.rejected == []
    assert [s.intent_id for s in report.waiting] == [answer["intent_id"]]

    # And once the reader fixes the tags, the next sync applies it
    set_frontmatter_fields(path, {"tags": ["review"]})
    shelf.forget_indexes()
    report = apply_pending(shelved, intents)
    assert [s.intent_id for s in report.applied] == [answer["intent_id"]]
    assert {"review", "reread"} <= set(_tags_on_disk(path))


def test_a_local_add_writes_the_tags_it_was_given(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a volume Google Books knows, and a Shelf to write to
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )

    # When the model adds it with a tag
    answer = payload(
        call("add_book", {"google_books_id": "mist-1", "add_tags": ["#reread"]})
    )

    # Then the new note carries it, the `#` a person writes in prose dropped,
    # beside OSK's type tags
    assert answer["outcome"] == "created"
    assert answer["book"]["tags"] == ["reread"]
    assert "type/book" in _tags_on_disk(Path(answer["book"]["path"]))


def test_a_remote_add_absorbed_into_a_held_book_adds_to_its_tags(
    shelved: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch
) -> None:
    # Given Dune on the Shelf, tagged for review, and a replica that has not
    # seen it yet - so a remote add of Dune is queued rather than answered
    path = _tag("Dune", ["review"])
    item = {
        "id": "v-dune",
        "volumeInfo": {"title": "Dune", "authors": ["Frank Herbert"]},
    }
    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(item))
    server, intents = queuing(ReplicaStore.from_shelf(tmp_path_factory.mktemp("empty")))

    # When the model adds it with a tag, and sync absorbs the add into Dune
    answer = payload(
        call(
            "add_book",
            {"google_books_id": "v-dune", "add_tags": ["reread"]},
            server=server,
        )
    )
    assert answer["outcome"] == "queued"
    shelf.forget_indexes()
    report = apply_pending(shelved, intents)

    # Then the tag joins the reader's rather than replacing them
    assert [s.title for s in report.absorbed] == ["Dune"]
    assert {"review", "reread"} <= set(_tags_on_disk(path))


def test_an_add_with_a_tag_the_library_would_not_write_is_refused(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a remote server that can queue
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )
    server, intents = queuing(ReplicaStore.from_shelf(shelved))

    # When the model adds a book with one of OSK's type tags
    result = call(
        "add_book",
        {"google_books_id": "mist-1", "add_tags": ["type/book"]},
        server=server,
    )

    # Then it is told why, and nothing is queued
    assert result.is_error
    assert "type tags" in text(result)
    assert intents.items == {}


def test_an_add_with_a_date_that_is_not_a_day_is_refused_readably(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a remote server that can queue
    monkeypatch.setattr(
        "libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(_MISTBORN_VOLUME)
    )
    server, intents = queuing(ReplicaStore.from_shelf(shelved))

    # When the model passes a finish date in prose
    result = call(
        "add_book",
        {"google_books_id": "mist-1", "status": "Read", "date_finished": "last week"},
        server=server,
    )

    # Then it is told the shape a date takes, and nothing is queued
    assert result.is_error
    assert "YYYY-MM-DD" in text(result)
    assert intents.items == {}


def test_a_remote_add_of_a_book_held_is_answered_from_the_replica(
    shelved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a replica that holds Dune, and Google Books' Dune
    item = {
        "id": "v-dune",
        "volumeInfo": {"title": "Dune", "authors": ["Frank Herbert"]},
    }
    monkeypatch.setattr("libris.mcp_server.GoogleBooksClient", lambda: _OneVolume(item))
    server, intents = queuing(ReplicaStore.from_shelf(shelved))

    # When the model adds it remotely
    answer = payload(call("add_book", {"google_books_id": "v-dune"}, server=server))

    # Then it is held, the answer says how fresh that is, and nothing is queued
    assert answer["outcome"] == "already_present"
    assert answer["guarantee"] == "replica"
    assert answer["book"]["libris_id"]
    assert intents.items == {}


def test_without_a_shelf_an_update_writes_nothing_and_says_why(shelved: Path) -> None:
    # Given a book the replica knows about
    replica = ReplicaStore.from_shelf(shelved)
    dune = payload(call("search_library", {"query": "dune"}))["books"][0]
    note = Path(dune["path"])
    before = note.read_bytes()

    # When the model marks it Read through the remote server
    result = call(
        "update_book",
        {"libris_id": dune["libris_id"], "status": "Read"},
        server=remote(replica),
    )

    # Then it is told nothing was written, and the note is untouched
    assert result.is_error
    assert "Nothing was written" in text(result)
    assert note.read_bytes() == before


def test_a_remote_update_is_queued_and_says_so(shelved: Path) -> None:
    # Given a remote server that can queue, and Oathbringer on its replica
    server, intents = queuing(ReplicaStore.from_shelf(shelved))
    oathbringer = payload(call("search_library", {"query": "oathbringer"}))["books"][0]
    before = Path(oathbringer["path"]).read_bytes()

    # When the model says it is being read again
    answer = payload(
        call(
            "update_book",
            {"libris_id": oathbringer["libris_id"], "status": "Reading"},
            server=server,
        )
    )

    # Then it is told the change is queued, on the replica's guarantee, which
    # Book it names, and that the start date is the Library's to set at sync
    assert answer["outcome"] == "queued"
    assert answer["guarantee"] == "replica"
    assert answer["book"]["libris_id"] == oathbringer["libris_id"]
    assert answer["book"]["title"] == "Oathbringer"
    # Not the replica's old status, which would read as the change having failed
    assert answer["book"]["status"] is None
    assert "date_started" in answer["derived"]
    # And the Intent carries only the field it changes
    document = intents.items[answer["intent_id"]]
    assert document["fields"] == {"status": "Reading"}
    # And the Shelf is untouched
    assert Path(oathbringer["path"]).read_bytes() == before


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"libris_id": "01J0000000000000000000000Z", "status": "Read"}, "No Book"),
        ({"status": "Read", "consumed_via": []}, "consumed_via"),
    ],
    ids=["unknown id", "empty value"],
)
def test_a_remote_update_that_cannot_apply_is_refused_and_not_queued(
    shelved: Path, arguments: dict, said: str
) -> None:
    # Given a remote server that can queue
    server, intents = queuing(ReplicaStore.from_shelf(shelved))
    dune = payload(call("search_library", {"query": "dune"}))["books"][0]
    arguments = {"libris_id": dune["libris_id"], **arguments}

    # When the model sends an update the Library could not apply
    result = call("update_book", arguments, server=server)

    # Then it is told why while it can still say so, and nothing is queued
    assert result.is_error
    assert said in text(result)
    assert "Nothing was queued" in text(result)
    assert intents.items == {}


def test_a_remote_server_offers_the_same_tools_with_the_same_schemas(
    shelved: Path,
) -> None:
    # Given the server built for each location
    async def tools(server: MCPServer) -> dict[str, dict]:
        async with Client(server) as client:
            return {t.name: t.input_schema for t in (await client.list_tools()).tools}

    here = anyio.run(tools, create_server())
    there = anyio.run(tools, remote(ReplicaStore.from_shelf(shelved)))

    # Then a client sees exactly the same tools either way (ADR 0020)
    assert there == here
