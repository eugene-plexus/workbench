"""SQLite schema definitions, migrations, backup management and initialization."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from .. import branch_store, collection_store
from ..agui_store import SCHEMA as AGUI_SCHEMA
from ..interaction_store import SCHEMA as INTERACTION_SCHEMA
from .models import REMOVED_STATES, StoreProblem, _hook

SCHEMA_VERSION = collection_store.COLLECTIONS_SCHEMA


#: The oldest schema this migrates from: what Workbench v0.1.0 wrote. Schema 1 predates
#: it, and nobody holds one.
OLDEST_SCHEMA = 2


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS people (
    sub TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    username TEXT,
    role TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id_hash TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL,
    sub TEXT NOT NULL,
    refresh_token TEXT,
    access_token TEXT,
    access_expires_at REAL NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    title TEXT NOT NULL,
    model TEXT,
    settings TEXT NOT NULL DEFAULT '{}',
    search INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    memory_snapshot TEXT
);
CREATE INDEX IF NOT EXISTS chats_by_owner ON chats (owner, updated_at);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    reasoning TEXT NOT NULL DEFAULT '',
    attachments TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    error TEXT,
    sources TEXT NOT NULL DEFAULT '[]',
    searches INTEGER NOT NULL DEFAULT 0,
    search INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    finish TEXT,
    created_at REAL NOT NULL,
    finished_at REAL,
    answer_from INTEGER,
    reasoning_from INTEGER,
    tool_rounds TEXT NOT NULL DEFAULT '[]',
    parent_id TEXT,
    chosen INTEGER NOT NULL DEFAULT 1,
    search_suggestions TEXT NOT NULL DEFAULT '[]',
    output_cap TEXT,
    retrieval TEXT,
    reasoning_tokens INTEGER,
    reasoning_seconds REAL
);
CREATE INDEX IF NOT EXISTS messages_by_chat ON messages (chat_id, seq);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    chat_id TEXT,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at REAL NOT NULL,
    media_id TEXT,
    width INTEGER,
    height INTEGER,
    reading TEXT,
    message_id TEXT,
    origin TEXT NOT NULL DEFAULT 'upload' CHECK (origin IN ('upload', 'tool'))
);
CREATE INDEX IF NOT EXISTS files_by_chat ON files (chat_id);
CREATE INDEX IF NOT EXISTS files_by_message ON files (message_id);
CREATE INDEX IF NOT EXISTS files_by_media ON files (media_id);
CREATE TABLE IF NOT EXISTS media (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    door TEXT NOT NULL,
    kind TEXT NOT NULL,
    model TEXT,
    request TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    finished_at REAL,
    served TEXT,
    units TEXT,
    text TEXT,
    error TEXT,
    job TEXT
);
CREATE INDEX IF NOT EXISTS media_by_owner ON media (owner, door, created_at);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tool_servers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, token TEXT NOT NULL,
    transport TEXT NOT NULL DEFAULT 'http', command TEXT NOT NULL DEFAULT '',
    args TEXT NOT NULL DEFAULT '[]', environment TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS folder_grants (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL,
    identity TEXT NOT NULL, subject TEXT NOT NULL, writable INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS documents_prefs (
    owner TEXT PRIMARY KEY,
    new_chats INTEGER NOT NULL DEFAULT 0 CHECK (new_chats IN (0, 1)),
    external TEXT CHECK (external IS NULL OR external IN ('never', 'ask', 'always'))
);
CREATE TABLE IF NOT EXISTS document_folders (
    owner TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    ignore TEXT NOT NULL DEFAULT '[]',
    include_hidden INTEGER NOT NULL DEFAULT 0 CHECK (include_hidden IN (0, 1)),
    use_gitignore INTEGER NOT NULL DEFAULT 1 CHECK (use_gitignore IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'withdrawn')),
    problem TEXT,
    report TEXT,
    added_at REAL NOT NULL,
    synced_at REAL,
    checked_at REAL,
    PRIMARY KEY (owner, grant_id)
);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('markdown', 'svg', 'html', 'react')),
    title TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (message_id, kind, digest)
);
CREATE INDEX IF NOT EXISTS artifacts_by_chat ON artifacts (chat_id);
CREATE TABLE IF NOT EXISTS artifact_revisions (
    artifact_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    source TEXT NOT NULL,
    size INTEGER NOT NULL,
    author TEXT NOT NULL CHECK (author IN ('answer', 'person')),
    created_at REAL NOT NULL,
    PRIMARY KEY (artifact_id, number)
);
"""


#: Memory (schema 10), one statement each: a trigger holds semicolons, so these
#: are never split the way `_SCHEMA` is. Every one is `IF NOT EXISTS`, so the
#: same list makes a new store's memory tables and is migration 10's body.
#:
#: Times are epoch seconds, as everywhere in this store. `expires_at` and
#: `revisit_at` are dates, kept for the slices that use them. The index is an
#: *external content* FTS5 table over `memory_notes`; its triggers keep it in
#: step, and the delete trigger also nulls the text of the note's events, so
#: no path that deletes a note can leave its words in the log.
#:
#: Memory v2 (schema 22, `workbench-memory-v2.md` MV1): a note's `text` is its title and
#: `body` its Markdown; `procedure` is a kind; a changed fact is a new version and the old
#: one `superseded` (`valid_from`, `superseded_at`, `superseded_by`); a person's tags are
#: `memory_tags`, and a note's are `memory_note_tags`, whose rows the note's delete
#: trigger removes. `proposed_tags` holds the tags a suggestion came with (JSON).
_NOTES_TABLE = (
    "CREATE TABLE IF NOT EXISTS memory_notes ("
    "id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
    "text TEXT NOT NULL CHECK (length(text) <= 240), "
    "kind TEXT NOT NULL CHECK (kind IN "
    "('fact','preference','instruction','project','event','procedure')), "
    "status TEXT NOT NULL DEFAULT 'active' CHECK (status IN "
    "('active','pending','dismissed','superseded')), "
    "pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)), "
    "source TEXT NOT NULL CHECK (source IN ('typed','said','button','suggested','imported')), "
    "source_chat_id TEXT, source_message_id TEXT, quote TEXT, "
    "expires_at TEXT, revisit_at TEXT, "
    "created_at REAL NOT NULL, updated_at REAL NOT NULL, last_used_at REAL, "
    "use_count INTEGER NOT NULL DEFAULT 0, "
    "replaces TEXT, source_connection_id TEXT, source_connection TEXT, "
    "body TEXT NOT NULL DEFAULT '' CHECK (length(body) <= 20000), "
    "valid_from REAL, superseded_at REAL, superseded_by TEXT, proposed_tags TEXT)"
)


#: Every column of `_NOTES_TABLE`, in order: what a rebuild copies.
_NOTE_COLUMNS = (
    "id, owner, text, kind, status, pinned, source, source_chat_id, source_message_id, quote, "
    "expires_at, revisit_at, created_at, updated_at, last_used_at, use_count, replaces, "
    "source_connection_id, source_connection, body, valid_from, superseded_at, superseded_by, "
    "proposed_tags"
)


_NOTES_FTS = [
    "CREATE VIRTUAL TABLE IF NOT EXISTS memory_notes_fts USING fts5("
    "text, content='memory_notes', tokenize='porter unicode61 remove_diacritics 2')",
    "CREATE TRIGGER IF NOT EXISTS memory_notes_ai AFTER INSERT ON memory_notes BEGIN "
    "INSERT INTO memory_notes_fts (rowid, text) VALUES (new.rowid, new.text); END",
    "CREATE TRIGGER IF NOT EXISTS memory_notes_ad AFTER DELETE ON memory_notes BEGIN "
    "INSERT INTO memory_notes_fts (memory_notes_fts, rowid, text) "
    "VALUES ('delete', old.rowid, old.text); "
    "UPDATE memory_events SET old_text = NULL, new_text = NULL WHERE note_id = old.id; "
    "DELETE FROM memory_note_tags WHERE note_id = old.id; END",
    "CREATE TRIGGER IF NOT EXISTS memory_notes_au AFTER UPDATE OF text ON memory_notes BEGIN "
    "INSERT INTO memory_notes_fts (memory_notes_fts, rowid, text) "
    "VALUES ('delete', old.rowid, old.text); "
    "INSERT INTO memory_notes_fts (rowid, text) VALUES (new.rowid, new.text); END",
]


_MEMORY_SCHEMA: list[str] = [
    _NOTES_TABLE,
    "CREATE INDEX IF NOT EXISTS memory_notes_by_owner ON memory_notes (owner, status)",
    "CREATE TABLE IF NOT EXISTS memory_tags ("
    "owner TEXT NOT NULL, key TEXT NOT NULL, tag TEXT NOT NULL CHECK (length(tag) <= 40), "
    "description TEXT NOT NULL DEFAULT '' CHECK (length(description) <= 200), "
    "created_at REAL NOT NULL, PRIMARY KEY (owner, key))",
    "CREATE TABLE IF NOT EXISTS memory_note_tags ("
    "owner TEXT NOT NULL, note_id TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY (note_id, key))",
    "CREATE INDEX IF NOT EXISTS memory_note_tags_by_tag ON memory_note_tags (owner, key)",
    "CREATE TABLE IF NOT EXISTS memory_events ("
    "id INTEGER PRIMARY KEY, owner TEXT NOT NULL, note_id TEXT NOT NULL, ts REAL NOT NULL, "
    "event TEXT NOT NULL, actor TEXT NOT NULL, old_text TEXT, new_text TEXT)",
    "CREATE INDEX IF NOT EXISTS memory_events_by_note ON memory_events (note_id)",
    # `external` is NULL until the person chooses, and then follows the
    # install's own default (`memoryExternalModels`); a row made by changing
    # some other setting must not pin the person to today's default.
    "CREATE TABLE IF NOT EXISTS memory_prefs ("
    "owner TEXT PRIMARY KEY, "
    "enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)), "
    "learn TEXT NOT NULL DEFAULT 'off' CHECK (learn IN ('off','suggest','auto')), "
    "external TEXT CHECK (external IS NULL OR external IN ('never','ask','always')), "
    "use_mode TEXT NOT NULL DEFAULT 'relevant' CHECK (use_mode IN ('relevant','all')), "
    "budget_tokens INTEGER)",
    *_NOTES_FTS,
]


def _sources_get_kinds(db: sqlite3.Connection) -> None:
    """Schema 11: a source is `{kind: "web", url, title}` or `{kind: "document", ...}`.
    Every source an answer already has came from a web search, so it gains its
    kind here; the reader of a message adds none (no shim for an older store)."""
    for row in db.execute("SELECT id, sources FROM messages WHERE sources != '[]'").fetchall():
        try:
            found = json.loads(row["sources"])
        except ValueError:
            continue  # unreadable before this, and left as it was
        if not isinstance(found, list) or not any(
            isinstance(s, dict) and "kind" not in s for s in found
        ):
            continue
        rebuilt = [
            {"kind": "web", **s} if isinstance(s, dict) and "kind" not in s else s for s in found
        ]
        db.execute("UPDATE messages SET sources = ? WHERE id = ?", (json.dumps(rebuilt), row["id"]))


#: Memory suggestions (MR8, schema 20), as `(table, column, declaration)`: the note a
#: proposal would replace; whether a person chose Learn from my chats themselves (so a
#: default can follow the model until they do), turned the offer away, and when they
#: were last asked whether a project is still true; how far a chat's messages have
#: been read for suggestions, and how many it has made.
_MEMORY_LEARNING_COLUMNS: list[tuple[str, str, str]] = [
    ("memory_notes", "replaces", "TEXT"),
    ("memory_prefs", "learn_set", "INTEGER NOT NULL DEFAULT 0 CHECK (learn_set IN (0, 1))"),
    (
        "memory_prefs",
        "offer_dismissed",
        "INTEGER NOT NULL DEFAULT 0 CHECK (offer_dismissed IN (0, 1))",
    ),
    ("memory_prefs", "revisit_asked_at", "REAL"),
    ("chats", "memory_read_at", "REAL"),
    ("chats", "memory_suggested", "INTEGER NOT NULL DEFAULT 0"),
]


def _memory_learning(db: sqlite3.Connection) -> None:
    """Schema 20's columns, and the words of proposals a person turned away.

    A function, not statements, because memory's tables are made by the same list
    for a new store and for migration 10, so the columns are added wherever they
    are missing. A turned-away proposal keeps only its content words' stems
    (`memory_suggest`'s rule), enough never to propose it again and not the
    sentence the person said no to."""
    for table, column, declaration in _MEMORY_LEARNING_COLUMNS:
        have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_dismissed (owner TEXT NOT NULL, words TEXT NOT NULL, "
        "at REAL NOT NULL)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS memory_dismissed_by_owner ON memory_dismissed (owner, at)"
    )


#: Schema 21's columns on a note: the connection that suggested it (MR9b), and that
#: connection's name when it did, so a kept note still says where it came from after the
#: connection is revoked.
_CONNECTION_NOTE_COLUMNS: list[tuple[str, str]] = [
    ("source_connection_id", "TEXT"),
    ("source_connection", "TEXT"),
]


def _connections(db: sqlite3.Connection) -> None:
    """Schema 21 (MR9b): the connections a person made for outside apps, and where a
    note a connection suggested came from.

    A connection keeps the SHA-256 of its token, never the token. Its rights are three
    switches; what it did is counted per day, never what it asked."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS connections ("
        "id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
        "name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80), "
        "token_hash TEXT NOT NULL UNIQUE, "
        "read_notes INTEGER NOT NULL CHECK (read_notes IN (0, 1)), "
        "search_documents INTEGER NOT NULL CHECK (search_documents IN (0, 1)), "
        "suggest_notes INTEGER NOT NULL CHECK (suggest_notes IN (0, 1)), "
        "created_at REAL NOT NULL, expires_at REAL NOT NULL, last_used_at REAL, "
        "calls_day TEXT, calls_today INTEGER NOT NULL DEFAULT 0)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS connections_by_owner ON connections (owner)")
    have = {row[1] for row in db.execute("PRAGMA table_info(memory_notes)")}
    for column, declaration in _CONNECTION_NOTE_COLUMNS:
        if column not in have:
            db.execute(f"ALTER TABLE memory_notes ADD COLUMN {column} {declaration}")


#: Schema 22's columns outside `memory_notes` (MV1): the person's ceiling for relevant
#: memory a turn, whether models may search their notes, and what each answer's turn was
#: sent of them.
_MEMORY_V2_COLUMNS: list[tuple[str, str, str]] = [
    ("memory_prefs", "relevant_budget_tokens", "INTEGER"),
    (
        "memory_prefs",
        "search_tool",
        "INTEGER NOT NULL DEFAULT 1 CHECK (search_tool IN (0, 1))",
    ),
    ("messages", "memory_used", "TEXT"),
]


def _memory_v2(db: sqlite3.Connection) -> None:
    """Schema 22 (MV1): `memory_notes` in its v2 shape, and the columns beside it.

    SQLite cannot change a `CHECK`, so a table without `body` is rebuilt: renamed,
    made again, its rows copied with their `rowid`s (which the full-text index is
    keyed by), the old one dropped, and the index, the full-text table (rebuilt from
    the rows) and the triggers made again. Every version a note has is its own row,
    so a note that exists is its own first version (`valid_from` its creation)."""
    have = {row[1] for row in db.execute("PRAGMA table_info(memory_notes)")}
    if "body" not in have:
        for trigger in ("memory_notes_ai", "memory_notes_ad", "memory_notes_au"):
            db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        db.execute("DROP TABLE IF EXISTS memory_notes_fts")
        db.execute("ALTER TABLE memory_notes RENAME TO memory_notes_v1")
        db.execute(_NOTES_TABLE)
        old = {row[1] for row in db.execute("PRAGMA table_info(memory_notes_v1)")}
        carried = [c.strip() for c in _NOTE_COLUMNS.split(",") if c.strip() in old]
        db.execute(
            f"INSERT INTO memory_notes (rowid, {', '.join(carried)}, valid_from) "
            f"SELECT rowid, {', '.join(carried)}, created_at FROM memory_notes_v1"
        )
        db.execute("DROP TABLE memory_notes_v1")
        for statement in _MEMORY_SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO memory_notes_fts (memory_notes_fts) VALUES ('rebuild')")
    for table, column, declaration in _MEMORY_V2_COLUMNS:
        present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if column not in present:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


#: Schema 23's columns (MV2, past chats): whether a connection may search the person's past
#: chats (off for every connection until they tick it), and whether models may search them
#: (`search_chats`, on until the person turns it off).
_PAST_CHATS_COLUMNS: list[tuple[str, str, str]] = [
    (
        "connections",
        "search_chats",
        "INTEGER NOT NULL DEFAULT 0 CHECK (search_chats IN (0, 1))",
    ),
    (
        "memory_prefs",
        "chats_tool",
        "INTEGER NOT NULL DEFAULT 1 CHECK (chats_tool IN (0, 1))",
    ),
]


def _past_chats(db: sqlite3.Connection) -> None:
    """Schema 23 (MV2): two columns. A person's exchanges are in their knowledge index, not
    here: the store keeps no copy of them."""
    for table, column, declaration in _PAST_CHATS_COLUMNS:
        present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if column not in present:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


#: Schema 24's columns (MV3, learning and the write policy): on a note, the model that wrote
#: it and the policy it was written under (null for the person's own), whether it was kept
#: with nobody approving it, and when the person first saw it (call 12); a person's own write
#: policy (null: the owner's).
_LEARNING_COLUMNS: list[tuple[str, str, str]] = [
    ("memory_notes", "model", "TEXT"),
    ("memory_notes", "policy", "TEXT"),
    ("memory_notes", "auto", "INTEGER NOT NULL DEFAULT 0 CHECK (auto IN (0, 1))"),
    ("memory_notes", "seen_at", "REAL"),
    (
        "memory_prefs",
        "write_policy",
        "TEXT CHECK (write_policy IS NULL OR write_policy IN ('strict','standard','open'))",
    ),
]


def _learning(db: sqlite3.Connection) -> None:
    """Schema 24 (MV3): the columns above, a person's choice per model (Off, Suggest, Keep
    automatically), and the install's own measurements, one per model id (the newest)."""
    for table, column, declaration in _LEARNING_COLUMNS:
        present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if column not in present:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_model_choices ("
        "owner TEXT NOT NULL, model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 256), "
        "mode TEXT NOT NULL CHECK (mode IN ('off','suggest','auto')), set_at REAL NOT NULL, "
        "PRIMARY KEY (owner, model))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_measurements ("
        "model TEXT PRIMARY KEY CHECK (length(model) BETWEEN 1 AND 256), "
        "measured_at REAL NOT NULL, owner TEXT, result TEXT NOT NULL)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS memory_notes_learned ON memory_notes (owner, auto, created_at)"
    )


def _memory_servers(db: sqlite3.Connection) -> None:
    """Schema 25 (MV5): a person's memory server, and each exchange sent to it or waiting to
    be (`send`), kept there (`sent`), or to be forgotten there since its chat was deleted
    (`forget`). Only ids are kept of an exchange, never its words."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_servers ("
        "owner TEXT PRIMARY KEY, url TEXT NOT NULL, token TEXT NOT NULL DEFAULT '', "
        "name TEXT NOT NULL DEFAULT '', verbs TEXT NOT NULL DEFAULT '{}', "
        "connected_at REAL NOT NULL, last_ok_at REAL, last_error TEXT, last_error_at REAL, "
        "skipped INTEGER NOT NULL DEFAULT 0)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_server_sent ("
        "document_id TEXT PRIMARY KEY, owner TEXT NOT NULL, chat_id TEXT NOT NULL, "
        "message_id TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('send','sent','forget')), "
        "attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL, created_at REAL NOT NULL)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS memory_server_sent_due ON memory_server_sent (state, next_at)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS memory_server_sent_by_chat ON memory_server_sent (chat_id)"
    )


def _provenance(db: sqlite3.Connection) -> None:
    """Schema 26 (MV6): the documents a note rests on, each as it was when linked; the tidy
    pass's proposals, with what the person answered (so a pair they kept is never proposed
    again); and when the pass last ran for a person. A note's links go with it."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_note_documents ("
        "owner TEXT NOT NULL, note_id TEXT NOT NULL, doc_id TEXT NOT NULL, "
        "scope TEXT NOT NULL, source TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL, "
        "place TEXT NOT NULL DEFAULT '[]', "
        "how TEXT NOT NULL CHECK (how IN ('answer', 'person')), "
        "linked_at REAL NOT NULL, snoozed_until REAL, snoozed_sha TEXT, "
        "PRIMARY KEY (note_id, doc_id))"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS memory_note_documents_by_owner ON memory_note_documents (owner)"
    )
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS memory_notes_documents_ad AFTER DELETE ON memory_notes "
        "BEGIN DELETE FROM memory_note_documents WHERE note_id = old.id; END"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_tidy ("
        "id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
        "kind TEXT NOT NULL CHECK (kind IN ('duplicate', 'past')), "
        "pair TEXT NOT NULL, created_at REAL NOT NULL, "
        "settled TEXT CHECK (settled IS NULL OR settled IN ('merged', 'kept', 'removed')), "
        "settled_at REAL, UNIQUE (owner, kind, pair))"
    )
    present = {row[1] for row in db.execute("PRAGMA table_info(memory_prefs)")}
    if "tidy_at" not in present:
        db.execute("ALTER TABLE memory_prefs ADD COLUMN tidy_at REAL")


def _projects(db: sqlite3.Connection) -> None:
    """Schema 27 (MV7): a person's projects, and the project a chat or a note is in (null for
    none: a general note, a chat in no project)."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS projects ("
        "id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
        "name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80), "
        "general_memory INTEGER NOT NULL DEFAULT 1 CHECK (general_memory IN (0, 1)), "
        "general_documents INTEGER NOT NULL DEFAULT 1 CHECK (general_documents IN (0, 1)), "
        "created_at REAL NOT NULL, updated_at REAL NOT NULL)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS projects_by_owner ON projects (owner)")
    for table in ("chats", "memory_notes"):
        present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if "project_id" not in present:
            db.execute(f"ALTER TABLE {table} ADD COLUMN project_id TEXT")
        db.execute(f"CREATE INDEX IF NOT EXISTS {table}_by_project ON {table} (owner, project_id)")


def _removal(db: sqlite3.Connection) -> None:
    """Schema 28 (row 7): when Eugene last confirmed each person, the people it no longer has,
    and the log of every download of a person's data. New tables and one column; nothing moves."""
    # `email`: the address Eugene's ID token carried, if the person has one. Kept with a removed
    # person's hidden data so a later row (7b) can give it back to a new account that proves
    # the same address, and cleared when the data is deleted.
    present = {row[1] for row in db.execute("PRAGMA table_info(people)")}
    for column, declaration in (("known_at", "REAL"), ("email", "TEXT")):
        if column not in present:
            db.execute(f"ALTER TABLE people ADD COLUMN {column} {declaration}")
    states = ", ".join(f"'{s}'" for s in REMOVED_STATES)
    # `delete_at`: when a hidden person's data is deleted, fixed when the wait began (from the
    # setting then), so changing the setting never shortens a wait already begun (Troy).
    db.execute(
        "CREATE TABLE IF NOT EXISTS removed_people ("
        "sub TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT, "
        f"state TEXT NOT NULL CHECK (state IN ({states})), "
        "found_at REAL NOT NULL, clock_from REAL, delete_at REAL, "
        "steps TEXT NOT NULL DEFAULT '{}', "
        "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, purged_at REAL)"
    )
    present = {row[1] for row in db.execute("PRAGMA table_info(removed_people)")}
    if "delete_at" not in present:
        db.execute("ALTER TABLE removed_people ADD COLUMN delete_at REAL")
    db.execute(
        "CREATE TABLE IF NOT EXISTS exports ("
        "id TEXT PRIMARY KEY, asker TEXT NOT NULL, asker_name TEXT NOT NULL, "
        "subject TEXT NOT NULL, subject_name TEXT NOT NULL, "
        "scope TEXT NOT NULL CHECK (scope IN ('self', 'owner')), "
        "state TEXT NOT NULL CHECK (state IN ('making', 'ready', 'failed', 'expired', 'deleted')), "
        "holds TEXT NOT NULL DEFAULT '{}', size INTEGER, error TEXT, "
        "created_at REAL NOT NULL, expires_at REAL NOT NULL)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS exports_by_asker ON exports (asker, created_at)")


def _group_claims(db: sqlite3.Connection) -> None:
    """Schema 30 (row 70c): the permission groups a person is in and the policies those set,
    as Eugene's sign-in claims last said (`eugene_groups`, `eugene_policies`), kept with the
    person so their groups' memory servers apply when no request of theirs is open. NULL is
    "Eugene said nothing" (an Eugene from before row 70), not "in no group"."""
    present = {row[1] for row in db.execute("PRAGMA table_info(people)")}
    for column in ("groups_json", "policies_json"):
        if column not in present:
            db.execute(f"ALTER TABLE people ADD COLUMN {column} TEXT")


#: Row 26's one migration, and the one place its number is said.
LONG_CHATS_SCHEMA = 31


def _long_chats(db: sqlite3.Connection) -> None:
    """Schema 31 (row 26): what an answer's last request used and could hold, whether the backend
    dropped part of it, which summaries it was sent; and the summaries of a chat's earlier messages.
    New columns and one new table; no message changes."""
    present = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
    for column, declaration in (
        ("prompt_tokens", "INTEGER"),
        ("completion_tokens", "INTEGER"),
        ("cached_tokens", "INTEGER"),
        ("context_length", "INTEGER"),
        ("prompt_truncated", "INTEGER"),
        ("summaries", "TEXT"),
    ):
        if column not in present:
            db.execute(f"ALTER TABLE messages ADD COLUMN {column} {declaration}")
    db.execute(
        "CREATE TABLE IF NOT EXISTS chat_summaries ("
        "id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, owner TEXT NOT NULL, "
        "first_id TEXT NOT NULL, last_id TEXT NOT NULL, digest TEXT NOT NULL, "
        "text TEXT NOT NULL, nonce TEXT NOT NULL, tokens INTEGER NOT NULL, "
        "source_tokens INTEGER NOT NULL, model TEXT NOT NULL, made_at REAL NOT NULL, "
        "carries TEXT NOT NULL DEFAULT '{}', "
        "cut INTEGER NOT NULL DEFAULT 0 CHECK (cut IN (0, 1)), "
        "how TEXT NOT NULL CHECK (how IN ('auto', 'overflow', 'merge')), "
        "instruction INTEGER NOT NULL DEFAULT 1)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS chat_summaries_by_chat ON chat_summaries (chat_id)")


def _memory_extras(db: sqlite3.Connection) -> None:
    """Schema 33 (row 27a-e): nullable additions only. All four tables are in PERSON_TABLES."""
    for table, columns in {
        "memory_servers": ("backfill",),
        "projects": ("model",),
        "memory_tidy": ("model", "merged"),
        "document_folders": ("project_id",),
    }.items():
        present = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column not in present:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    db.execute(
        "CREATE INDEX IF NOT EXISTS document_folders_by_project "
        "ON document_folders (owner, project_id)"
    )


#: Row 32's one migration, and the one place its number is said.
SKILLS_SCHEMA = 34


def _skills(db: sqlite3.Connection) -> None:
    """Schema 34 (row 32): a person's skills, and which of the install's skills a person turned
    off. Two new tables; nothing that was there changes. Both are in PERSON_TABLES: `owner` is the
    person's `sub`, or `install` for a skill the owner gave everyone, which no purge reaches."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS skills ("
        "id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, "
        "description TEXT NOT NULL, "
        "enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)), "
        "source TEXT NOT NULL CHECK (source IN ('upload', 'written')), "
        "bytes INTEGER NOT NULL, files TEXT NOT NULL DEFAULT '[]', "
        "created_at REAL NOT NULL, updated_at REAL NOT NULL, "
        "revision TEXT NOT NULL DEFAULT '', UNIQUE (owner, name))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS skill_off ("
        "sub TEXT NOT NULL, skill_id TEXT NOT NULL, PRIMARY KEY (sub, skill_id))"
    )


#: What brings a store written at version N-1 to N, for N above `OLDEST_SCHEMA`.
#: `_SCHEMA` already holds the result, for a store made new. A step is a statement,
#: or a function of the connection for what SQL alone cannot say.
def _linked_memory_server(db: sqlite3.Connection) -> None:
    if "linked" not in {r[1] for r in db.execute("PRAGMA table_info(memory_servers)")}:
        db.execute("ALTER TABLE memory_servers ADD COLUMN linked INTEGER NOT NULL DEFAULT 0")


_MIGRATIONS: dict[int, list[str | Callable[[sqlite3.Connection], None]]] = {
    3: [
        "ALTER TABLE messages ADD COLUMN tool_rounds TEXT NOT NULL DEFAULT '[]'",
        "CREATE TABLE IF NOT EXISTS tool_servers (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "url TEXT NOT NULL, token TEXT NOT NULL)",
    ],
    4: [
        "ALTER TABLE tool_servers ADD COLUMN transport TEXT NOT NULL DEFAULT 'http'",
        "ALTER TABLE tool_servers ADD COLUMN command TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE tool_servers ADD COLUMN args TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE tool_servers ADD COLUMN environment TEXT NOT NULL DEFAULT '{}'",
    ],
    5: [
        "CREATE TABLE folder_grants (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL, "
        "identity TEXT NOT NULL, subject TEXT NOT NULL, writable INTEGER NOT NULL)",
    ],
    # Versions of a message (workbench-answer-versions.md §4): each existing
    # row follows the one before it, and every row is chosen, so a chat
    # opens as the same conversation with no versions.
    6: [
        "ALTER TABLE messages ADD COLUMN parent_id TEXT",
        "ALTER TABLE messages ADD COLUMN chosen INTEGER NOT NULL DEFAULT 1",
        "UPDATE messages SET parent_id = (SELECT p.id FROM messages p "
        "WHERE p.chat_id = messages.chat_id AND p.seq < messages.seq "
        "ORDER BY p.seq DESC LIMIT 1)",
    ],
    # Media (workbench-media-screens.md §7): a file belongs to a chat or to a
    # media row, so `chat_id` loses NOT NULL, which SQLite changes only by
    # making the table again. The `media` table itself is `_SCHEMA`'s.
    7: [
        # A store made before attachments had none; schema 1's files table.
        "CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
        "chat_id TEXT NOT NULL, name TEXT NOT NULL, media_type TEXT NOT NULL, "
        "size INTEGER NOT NULL, created_at REAL NOT NULL)",
        "CREATE TABLE files_7 (id TEXT PRIMARY KEY, owner TEXT NOT NULL, chat_id TEXT, "
        "name TEXT NOT NULL, media_type TEXT NOT NULL, size INTEGER NOT NULL, "
        "created_at REAL NOT NULL, media_id TEXT, width INTEGER, height INTEGER)",
        "INSERT INTO files_7 (id, owner, chat_id, name, media_type, size, created_at) "
        "SELECT id, owner, chat_id, name, media_type, size, created_at FROM files",
        "DROP TABLE files",
        "ALTER TABLE files_7 RENAME TO files",
    ],
    # Google's Search Suggestions, kept with the answer they came with so the
    # person sees them in their own history (google-search-account.md GS4).
    8: [
        "ALTER TABLE messages ADD COLUMN search_suggestions TEXT NOT NULL DEFAULT '[]'",
    ],
    # The output cap the gateway sent for the answer and where it came from,
    # so a length stop names the setting that made it (2026-10-10).
    9: [
        "ALTER TABLE messages ADD COLUMN output_cap TEXT",
    ],
    # Memory (2026-10-11): a person's notes, their log, their settings, a
    # full-text index over the notes, and the copy of what a chat was first
    # sent (JSON: the notes' ids and words, the block's hash and tokens, what
    # did not fit). `chats` as schema 1 made it comes first for a file that
    # has none, as `files` did at 7.
    10: [
        "CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
        "title TEXT NOT NULL, model TEXT, settings TEXT NOT NULL DEFAULT '{}', "
        "search INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL)",
        "ALTER TABLE chats ADD COLUMN memory_snapshot TEXT",
        *_MEMORY_SCHEMA,
    ],
    # Documents in the prompt (2026-10-11): what was read from an attached file
    # (JSON: its state, size in tokens, the person's choice of how much to read),
    # and a kind on every source an answer lists.
    11: [
        "ALTER TABLE files ADD COLUMN reading TEXT",
        _sources_get_kinds,
    ],
    # Saved documents (2026-10-11): what searching a person's documents came to for
    # an answer (JSON), and a person's own settings for them. Their documents are in
    # files of their own (`knowledge/index.py`), not in this store.
    12: [
        "ALTER TABLE messages ADD COLUMN retrieval TEXT",
        "CREATE TABLE IF NOT EXISTS documents_prefs (owner TEXT PRIMARY KEY, "
        "new_chats INTEGER NOT NULL DEFAULT 0 CHECK (new_chats IN (0, 1)), "
        "external TEXT CHECK (external IS NULL OR external IN ('never', 'ask', 'always')))",
    ],
    # Folders (2026-10-11): the granted folders a person has pointed their Documents at, with
    # their own ignore rules, how the last check went and what it found (JSON). The files read
    # from them are documents in the person's own index, named by `folder:<grant id>/<path>`.
    13: [
        "CREATE TABLE IF NOT EXISTS document_folders (owner TEXT NOT NULL, grant_id TEXT NOT NULL, "
        "name TEXT NOT NULL, ignore TEXT NOT NULL DEFAULT '[]', "
        "include_hidden INTEGER NOT NULL DEFAULT 0 CHECK (include_hidden IN (0, 1)), "
        "use_gitignore INTEGER NOT NULL DEFAULT 1 CHECK (use_gitignore IN (0, 1)), "
        "status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'withdrawn')), "
        "problem TEXT, report TEXT, added_at REAL NOT NULL, synced_at REAL, checked_at REAL, "
        "PRIMARY KEY (owner, grant_id))",
    ],
    # Tool results (rich content RC3, 2026-10-13): a picture, a sound or a file a tool
    # returned is a file of its chat, made for one answer (`message_id`) by a tool
    # (`origin`), apart from what a person uploads.
    14: [
        "ALTER TABLE files ADD COLUMN message_id TEXT",
        "ALTER TABLE files ADD COLUMN origin TEXT NOT NULL DEFAULT 'upload' "
        "CHECK (origin IN ('upload', 'tool'))",
        "CREATE INDEX IF NOT EXISTS files_by_message ON files (message_id)",
    ],
    # Artifacts (rich content RC5, 2026-10-14): a block of an answer the person changed,
    # with every revision; new tables only, so nothing that was there changes.
    15: [
        "CREATE TABLE IF NOT EXISTS artifacts (id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
        "chat_id TEXT NOT NULL, message_id TEXT NOT NULL, digest TEXT NOT NULL, "
        "kind TEXT NOT NULL CHECK (kind IN ('markdown', 'svg', 'html', 'react')), "
        "title TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE (message_id, kind, digest))",
        "CREATE INDEX IF NOT EXISTS artifacts_by_chat ON artifacts (chat_id)",
        "CREATE TABLE IF NOT EXISTS artifact_revisions (artifact_id TEXT NOT NULL, "
        "number INTEGER NOT NULL, source TEXT NOT NULL, size INTEGER NOT NULL, "
        "author TEXT NOT NULL CHECK (author IN ('answer', 'person')), created_at REAL NOT NULL, "
        "PRIMARY KEY (artifact_id, number))",
    ],
    # Interactive surfaces and durable action intent; no existing chat data changes.
    16: [*INTERACTION_SCHEMA],
    17: [*AGUI_SCHEMA],
    18: ["ALTER TABLE sessions ADD COLUMN access_token TEXT"],
    19: [
        "ALTER TABLE messages ADD COLUMN reasoning_tokens INTEGER",
        "ALTER TABLE messages ADD COLUMN reasoning_seconds REAL",
    ],
    # Memory suggestions (MR8, 2026-10-18): new columns and one new table only.
    20: [_memory_learning],
    # Connections (MR9b, 2026-10-18): one new table and two new note columns.
    21: [_connections],
    # Memory v2 (MV1, 2026-10-19): note bodies, the procedure kind, versions, tags, two
    # budgets. Every chat's frozen notes are retaken once: a v1 copy holds notes that are
    # now chosen each turn instead.
    22: [
        _memory_v2,
        "UPDATE memory_prefs SET relevant_budget_tokens = budget_tokens "
        "WHERE budget_tokens IS NOT NULL",
        "UPDATE chats SET memory_snapshot = NULL WHERE memory_snapshot IS NOT NULL",
    ],
    # Past chats (MV2, 2026-10-19): two new columns only.
    23: [_past_chats],
    # Learning and the write policy (MV3, 2026-10-19): new columns and two new tables.
    24: [_learning],
    25: [_memory_servers],
    # Provenance and tidy (MV6, 2026-10-19): two new tables, a trigger and one column.
    26: [_provenance],
    # Projects (MV7, 2026-10-19): one new table and two new columns; nothing moves.
    27: [_projects],
    # A removed person (row 7, 2026-10-21): two new tables and one new column.
    28: [_removal],
    29: [branch_store.migration],
    30: [_group_claims],
    # Long chats (row 26, 2026-10-23): new columns and one new table; nothing moves.
    LONG_CHATS_SCHEMA: [_long_chats],
    # A linked memory server (row 72): one new column.
    32: [_linked_memory_server],
    # Memory extras (row 27a-e): nullable additions only.
    33: [_memory_extras],
    # Skills (row 32): two new tables; nothing moves.
    SKILLS_SCHEMA: [_skills],
    # Team knowledge and shared projects (row 47): five new tables; nothing moves.
    collection_store.COLLECTIONS_SCHEMA: [collection_store.migration],
}


def _stored_version(db: sqlite3.Connection) -> int | None:
    """The schema a store says it is at, or None for a store with none (a new one)."""
    has_meta = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    found = (
        db.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone() if has_meta else None
    )
    return int(found[0]) if found is not None else None


def _copy_name(path: Path, version: int, number: int) -> Path:
    """Where copy `number` of the store at `version` is kept: `<name>.schema-<N>.bak` for the
    first, then `.schema-<N>.1.bak`, `.2.bak` and so on."""
    suffix = f".{number}" if number else ""
    return path.with_name(f"{path.name}.schema-{version}{suffix}.bak")


def _copies_of(path: Path, version: int) -> list[tuple[int, Path]]:
    """The copies kept of this store at `version`, oldest first, each with its number."""
    named = re.compile(rf"{re.escape(path.name)}\.schema-{version}(?:\.(\d+))?\.bak")
    found = []
    for entry in path.parent.iterdir():
        match = named.fullmatch(entry.name)
        if match:
            found.append((int(match.group(1) or 0), entry))
    return sorted(found)


def _same_bytes(first: Path, second: Path) -> bool:
    if first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as one, second.open("rb") as other:
        while True:
            a, b = one.read(1 << 20), other.read(1 << 20)
            if a != b:
                return False
            if not a:
                return True


def _keep_backup(db: sqlite3.Connection, path: Path, version: int) -> Path:
    """A copy of the store as it is, kept beside it before a migration changes it.

    SQLite's own online backup, so a store with a write-ahead log is copied whole
    and the copy is one file that opens on its own. It is written under another name
    and renamed, so a copy that exists is a finished one.

    A copy is never written over: it may be the only one of what it held. A start that
    stopped or failed after the copy and began again finds the store as that copy has it,
    and makes no second one, so restarts do not fill the disk. A store that has changed
    since (the older Workbench ran again between the two starts) is not in that copy, so
    it gets the next free name, `.schema-<N>.1.bak` and so on. What is returned is the
    copy that holds this store's content.
    """
    copies = _copies_of(path, version)
    newest = copies[-1][1] if copies else None
    if newest is not None and not newest.is_file():
        raise StoreProblem(
            f"{newest} is not a file, so the store cannot be copied there",
            f"{newest.name} is not a file, so the store cannot be copied there",
        )
    partial = path.with_name(f"{path.name}.schema-{version}.bak.part")
    partial.unlink(missing_ok=True)
    try:
        copy = sqlite3.connect(partial)
        try:
            db.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
        finally:
            copy.close()
        if newest is not None and _same_bytes(partial, newest):
            partial.unlink()
            return newest
        kept = _copy_name(path, version, copies[-1][0] + 1 if copies else 0)
        os.replace(partial, kept)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return kept


def _initialize_schema(
    db: sqlite3.Connection, path: Path, on_backup: Callable[[Path], None] = lambda _: None
) -> None:
    """Commit schema changes and their version together, including first boot.

    `on_backup` is told of the copy that holds the store before a migration the moment it
    is settled, so a migration that then fails can still say where it is. Do not use executescript
    here: it commits an existing transaction. `_SCHEMA` contains only individual DDL
    statements, which is why it may be split on semicolons; the memory triggers hold
    semicolons, so `_MEMORY_SCHEMA` is a list of whole statements. Migrations are
    transactional: a failure rolls back every column and the version with it.
    """
    schema_version = _hook("SCHEMA_VERSION", SCHEMA_VERSION)
    oldest_schema = _hook("OLDEST_SCHEMA", OLDEST_SCHEMA)
    migrations = _hook("_MIGRATIONS", _MIGRATIONS)
    memory_schema = _hook("_MEMORY_SCHEMA", _MEMORY_SCHEMA)
    before = _stored_version(db)
    if before is not None and oldest_schema <= before < schema_version:
        on_backup(_hook("_keep_backup", _keep_backup)(db, path, before))
    db.execute("BEGIN IMMEDIATE")
    try:
        version = _stored_version(db)
        if version is not None and (version < oldest_schema or version > schema_version):
            origin = (
                " from a newer Workbench"
                if version > schema_version
                else " from before Workbench v0.1"
            )
            known = f"this Workbench knows schemas {oldest_schema} through {schema_version}"
            raise StoreProblem(
                f"{path} has unsupported schema {version}{origin}; {known}. "
                "Restore matching software and state.",
                f"unsupported schema {version}{origin}; {known}",
            )
        if version is not None:
            for target in sorted(t for t in migrations if version < t <= schema_version):
                for statement in migrations[target]:
                    if callable(statement):
                        statement(db)
                        continue
                    db.execute(statement)
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
        for statement in [*memory_schema, *INTERACTION_SCHEMA, *AGUI_SCHEMA]:
            db.execute(statement)
        _hook("_memory_learning", _memory_learning)(db)
        _hook("_connections", _connections)(db)
        _hook("_memory_v2", _memory_v2)(db)
        _hook("_past_chats", _past_chats)(db)
        _hook("_learning", _learning)(db)
        _hook("_memory_servers", _memory_servers)(db)
        _hook("_provenance", _provenance)(db)
        _hook("_projects", _projects)(db)
        _hook("_removal", _removal)(db)
        branch_store.migration(db)
        _hook("_group_claims", _group_claims)(db)
        _hook("_long_chats", _long_chats)(db)
        _hook("_linked_memory_server", _linked_memory_server)(db)
        _hook("_memory_extras", _memory_extras)(db)
        _hook("_skills", _skills)(db)
        collection_store.migration(db)
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema', ?)",
            (str(schema_version),),
        )
        db.execute("COMMIT")
    except BaseException:
        # SQLite may have rolled back by itself (a full disk does), and then there is nothing
        # left to roll back: what is raised is the cause, not that.
        with contextlib.suppress(sqlite3.Error):
            db.execute("ROLLBACK")
        raise
