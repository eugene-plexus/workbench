"""Schema-introspection purge completeness invariant (TD-7).

Opens a freshly migrated Workbench SQLite store, inspects `sqlite_master` and
`PRAGMA table_info(table)` for every table, and fails if any table carrying a
person-identifying column is neither covered by `store/purge.py` nor listed in
`PURGE_ALLOWLIST` with a documented rationale.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from eugene_plexus_workbench.collection_store import Collection, Item
from eugene_plexus_workbench.store import (
    _NULLED,
    _PERSON_SETTINGS,
    PERSON_TABLES,
    PURGE_ALLOWLIST,
    PURGE_DELEGATED_TABLES,
    Chat,
    Person,
    Store,
)

#: Column names that identify a person directly or via a person-owned parent entity.
PERSON_IDENTIFYING_COLUMNS: frozenset[str] = frozenset(
    {
        "owner",
        "sub",
        "subject",
        "person_id",
        "user_id",
        "account_id",
        "created_by",
        "added_by",
        "updated_by",
        "deleted_by",
        "author",
        "actor",
        "asker",
        "username",
        "email",
        "chat_id",
        "message_id",
        "note_id",
        "artifact_id",
        "project_id",
        "session_id",
    }
)
_PERSON_COLUMN_SUFFIXES = ("_by", "_owner", "_sub")
_FTS5_SHADOW_SUFFIXES = ("_config", "_content", "_data", "_docsize", "_idx")


def _open_migrated(path: Path) -> None:
    async def init() -> None:
        store = Store(path)
        await store.open()
        await store.close()

    asyncio.run(init())


def _fts5_tables(db: sqlite3.Connection) -> set[str]:
    """Virtual FTS5 tables and their SQLite-managed shadow tables."""
    skip: set[str] = set()
    for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'"):
        if sql and "CREATE VIRTUAL TABLE" in sql.upper() and "FTS5" in sql.upper():
            skip.add(name)
            for suffix in _FTS5_SHADOW_SUFFIXES:
                skip.add(f"{name}{suffix}")
    return skip


def _user_tables(db: sqlite3.Connection) -> dict[str, set[str]]:
    """Every non-internal, non-FTS5 table mapped to its column names."""
    fts = _fts5_tables(db)
    tables: dict[str, set[str]] = {}
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
        if name.startswith("sqlite_") or name in fts:
            continue
        tables[name] = {row[1] for row in db.execute(f"PRAGMA table_info({name})")}
    return tables


def _person_columns(columns: Iterable[str]) -> list[str]:
    return sorted(
        col
        for col in columns
        if col in PERSON_IDENTIFYING_COLUMNS or col.endswith(_PERSON_COLUMN_SUFFIXES)
    )


def _covered_tables() -> set[str]:
    return (
        {table for table, _ in PERSON_TABLES}
        | {table for table, _ in _NULLED}
        | set(PURGE_DELEGATED_TABLES)
    )


def _uncovered_person_tables(db: sqlite3.Connection) -> dict[str, list[str]]:
    covered = _covered_tables()
    allowlisted = {table for table, rationale in PURGE_ALLOWLIST.items() if rationale.strip()}
    uncovered: dict[str, list[str]] = {}
    for table, columns in _user_tables(db).items():
        identifying = _person_columns(columns)
        if identifying and table not in covered and table not in allowlisted:
            uncovered[table] = identifying
    return uncovered


def test_every_table_with_person_column_is_covered_or_allowlisted(tmp_path: Path) -> None:
    """Every table in a freshly migrated store with a person-identifying column must be
    explicitly covered by `store/purge.py` or documented in `PURGE_ALLOWLIST`."""
    path = tmp_path / "workbench.sqlite3"
    _open_migrated(path)
    with sqlite3.connect(path) as db:
        uncovered = _uncovered_person_tables(db)
    assert uncovered == {}, (
        "Tables with person-identifying columns missing from store/purge.py "
        f"(add to PERSON_TABLES/_NULLED/PURGE_DELEGATED_TABLES or PURGE_ALLOWLIST): {uncovered}"
    )


def test_purge_inventory_matches_live_schema_and_has_valid_rationales(tmp_path: Path) -> None:
    """Every table/column named in `store/purge.py` exists in the current migrated schema,
    no table is contradicted by both coverage and allowlist, and every allowlist/delegated
    entry carries a non-empty rationale."""
    path = tmp_path / "workbench.sqlite3"
    _open_migrated(path)
    with sqlite3.connect(path) as db:
        schema = _user_tables(db)

    missing_person = [
        (table, col)
        for table, col in (*PERSON_TABLES, *_NULLED)
        if table not in schema or col not in schema[table]
    ]
    assert missing_person == [], f"Stale table/column in PERSON_TABLES or _NULLED: {missing_person}"

    for registry_name, registry in (
        ("PURGE_DELEGATED_TABLES", PURGE_DELEGATED_TABLES),
        ("PURGE_ALLOWLIST", PURGE_ALLOWLIST),
    ):
        for table, rationale in registry.items():
            assert table in schema, f"Unknown table {table!r} in {registry_name}"
            assert isinstance(rationale, str) and len(rationale.strip()) >= 20, (
                f"{registry_name}[{table!r}] must document a clear rationale"
            )

    overlap = _covered_tables() & set(PURGE_ALLOWLIST)
    assert overlap == set(), f"Tables cannot be in both purge coverage and allowlist: {overlap}"


def test_introspection_fails_when_unregistered_person_table_is_added(tmp_path: Path) -> None:
    """A newly added table with a person-identifying column is caught immediately."""
    path = tmp_path / "workbench.sqlite3"
    _open_migrated(path)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE sneaky_prefs (id TEXT PRIMARY KEY, person_id TEXT NOT NULL, value TEXT)"
        )
        db.execute(
            "CREATE TABLE sneaky_audit (id TEXT PRIMARY KEY, created_by TEXT NOT NULL, note TEXT)"
        )
        db.execute("CREATE TABLE install_lookup (id TEXT PRIMARY KEY, label TEXT NOT NULL)")
        uncovered = _uncovered_person_tables(db)

    assert uncovered == {
        "sneaky_audit": ["created_by"],
        "sneaky_prefs": ["person_id"],
    }


def test_purge_enforces_delegated_nulled_settings_and_allowlist_rules(tmp_path: Path) -> None:
    """Verify actual purge behavior for `_NULLED`, `PURGE_DELEGATED_TABLES`,
    `_PERSON_SETTINGS`, and `PURGE_ALLOWLIST` without disturbing another person's rows."""
    path = tmp_path / "workbench.sqlite3"
    ann, ben = "p-ann-0001", "p-ben-0002"

    async def run() -> None:
        store = Store(path)
        await store.open()
        try:
            await store.upsert_person(Person(sub=ann, name="Ann", role="user", email="ann@x.test"))
            await store.upsert_person(Person(sub=ben, name="Ben", role="user", email="ben@x.test"))
            await store.create_chat(Chat("chat-a", ann, "Ann chat", None, 1.0, 1.0))
            await store.create_chat(Chat("chat-b", ben, "Ben chat", None, 1.0, 1.0))

            # _NULLED: memory_measurements keeps the measurement, nulls owner.
            await store.put_memory_measurement("model-a", ann, {"ok": True})
            await store.put_memory_measurement("model-b", ben, {"ok": True})

            # PURGE_DELEGATED_TABLES: collection_items + collections.
            await store.collections.add(Collection("col-install", "Team", "install", 1.0, 1.0))
            await store.collections.add(
                Collection("col-proj-a", "Ann proj", "project:proj-a", 1.0, 1.0)
            )
            await store.collections.add_item(
                Item("item-a-active", "col-install", "note", "active", ann, 1.0, "kept")
            )
            await store.collections.add_item(
                Item("item-a-proposed", "col-install", "note", "proposed", ann, 1.0, "drop")
            )
            await store.collections.add_item(
                Item("item-b-active", "col-install", "note", "active", ben, 1.0, "ben")
            )
            await store.collections.add_item(
                Item("item-in-proj-a", "col-proj-a", "note", "active", ben, 1.0, "proj")
            )

            def seed_extra() -> None:
                db = store._conn()
                db.execute(
                    "INSERT INTO projects (id, owner, name, created_at, updated_at) "
                    "VALUES ('proj-a', ?, 'Ann Proj', 1.0, 1.0)",
                    (ann,),
                )
                db.execute(
                    "INSERT INTO removed_people (sub, name, email, state, found_at) "
                    "VALUES (?, 'Ann', 'ann@x.test', 'purging', 1.0)",
                    (ann,),
                )
                db.execute(
                    "INSERT INTO exports (id, asker, asker_name, subject, subject_name, "
                    "scope, state, created_at, expires_at) "
                    "VALUES ('exp-a', ?, 'Ann', ?, 'Ann', 'self', 'ready', 1.0, 2.0)",
                    (ann, ann),
                )
                for key in _PERSON_SETTINGS:
                    db.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?)",
                        (f"{key}:{ann}", json.dumps(True)),
                    )
                    db.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?)",
                        (f"{key}:{ben}", json.dumps(True)),
                    )

            await store._run(seed_extra)
            await store.purge_person(ann)
        finally:
            await store.close()

    asyncio.run(run())

    with sqlite3.connect(path) as db:
        # PERSON_TABLES deleted for ann, kept for ben.
        assert db.execute("SELECT sub FROM people").fetchall() == [(ben,)]
        assert db.execute("SELECT id FROM chats").fetchall() == [("chat-b",)]

        # _NULLED: model-a row kept with owner=NULL; model-b unchanged.
        measurements = dict(db.execute("SELECT model, owner FROM memory_measurements").fetchall())
        assert measurements == {"model-a": None, "model-b": ben}

        # PURGE_DELEGATED_TABLES: proposed gone, active nulled, project collection gone.
        items = dict(db.execute("SELECT id, added_by FROM collection_items").fetchall())
        assert items == {"item-a-active": None, "item-b-active": ben}
        assert db.execute("SELECT id FROM collections").fetchall() == [("col-install",)]

        # PURGE_ALLOWLIST: removed_people row kept with email scrubbed; exports audit row kept.
        assert db.execute(
            "SELECT sub, email FROM removed_people WHERE sub = ?", (ann,)
        ).fetchall() == [(ann, None)]
        assert db.execute("SELECT id, subject FROM exports WHERE id = 'exp-a'").fetchall() == [
            ("exp-a", ann)
        ]

        # _PERSON_SETTINGS: ann's keys deleted, ben's keys retained.
        remaining_settings = {r[0] for r in db.execute("SELECT key FROM settings")}
        assert all(f"{k}:{ann}" not in remaining_settings for k in _PERSON_SETTINGS)
        assert all(f"{k}:{ben}" in remaining_settings for k in _PERSON_SETTINGS)
