"""Store data models, exceptions, constants, row mappers and pure helpers."""

from __future__ import annotations

import json
import sqlite3
import sys
import unicodedata
from dataclasses import dataclass, field
from typing import Any, cast


def _hook[T](name: str, default: T) -> T:
    """Resolve a module-level hook via `eugene_plexus_workbench.store` so monkeypatches
    on the package continue to take effect across submodules."""
    mod = sys.modules.get("eugene_plexus_workbench.store")
    if mod is None:
        return default
    return cast(T, getattr(mod, name, default))


class StoreProblem(RuntimeError):
    """The store cannot be opened, for a reason Workbench can name itself.

    The exception's own text is the whole account, with every path in it, and goes to the log.
    `public` says the same with none: a file by its own name alone. A Workbench that cannot open
    its store cannot sign anyone in, so what it says on `/healthz`, to the API and on its page is
    said to whoever asks (`app.py`).
    """

    def __init__(self, message: str, public: str) -> None:
        super().__init__(message)
        self.public = public


def public_cause(exc: BaseException) -> str:
    """Why `exc` stopped the store opening, in words that name no directory.

    Only what is known to carry none is passed on. SQLite's own messages name a table or a
    kind of fault, never a file. An operating system error is its `strerror`: its text adds the
    path. Anything else is named by its type, and the log has the rest.
    """
    if isinstance(exc, StoreProblem):
        return exc.public
    if isinstance(exc, sqlite3.Error):
        return str(exc) or type(exc).__name__
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return f"an unexpected {type(exc).__name__}"


#: The states of a removed person (row 7). `held`: removed before Eugene ever confirmed them,
#: so hidden with no delete date until the owner chooses. `hidden`: hidden, and deleted
#: `removedPeopleDays` after `clock_from`. `kept`: the owner pressed Keep. `purging`: being
#: deleted (resumed after a restart). `purged`: deleted; the row keeps the id, name and dates.
REMOVED_STATES = ("held", "hidden", "kept", "purging", "purged")


#: The states whose data is still there and hidden from every read.
HIDDEN_STATES = ("held", "hidden", "kept", "purging")


#: The people whose data is hidden from every read (row 7): removed from Eugene, not yet deleted.
_HIDDEN = (
    "(SELECT sub FROM removed_people WHERE state IN ("
    + ", ".join(f"'{s}'" for s in HIDDEN_STATES)
    + "))"
)


@dataclass
class Person:
    sub: str
    name: str
    role: str
    username: str | None = None
    #: The email Eugene's ID token carried, if any (row 7: kept with a removed person's data).
    email: str | None = None
    #: The permission groups Eugene's sign-in said they are in, as `{id, name}` (row 70c), or
    #: None when Eugene said nothing of groups (an Eugene from before row 70).
    groups: list[dict[str, str]] | None = None
    #: The policies their groups set (`PoliciesInEffect`, `setBy` included), or None as above.
    policies: dict[str, Any] | None = None
    # Request-only context. Never persisted with the person or sent to a browser.
    session_id: str | None = None

    @property
    def is_owner(self) -> bool:
        return self.role == "operator"


@dataclass
class SessionRow:
    id_hash: str
    secret_hash: str
    sub: str
    refresh_token: str | None
    access_expires_at: float
    created_at: float
    expires_at: float
    access_token: str | None = None


@dataclass
class Chat:
    id: str
    owner: str
    title: str
    model: str | None
    created_at: float
    updated_at: float
    settings: dict[str, Any] = field(default_factory=dict)
    search: bool = False
    #: What the first request that carried notes was sent, kept so every later
    #: turn sends the same bytes (the engine's prompt cache) and the page can
    #: say exactly what was sent (`memory.Snapshot`'s JSON). None until then.
    memory_snapshot: dict[str, Any] | None = None
    #: MV7: the project the chat is in, or None.
    project_id: str | None = None


@dataclass
class Project:
    """A person's project (MV7): a named group of chats with its own notes."""

    id: str
    owner: str
    name: str
    created_at: float
    updated_at: float
    #: Whether its chats are given the person's general notes too.
    general_memory: bool = True
    #: Whether its chats search My documents too (MV7b).
    general_documents: bool = True
    model: str | None = None


@dataclass
class MemoryNote:
    """One thing a person asked Workbench to remember (`memory.py`)."""

    id: str
    owner: str
    text: str
    kind: str
    created_at: float
    updated_at: float
    status: str = "active"
    pinned: bool = False
    #: Who wrote it: `typed` on the Memory page, `said` as a command in a
    #: chat, `button` from a message's Remember, `suggested` and `imported`
    #: for the slices that follow.
    source: str = "typed"
    source_chat_id: str | None = None
    source_message_id: str | None = None
    quote: str | None = None
    expires_at: str | None = None
    revisit_at: str | None = None
    last_used_at: float | None = None
    use_count: int = 0
    #: For a suggestion: the id of the note it would replace ("Keep new").
    replaces: str | None = None
    #: For a note a connection suggested (MR9b): its id, and its name at the time.
    source_connection_id: str | None = None
    source_connection: str | None = None
    #: MV1. The note's Markdown body, or None when it was not read (a list reads only
    #: its length, `body_chars`).
    body: str | None = ""
    body_chars: int = 0
    #: When this version became the current one; when it was replaced, and by which.
    valid_from: float | None = None
    superseded_at: float | None = None
    superseded_by: str | None = None
    #: The tags on the note, as the person's list writes them, in list order.
    tags: list[str] = field(default_factory=list)
    #: For a suggestion: the tags it came with, some perhaps not on the list.
    proposed_tags: list[str] = field(default_factory=list)
    #: MV3. The model that wrote it and the write policy in effect then (`memory_policy`'s
    #: JSON), both None for the person's own; whether it was kept with nobody approving it;
    #: when the person first saw it (call 12: an unseen kept note stays on the machines).
    model: str | None = None
    policy: str | None = None
    auto: bool = False
    seen_at: float | None = None
    #: MV7: the project the note is kept to, or None for a general note.
    project_id: str | None = None


@dataclass
class FolderRecord:
    """A granted folder a person pointed their Documents at (`knowledge/folder_sync.py`): which
    grant, what the owner called it, the person's own rules for it, and how it stands. `status` is
    `active`, or `withdrawn` once the owner took the grant away (its documents are gone and the
    record stays, with `problem` saying so, until the person dismisses it). `problem` is what is
    wrong now, as `{code, message, at}`; `report` what the last check found; `synced_at` when a
    check last finished well and `checked_at` when one last ended, either way."""

    owner: str
    grant_id: str
    name: str
    added_at: float
    ignore: list[str] = field(default_factory=list)
    include_hidden: bool = False
    use_gitignore: bool = True
    status: str = "active"
    problem: dict[str, Any] | None = None
    report: dict[str, Any] | None = None
    synced_at: float | None = None
    checked_at: float | None = None
    project_id: str | None = None


class MemoryFull(Exception):
    """The person has as many notes as this install allows."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"{limit} notes is the limit")
        self.limit = limit


class TagListFull(Exception):
    """The person's tag list has as many tags as it may."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"{limit} tags is the limit")
        self.limit = limit


#: Tags one person's list may hold.
MAX_TAGS = 1000


#: What a kept `search_memory` result becomes when a note it named is deleted (MV1).
FORGOTTEN_RESULT = "A note this search found was deleted since, so its result is not kept."


#: MV3b: what a kept `remember` call says once the person removed the note it kept.
REMOVED_RESULT = "The person removed this note."


#: What a kept `search_chats` result becomes when a chat it quoted is deleted (MV2).
FORGOTTEN_CHAT = "A chat this search found was deleted since, so its result is not kept."


#: The server id a kept `search_chats` call is known by (`tools.CHATS_SERVER`).
CHATS_SERVER = "past-chats"


def tag_key(tag: str) -> str:
    """What makes two tags one tag: the words, ignoring case and Unicode's forms."""
    return " ".join(unicodedata.normalize("NFKC", tag).casefold().split())


#: A note's columns without its body, which can be 20,000 characters: what a list reads.
_NOTE_LIST = (
    "id, owner, text, kind, status, pinned, source, source_chat_id, source_message_id, quote, "
    "expires_at, revisit_at, created_at, updated_at, last_used_at, use_count, replaces, "
    "source_connection_id, source_connection, length(body) AS body_chars, valid_from, "
    "superseded_at, superseded_by, proposed_tags, model, policy, auto, seen_at, project_id"
)


def note_key(text: str) -> str:
    """What makes two notes the same note: their words, ignoring case,
    spacing and the forms Unicode allows for one character."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass
class Message:
    id: str
    chat_id: str
    seq: int
    role: str
    status: str
    created_at: float
    content: str = ""
    reasoning: str = ""
    attachments: list[str] = field(default_factory=list)
    error: str | None = None
    sources: list[dict[str, Any]] = field(default_factory=list)
    searches: int = 0
    search: bool = False
    model: str | None = None
    finish: str | None = None
    finished_at: float | None = None
    #: Where the text written after the reply's last web search begins, in
    #: `content` and `reasoning` (Python indexes). None when nothing marks
    #: one: no search ran, or the reply predates schema 2. Text before it
    #: was written before that search (workbench#1).
    answer_from: int | None = None
    reasoning_from: int | None = None
    tool_rounds: list[dict[str, Any]] = field(default_factory=list)
    #: The message this one follows; None for a chat's first message.
    parent_id: str | None = None
    #: Whether this is the version shown, among those that follow its parent.
    chosen: bool = True
    #: A search provider's required suggestions, as HTML, one per search that
    #: had any, in the order the searches ran. Shown unmodified to the person
    #: who asked; never logged, measured, or sent to a model (GS4).
    search_suggestions: list[str] = field(default_factory=list)
    #: The output cap the gateway sent for this answer and where it came
    #: from (`{"tokens", "source"}`, gateway.yaml `OutputCap`); None when it
    #: sent none or did not say.
    output_cap: dict[str, Any] | None = None
    #: What searching the person's saved documents came to for this answer
    #: (`saved_api.retrieval_view`); None when none was searched.
    retrieval: dict[str, Any] | None = None
    #: What this answer's turn was sent of the person's notes, chosen for it (MV1,
    #: `memory_api.TurnMemory.record`); None when none was.
    memory_used: dict[str, Any] | None = None

    reasoning_tokens: int | None = None
    reasoning_seconds: float | None = None
    branch_name: str | None = None
    #: Row 26: what this answer's last request used, as the backend counted it (`usage`), and
    #: the window the gateway said applied to it; None where it did not say.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    context_length: int | None = None
    #: The gateway said the backend dropped part of the prompt (`prompt_truncated`).
    prompt_truncated: bool | None = None
    #: The summaries of earlier messages this answer was sent (`summaries.record`); None for
    #: an answer from before row 26, or one that never reached the model.
    summaries: list[dict[str, Any]] | None = None


@dataclass
class SummaryRow:
    """One summary of a run of a chat's messages (row 26, `summaries.py`): a new copy of chat
    text, kept with the chat and deleted with it. The messages it stands for never change."""

    id: str
    chat_id: str
    owner: str
    #: The first and last message of the run, on the path it was made from.
    first_id: str
    last_id: str
    #: SHA-256 of the run as it was sent (`long_chats.digest`).
    digest: str
    text: str
    #: The suffix of the block's tags, chosen when it was made.
    nonce: str
    #: The block as sent, and the run it stands for, in tokens.
    tokens: int
    source_tokens: int
    model: str
    made_at: float
    #: What the run carried when it was summarised: `{"notes": bool, "chats": bool}`.
    carries: dict[str, bool] = field(default_factory=dict)
    #: The summary stopped at its limit.
    cut: bool = False
    #: `auto`, `overflow` (after a backend refused the chat as too long) or `merge`.
    how: str = "auto"
    instruction: int = 1


@dataclass
class FileRecord:
    id: str
    owner: str
    #: The chat it is attached to, or None for a media file.
    chat_id: str | None
    name: str
    media_type: str
    size: int
    created_at: float
    #: The media row it belongs to, or None for an attachment.
    media_id: str | None = None
    #: An image's own pixel size, read from its bytes (§2.4).
    width: int | None = None
    height: int | None = None
    #: What was read from a document (`knowledge/reader.py`): its `state`
    #: (`reading`, `ready`, `skipped`, `failed`), how large its text is in
    #: tokens, the delimiter suffix its text is sent in, and how much of it the
    #: person chose to read. None for a file that is not a document.
    reading: dict[str, Any] | None = None
    #: The answer a tool made it for (rich content RC3); None for an upload.
    message_id: str | None = None
    #: `upload` (a person's attachment or a media file) or `tool` (a tool's result).
    origin: str = "upload"


class AttachmentGone(Exception):
    """A message names a file its chat no longer has (workbench#3)."""


class FileInUse(Exception):
    """A message refers to the file, so it goes with the chat (workbench#3)."""


@dataclass
class ArtifactRecord:
    """A block of an answer the person changed (`artifacts.py`), with how many revisions
    it has and when the last was saved."""

    id: str
    owner: str
    chat_id: str
    message_id: str
    digest: str
    kind: str
    title: str
    created_at: float
    revisions: int = 0
    updated_at: float = 0.0


@dataclass
class Revision:
    """One revision of an artifact, by the answer (revision 1, when the answer holds it)
    or the person; `source` only when it was asked for."""

    number: int
    author: str
    size: int
    created_at: float
    source: str | None = None


class ArtifactLimit(Exception):
    """An artifact, or a revision of one, past what one keeps; its words say which."""


class StaleRevision(Exception):
    """An edit begun from one revision, when a later one (`last`) has been saved since."""

    def __init__(self, base: int, last: int) -> None:
        super().__init__(f"revision {last} was saved after revision {base}")
        self.base = base
        self.last = last


@dataclass
class MediaRow:
    """One request a media screen sent, or one file brought in (`kind`)."""

    id: str
    owner: str
    #: The screen: images, speech, transcription or video.
    door: str
    #: `made` (a request to the gateway) or `upload` (a file brought in).
    kind: str
    status: str
    created_at: float
    model: str | None = None
    #: What was asked: prompt or text, and the settings sent.
    request: dict[str, Any] = field(default_factory=dict)
    finished_at: float | None = None
    #: What served it: driver, backend, latency, attempts, request id.
    served: dict[str, Any] | None = None
    #: Units as measured: images and sizes, characters, seconds.
    units: dict[str, Any] | None = None
    text: str | None = None
    #: The gateway's words: message, param, status.
    error: dict[str, Any] | None = None
    #: A long job's handle and last poll (video, slice 3).
    job: dict[str, Any] | None = None


def _snapshot(value: str | None) -> dict[str, Any] | None:
    """A chat's saved copy of its notes, or None when it has none or the
    column holds something that is not one (the chat then takes a new copy)."""
    if not value:
        return None
    try:
        found = json.loads(value)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _chat(row: sqlite3.Row) -> Chat:
    return Chat(
        id=row["id"],
        owner=row["owner"],
        title=row["title"],
        model=row["model"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        settings=json.loads(row["settings"] or "{}"),
        search=bool(row["search"]),
        memory_snapshot=_snapshot(row["memory_snapshot"]),
        project_id=row["project_id"] if "project_id" in row.keys() else None,  # noqa: SIM118
    )


def _note(row: sqlite3.Row) -> MemoryNote:
    keys = row.keys()
    return MemoryNote(
        id=row["id"],
        owner=row["owner"],
        text=row["text"],
        kind=row["kind"],
        status=row["status"],
        pinned=bool(row["pinned"]),
        source=row["source"],
        source_chat_id=row["source_chat_id"],
        source_message_id=row["source_message_id"],
        quote=row["quote"],
        expires_at=row["expires_at"],
        revisit_at=row["revisit_at"],
        replaces=row["replaces"],
        source_connection_id=row["source_connection_id"],
        source_connection=row["source_connection"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_used_at=row["last_used_at"],
        use_count=row["use_count"],
        body=row["body"] if "body" in keys else None,
        body_chars=int(row["body_chars"]) if "body_chars" in keys else len(row["body"] or ""),
        valid_from=row["valid_from"],
        superseded_at=row["superseded_at"],
        superseded_by=row["superseded_by"],
        proposed_tags=_tag_list(row["proposed_tags"]),
        model=row["model"] if "model" in keys else None,
        policy=row["policy"] if "policy" in keys else None,
        auto=bool(row["auto"]) if "auto" in keys else False,
        seen_at=row["seen_at"] if "seen_at" in keys else None,
        project_id=row["project_id"] if "project_id" in keys else None,
    )


def _tag_list(value: str | None) -> list[str]:
    try:
        found = json.loads(value) if value else []
    except ValueError:
        return []
    return [str(t) for t in found] if isinstance(found, list) else []


@dataclass
class ConnectionRecord:
    """A connection a person made for an outside app (MR9b, `connections.py`): what it may
    do, until when, and how much it was used. The token itself is never kept."""

    id: str
    owner: str
    name: str
    read_notes: bool
    search_documents: bool
    suggest_notes: bool
    created_at: float
    expires_at: float
    last_used_at: float | None = None
    calls_day: str | None = None
    calls_today: int = 0
    #: MV2: whether it may search the person's past chats (`search_chats`).
    search_chats: bool = False


def _connection(row: sqlite3.Row) -> ConnectionRecord:
    return ConnectionRecord(
        id=row["id"],
        owner=row["owner"],
        name=row["name"],
        read_notes=bool(row["read_notes"]),
        search_documents=bool(row["search_documents"]),
        suggest_notes=bool(row["suggest_notes"]),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        last_used_at=row["last_used_at"],
        calls_day=row["calls_day"],
        calls_today=int(row["calls_today"]),
        search_chats=bool(row["search_chats"]),
    )


#: What a person's memory settings are until they change one. `external` None
#: is "whatever the install's default is" (it is `ask` unless the owner says).
MEMORY_PREFS_DEFAULT: dict[str, Any] = {
    "enabled": True,
    "learn": "off",
    "external": None,
    "use_mode": "relevant",
    "budget_tokens": None,
    # MR8: whether learn is the person's own choice (else it follows the install and the
    # model), whether they turned the offer of suggestions away, and when they were last
    # asked whether a project is still true.
    "learn_set": False,
    "offer_dismissed": False,
    "revisit_asked_at": None,
    # MV1: `budget_tokens` is the pinned block's ceiling, this the relevant memory's a
    # turn; and whether models may search the person's notes (`search_memory`).
    "relevant_budget_tokens": None,
    "search_tool": True,
    # MV2: whether models may search the person's past chats (`search_chats`).
    "chats_tool": True,
    # MV3: the person's write policy, stricter than the owner's or (if the owner lets them)
    # any; None is the owner's.
    "write_policy": None,
    # MV6: when the tidy pass last ran for the person.
    "tidy_at": None,
}


#: At most this many documents a note rests on (MV6).
MAX_NOTE_DOCUMENTS = 20


#: What a person's saved-documents settings are until they change one. `external`
#: None is "whatever the install's default is" (it is `ask` unless the owner says);
#: `new_chats` is whether a new chat starts with Documents on (off: a switch that
#: injects passages into every chat is not one a person did not choose).
DOCUMENTS_PREFS_DEFAULT: dict[str, Any] = {"new_chats": False, "external": None}


def _message(row: sqlite3.Row) -> Message:
    return Message(
        id=row["id"],
        chat_id=row["chat_id"],
        seq=row["seq"],
        role=row["role"],
        status=row["status"],
        created_at=row["created_at"],
        content=row["content"],
        reasoning=row["reasoning"],
        attachments=json.loads(row["attachments"] or "[]"),
        error=row["error"],
        sources=json.loads(row["sources"] or "[]"),
        searches=row["searches"],
        search=bool(row["search"]),
        model=row["model"],
        finish=row["finish"],
        finished_at=row["finished_at"],
        answer_from=row["answer_from"],
        reasoning_from=row["reasoning_from"],
        tool_rounds=json.loads(row["tool_rounds"]),
        parent_id=row["parent_id"],
        chosen=bool(row["chosen"]),
        search_suggestions=json.loads(row["search_suggestions"] or "[]"),
        output_cap=json.loads(row["output_cap"]) if row["output_cap"] else None,
        retrieval=_snapshot(row["retrieval"]),
        memory_used=_snapshot(row["memory_used"]),
        reasoning_tokens=row["reasoning_tokens"],
        reasoning_seconds=row["reasoning_seconds"],
        branch_name=row["branch_name"],
        prompt_tokens=row["prompt_tokens"],
        completion_tokens=row["completion_tokens"],
        cached_tokens=row["cached_tokens"],
        context_length=row["context_length"],
        prompt_truncated=None if row["prompt_truncated"] is None else bool(row["prompt_truncated"]),
        summaries=_json_or_none(row["summaries"]),
    )


def _summary(row: sqlite3.Row) -> SummaryRow:
    carries = _json_or_none(row["carries"])
    return SummaryRow(
        id=row["id"],
        chat_id=row["chat_id"],
        owner=row["owner"],
        first_id=row["first_id"],
        last_id=row["last_id"],
        digest=row["digest"],
        text=row["text"],
        nonce=row["nonce"],
        tokens=row["tokens"],
        source_tokens=row["source_tokens"],
        model=row["model"],
        made_at=row["made_at"],
        carries={k: bool(v) for k, v in carries.items()} if isinstance(carries, dict) else {},
        cut=bool(row["cut"]),
        how=row["how"],
        instruction=row["instruction"],
    )


def _reading(value: str | None) -> dict[str, Any] | None:
    """A file's saved reading, or None when it has none or the column holds
    something that is not one."""
    if not value:
        return None
    try:
        found = json.loads(value)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _file(row: sqlite3.Row) -> FileRecord:
    return FileRecord(
        id=row["id"],
        owner=row["owner"],
        chat_id=row["chat_id"],
        name=row["name"],
        media_type=row["media_type"],
        size=row["size"],
        created_at=row["created_at"],
        media_id=row["media_id"],
        width=row["width"],
        height=row["height"],
        reading=_reading(row["reading"]),
        message_id=row["message_id"],
        origin=row["origin"],
    )


#: An artifact with its revisions counted (`artifacts` joined to `artifact_revisions`).
_ARTIFACT_SELECT = (
    "SELECT a.id, a.owner, a.chat_id, a.message_id, a.digest, a.kind, a.title, a.created_at, "
    "COUNT(r.number) AS revisions, MAX(r.created_at) AS updated_at FROM artifacts a "
    "LEFT JOIN artifact_revisions r ON r.artifact_id = a.id"
)


def _artifact(row: sqlite3.Row) -> ArtifactRecord:
    return ArtifactRecord(
        id=row["id"],
        owner=row["owner"],
        chat_id=row["chat_id"],
        message_id=row["message_id"],
        digest=row["digest"],
        kind=row["kind"],
        title=row["title"],
        created_at=row["created_at"],
        revisions=int(row["revisions"] or 0),
        updated_at=float(row["updated_at"] or row["created_at"]),
    )


def _json_or_none(value: str | None) -> Any:
    return json.loads(value) if value is not None else None


def _media(row: sqlite3.Row) -> MediaRow:
    return MediaRow(
        id=row["id"],
        owner=row["owner"],
        door=row["door"],
        kind=row["kind"],
        status=row["status"],
        created_at=row["created_at"],
        model=row["model"],
        request=json.loads(row["request"] or "{}"),
        finished_at=row["finished_at"],
        served=_json_or_none(row["served"]),
        units=_json_or_none(row["units"]),
        text=row["text"],
        error=_json_or_none(row["error"]),
        job=_json_or_none(row["job"]),
    )


_MEDIA_FIELDS = {"status", "finished_at", "served", "units", "text", "error", "job"}


_MEDIA_JSON = {"served", "units", "error", "job"}


_MESSAGE_FIELDS = {
    "content",
    "reasoning",
    "attachments",
    "status",
    "error",
    "sources",
    "searches",
    "search",
    "model",
    "finish",
    "finished_at",
    "answer_from",
    "reasoning_from",
    "tool_rounds",
    "search_suggestions",
    "output_cap",
    "retrieval",
    "memory_used",
    "reasoning_tokens",
    "reasoning_seconds",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "context_length",
    "prompt_truncated",
    "summaries",
}


_CHAT_FIELDS = {"title", "model", "settings", "search", "updated_at", "project_id"}


_JSON_FIELDS = {
    "attachments",
    "sources",
    "settings",
    "tool_rounds",
    "search_suggestions",
    "output_cap",
    "retrieval",
    "memory_used",
    "summaries",
}


def interrupt_tools(rounds: list[dict[str, Any]]) -> None:
    for turn in rounds:
        for call in turn["calls"]:
            if call["status"] == "running":
                call.update(
                    status="uncertain",
                    result="The call was interrupted. It may have acted. "
                    "Check the server before trying again.",
                )
            elif call["status"] == "pending":
                call.update(status="cancelled", result="The call was not approved and did not run.")
            elif call["status"] == "signing":
                # Sent again while it waited (J14b): signed at the machine, it
                # may have run on the last try.
                call.pop("held", None)
                call.update(
                    status="uncertain",
                    result="The call was interrupted while it waited for your signature. If you "
                    "signed it on the machine, it may have run. Check before trying again.",
                )


_FOLDER_FIELDS = frozenset(
    {
        "name",
        "ignore",
        "include_hidden",
        "use_gitignore",
        "status",
        "problem",
        "report",
        "synced_at",
        "checked_at",
        "project_id",
    }
)


def _folder_record(row: sqlite3.Row) -> FolderRecord:
    def loaded(text: str | None, empty: Any) -> Any:
        if text is None:
            return empty
        try:
            return json.loads(text)
        except ValueError:
            return empty

    ignore = loaded(row["ignore"], [])
    problem = loaded(row["problem"], None)
    report = loaded(row["report"], None)
    return FolderRecord(
        owner=row["owner"],
        grant_id=row["grant_id"],
        name=row["name"],
        added_at=row["added_at"],
        ignore=[str(p) for p in ignore] if isinstance(ignore, list) else [],
        include_hidden=bool(row["include_hidden"]),
        use_gitignore=bool(row["use_gitignore"]),
        status=row["status"],
        problem=problem if isinstance(problem, dict) else None,
        report=report if isinstance(report, dict) else None,
        synced_at=row["synced_at"],
        checked_at=row["checked_at"],
        project_id=row["project_id"],
    )


def _encode_folder(column: str, value: Any) -> Any:
    if column in ("ignore", "problem", "report"):
        return json.dumps(value) if value is not None else None
    if isinstance(value, bool):
        return int(value)
    return value


def _encode(column: str, value: Any) -> Any:
    if column in _JSON_FIELDS:
        return json.dumps(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _groups(tree: list[Message]) -> dict[str | None, list[Message]]:
    """Each group of versions, under the message they follow, oldest first."""
    groups: dict[str | None, list[Message]] = {}
    for message in tree:
        groups.setdefault(message.parent_id, []).append(message)
    return groups


def path(tree: list[Message], via: str | None = None) -> list[Message]:
    """The chat as shown, from all of its rows in `seq` order.

    From the chosen first message, each message's chosen version follows.
    With `via`, the path through that message instead: what it follows on
    its own branch, it, then its own chosen versions after it. An unknown
    `via` is an empty path.
    """
    groups = _groups(tree)
    out: list[Message] = []
    seen: set[str] = set()
    at: str | None = None
    if via is not None:
        by_id = {m.id: m for m in tree}
        node = by_id.get(via)
        if node is None:
            return []
        while node is not None and node.id not in seen:
            out.append(node)
            seen.add(node.id)
            node = by_id.get(node.parent_id) if node.parent_id is not None else None
        out.reverse()
        at = via
    while group := groups.get(at):
        # Exactly one is chosen; were none, the newest is shown, not nothing.
        step = next((m for m in group if m.chosen), group[-1])
        if step.id in seen:
            break
        out.append(step)
        seen.add(step.id)
        at = step.id
    return out


def versions(tree: list[Message]) -> dict[str, dict[str, Any]]:
    """Each message's place among its versions: `{index, count, ids}`, from 1."""
    out: dict[str, dict[str, Any]] = {}
    for group in _groups(tree).values():
        ids = [m.id for m in group]
        names = [m.branch_name for m in group]
        for index, message in enumerate(group, start=1):
            out[message.id] = {"index": index, "count": len(ids), "ids": ids, "names": names}
    return out


def _project(row: sqlite3.Row) -> Project:
    return Project(
        id=row["id"],
        owner=row["owner"],
        name=row["name"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        general_memory=bool(row["general_memory"]),
        general_documents=bool(row["general_documents"]),
        model=row["model"],
    )
