"""Person removal, full physical purge across store and backups, and export logs (row 7)."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .. import branch_store, collection_store
from .core import StoreBase
from .models import (
    _ARTIFACT_SELECT,
    _HIDDEN,
    _artifact,
    _chat,
    _file,
    _hook,
    _media,
    _message,
    _project,
)

#: Every table that holds a person's rows, by the column that finds them, in the order a purge
#: deletes them (row 7). `owner`, `sub` and `subject` name the person; `chat_id` is one of
#: their chats, and `artifact_id` one of their artifacts. A table that holds a person's rows
#: must be listed: `tests/test_person_removal.py` seeds every table with a person column and
#: fails on one the purge leaves. A copy kept from an older schema is purged of the tables and
#: columns it has. `memory_measurements.owner` is who measured a model for the whole install:
#: the measurement stays and the name goes (`_NULLED`).
PERSON_TABLES: tuple[tuple[str, str], ...] = (
    ("deleted_branches", "owner"),
    ("artifact_revisions", "artifact_id"),
    ("agui_events", "chat_id"),
    ("agui_runs", "chat_id"),
    ("agui_runs", "owner"),
    ("interaction_actions", "chat_id"),
    ("interaction_surfaces", "chat_id"),
    ("interaction_surfaces", "owner"),
    ("interaction_cursors", "chat_id"),
    ("chat_summaries", "chat_id"),
    ("chat_summaries", "owner"),
    ("messages", "chat_id"),
    ("files", "chat_id"),
    ("files", "owner"),
    ("artifacts", "chat_id"),
    ("artifacts", "owner"),
    ("memory_server_sent", "chat_id"),
    ("memory_server_sent", "owner"),
    ("memory_servers", "owner"),
    ("memory_note_documents", "owner"),
    ("memory_note_tags", "owner"),
    ("memory_events", "owner"),
    ("memory_notes", "owner"),
    ("memory_tags", "owner"),
    ("memory_prefs", "owner"),
    ("memory_dismissed", "owner"),
    ("memory_model_choices", "owner"),
    ("memory_tidy", "owner"),
    ("connections", "owner"),
    ("documents_prefs", "owner"),
    ("document_folders", "owner"),
    ("media", "owner"),
    ("projects", "owner"),
    # Row 32: their skills (an install skill's owner is `install`, never a person's sub) and
    # which of the install's skills they turned off. Their folder goes with removal's `skills`.
    ("skill_off", "sub"),
    ("skills", "owner"),
    # Row 47: the collections they chose for their chats and projects, what they were granted,
    # and what was shared with them. What they added to a collection stays, by "a former
    # member" (`collection_store.purge_rows`).
    ("collection_links", "owner"),
    ("collection_grants", "subject"),
    ("project_shares", "subject"),
    ("folder_grants", "subject"),
    ("sessions", "sub"),
    ("chats", "owner"),
    ("people", "sub"),
)


_NULLED: tuple[tuple[str, str], ...] = (("memory_measurements", "owner"),)


#: The settings kept per person, as `<name>:<sub>` (`api.py`).
_PERSON_SETTINGS = ("installModeSeen", "runPreviews", "memoryMerges")


def _purge_rows(
    db: sqlite3.Connection, sub: str, *, branch: dict[str, Any] | None = None
) -> dict[str, int]:
    """Delete every row of `sub`'s that `PERSON_TABLES` names, in an open transaction, from the
    tables this store (or copy) has. How many rows went from each table."""
    if branch is not None:
        return branch_store.purge_rows(db, branch)
    have: dict[str, set[str]] = {}
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        have[name] = {row[1] for row in db.execute(f"PRAGMA table_info({name})")}
    chats: list[str] = []
    if "owner" in have.get("chats", set()):
        chats = [r[0] for r in db.execute("SELECT id FROM chats WHERE owner = ?", (sub,))]
    artifacts: list[str] = []
    if {"owner", "chat_id"} <= have.get("artifacts", set()):
        marks = ", ".join("?" for _ in chats)
        artifacts = [
            r[0]
            for r in db.execute(
                f"SELECT id FROM artifacts WHERE owner = ? OR chat_id IN ({marks})", (sub, *chats)
            )
        ]
    found = {"chat_id": chats, "artifact_id": artifacts}
    gone: dict[str, int] = {}
    collection_store.purge_rows(db, sub, have)
    for table, column in PERSON_TABLES:
        if column not in have.get(table, set()):
            continue
        values = found.get(column, [sub])
        if not values:
            continue
        marks = ", ".join("?" for _ in values)
        cursor = db.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", values)
        gone[table] = gone.get(table, 0) + max(cursor.rowcount, 0)
    for table, column in _NULLED:
        if column in have.get(table, set()):
            db.execute(f"UPDATE {table} SET {column} = NULL WHERE {column} = ?", (sub,))
    if "settings" in have:
        keys = [f"{name}:{sub}" for name in _PERSON_SETTINGS]
        db.execute(
            f"DELETE FROM settings WHERE key IN ({', '.join('?' for _ in keys)})", tuple(keys)
        )
    # The removal's own record stays (its id, name and dates), but not the email kept to give
    # the data back (row 7b): it goes here, before the file is written again, so no free page,
    # log or kept copy holds it.
    if "email" in have.get("removed_people", set()):
        db.execute("UPDATE removed_people SET email = NULL WHERE sub = ?", (sub,))
    return gone


def _checkpoint(db: sqlite3.Connection) -> None:
    result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if result is not None and result[0]:
        raise sqlite3.OperationalError("a reader still has the store's write-ahead log open")


def _rewrite(db: sqlite3.Connection) -> None:
    """Leave nothing deleted anywhere in the file: the full-text index's segments merged (a
    deleted word is otherwise kept in them), every page written again (`VACUUM`), and the
    write-ahead log folded in and emptied. `secure_delete` is on, so the pages a delete freed
    held zeros already; this takes them out of the file."""
    for table in ("memory_notes_fts", "chunks_fts"):
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone():
            db.execute(f"INSERT INTO {table} ({table}) VALUES ('optimize')")
    _checkpoint(db)
    db.execute("VACUUM")
    _checkpoint(db)


def _all_copies(path: Path) -> list[Path]:
    """Every copy kept beside the store before a migration (`_keep_backup`), any schema."""
    named = re.compile(rf"{re.escape(path.name)}\.schema-\d+(?:\.\d+)?\.bak")
    if not path.parent.is_dir():
        return []
    return sorted(p for p in path.parent.iterdir() if named.fullmatch(p.name) and p.is_file())


def _purge_copy(
    copy: Path,
    sub: str,
    *,
    branch: dict[str, Any] | None = None,
    removed: branch_store.RemovedRecalls | None = None,
    recalls_only: bool = False,
) -> None:
    """The purge, on one kept copy: its own tables, then the file written again. The copy stays
    for everyone else in it; a copy is one file in rollback-journal mode, as `_keep_backup` makes
    it, and is left that way."""
    db = sqlite3.connect(copy, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            recalls = branch_store.legacy_recalls(db, branch) if branch is not None else []
            if recalls_only and branch is not None:
                branch_store.remove_legacy_recalls(db, branch)
            else:
                _hook("_purge_rows", _purge_rows)(db, sub, branch=branch)
            db.execute("COMMIT")
            if removed is not None:
                removed.add(recalls)
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                db.execute("ROLLBACK")
            raise
        _hook("_rewrite", _rewrite)(db)
    finally:
        db.close()


#: Tables with person-identifying columns handled by delegated purge helpers invoked inside
#: `_purge_rows` rather than directly via `PERSON_TABLES` or `_NULLED`.
PURGE_DELEGATED_TABLES: dict[str, str] = {
    "collection_items": (
        "Handled by `collection_store.purge_rows`: deletes unaccepted `proposed` items added by "
        "the removed person, nulls `added_by` on accepted team items (row 47, call R47-LEAVE: "
        "'a former member'), and deletes all items belonging to the person's own project "
        "collections."
    ),
    "collections": (
        "Handled by `collection_store.purge_rows`: deletes project-owned collections "
        "(`belongs_to = 'project:<id>'`) for the removed person's projects while keeping "
        "install-owned collections."
    ),
}

#: Tables with person-identifying columns that are intentionally retained after a person's purge.
#: Every entry must explain why the table stays and what personal fields, if any, are scrubbed.
PURGE_ALLOWLIST: dict[str, str] = {
    "removed_people": (
        "Row 7 removal lifecycle and audit record: retains `sub`, `name`, dates, and "
        "`state='purged'` so the removal history remains visible; `_purge_rows` explicitly nulls "
        "`email` before `_rewrite` so no contact address remains in pages, WAL, or backups."
    ),
    "exports": (
        "Row 7 export audit log: retains who requested an export of whose data and when "
        "(`asker`, `subject`, dates, `scope`); the export ZIP files on disk are deleted during "
        "removal."
    ),
}


class PurgeMixin(StoreBase):
    """Removed-person lifecycle, purge and export-log methods on `Store`."""

    async def people_to_ask(self) -> list[dict[str, Any]]:
        """Whom to ask Eugene about: everyone who signed in here, but the owner (who is never
        removed) and those already removed. Each with `sub`, `name` and `known_at`."""

        def go() -> list[dict[str, Any]]:
            rows = self._conn().execute(
                "SELECT sub, name, known_at FROM people WHERE role != 'operator' "
                "AND sub != 'operator' AND sub NOT IN "
                "(SELECT sub FROM removed_people WHERE state != 'purged') "
                "ORDER BY first_seen, sub"
            )
            return [dict(r) for r in rows]

        return await self._run(go)

    async def confirm_known(self, subs: Sequence[str], at: float) -> None:
        """Eugene said it has these people, now."""
        if not subs:
            return

        def go() -> None:
            marks = ", ".join("?" for _ in subs)
            self._conn().execute(
                f"UPDATE people SET known_at = ? WHERE sub IN ({marks})", (at, *subs)
            )

        await self._run(go)

    async def back_from_removed(self, subs: Sequence[str]) -> list[str]:
        """Eugene has these people again (a root restored from a backup): their data is theirs
        again. A purge that began finishes, and a purged person's record stays. Which came
        back."""
        if not subs:
            return []

        def go() -> list[str]:
            db = self._conn()
            marks = ", ".join("?" for _ in subs)
            db.execute("BEGIN IMMEDIATE")
            try:
                back = [
                    r[0]
                    for r in db.execute(
                        f"SELECT sub FROM removed_people WHERE sub IN ({marks}) "
                        "AND state IN ('held', 'hidden', 'kept')",
                        tuple(subs),
                    )
                ]
                if back:
                    db.execute(
                        f"DELETE FROM removed_people WHERE sub IN ({', '.join('?' for _ in back)})",
                        tuple(back),
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return back

        return await self._run(go)

    async def hide_people(
        self, hidden: Sequence[tuple[str, str, str, float | None, float | None]]
    ) -> list[str]:
        """Hide each `(sub, name, state, clock_from, delete_at)`, in one transaction: their row in
        `removed_people`, and their sign-ins, their connections to other apps and what waited
        to go to their memory server, gone. Their data stays until it is deleted. Which were
        hidden now (a person already removed is left as they are)."""
        if not hidden:
            return []

        def go() -> list[str]:
            db = self._conn()
            now = time.time()
            done: list[str] = []
            db.execute("BEGIN IMMEDIATE")
            try:
                for sub, name, state, clock_from, delete_at in hidden:
                    # A person purged before, whom a restored Eugene brought back and who was
                    # removed again, is hidden again; anyone else already here is left alone.
                    cursor = db.execute(
                        "INSERT INTO removed_people (sub, name, email, state, found_at, "
                        "clock_from, delete_at) VALUES (?, ?, "
                        "(SELECT email FROM people WHERE sub = ?), ?, ?, ?, ?) "
                        "ON CONFLICT(sub) DO UPDATE SET "
                        "name = excluded.name, email = excluded.email, state = excluded.state, "
                        "found_at = excluded.found_at, clock_from = excluded.clock_from, "
                        "delete_at = excluded.delete_at, steps = '{}', attempts = 0, "
                        "last_error = NULL, purged_at = NULL "
                        "WHERE removed_people.state = 'purged'",
                        (sub, name, sub, state, now, clock_from, delete_at),
                    )
                    if cursor.rowcount <= 0:
                        continue
                    done.append(sub)
                    db.execute("DELETE FROM sessions WHERE sub = ?", (sub,))
                    db.execute("DELETE FROM connections WHERE owner = ?", (sub,))
                    db.execute(
                        "DELETE FROM memory_server_sent WHERE owner = ? AND state = 'send'", (sub,)
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return done

        return await self._run(go)

    async def removed_people(self) -> list[dict[str, Any]]:
        """Everyone removed from Eugene that Workbench knows of, newest first."""

        def go() -> list[dict[str, Any]]:
            rows = self._conn().execute(
                "SELECT * FROM removed_people ORDER BY found_at DESC, name COLLATE NOCASE"
            )
            return [{**dict(r), "steps": json.loads(r["steps"] or "{}")} for r in rows]

        return await self._run(go)

    async def removed_person(self, sub: str) -> dict[str, Any] | None:
        def go() -> dict[str, Any] | None:
            r = (
                self._conn()
                .execute("SELECT * FROM removed_people WHERE sub = ?", (sub,))
                .fetchone()
            )
            return {**dict(r), "steps": json.loads(r["steps"] or "{}")} if r is not None else None

        return await self._run(go)

    async def hidden_subs(self) -> list[str]:
        """Whose data is hidden now: removed, and not yet deleted."""
        return await self._run(lambda: [r[0] for r in self._conn().execute(_HIDDEN[1:-1])])

    async def put_removed(self, sub: str, *, only_from: Sequence[str] = (), **values: Any) -> bool:
        """Change a removed person's row: `state`, `clock_from`, `steps` (a dict), `attempts`,
        `last_error`, `purged_at`, `email`. With `only_from`, only while its state is one of
        those. Whether it changed."""
        allowed = {
            "state",
            "clock_from",
            "delete_at",
            "steps",
            "attempts",
            "last_error",
            "purged_at",
            "email",
        }
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"not removal fields: {sorted(unknown)}")
        if "steps" in values:
            values["steps"] = json.dumps(values["steps"])

        def go() -> bool:
            columns = ", ".join(f"{k} = ?" for k in values)
            where, params = "sub = ?", [sub]
            if only_from:
                where += f" AND state IN ({', '.join('?' for _ in only_from)})"
                params += list(only_from)
            cursor = self._conn().execute(
                f"UPDATE removed_people SET {columns} WHERE {where}", (*values.values(), *params)
            )
            return cursor.rowcount > 0

        return await self._run(go)

    async def person_chat_ids(self, sub: str) -> list[str]:
        """Every chat of the person's, removed or not: what to stop when they are hidden."""
        return await self._run(
            lambda: [
                r[0] for r in self._conn().execute("SELECT id FROM chats WHERE owner = ?", (sub,))
            ]
        )

    async def forgets_owed(self, sub: str) -> list[dict[str, Any]]:
        """What Workbench sent the person's memory server and has not had it forget yet."""
        return await self._run(
            lambda: [
                dict(r)
                for r in self._conn().execute(
                    "SELECT * FROM memory_server_sent WHERE owner = ? AND state IN ('sent', "
                    "'forget') ORDER BY created_at",
                    (sub,),
                )
            ]
        )

    async def purge_person(self, sub: str) -> dict[str, int]:
        """Delete every row of the person's in one transaction, then write the file again so no
        free page, full-text segment or log holds their words (`_rewrite`). How many rows went
        from each table. While it runs, nothing else reads or writes the store (one thread)."""

        def go() -> dict[str, int]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                gone = _hook("_purge_rows", _purge_rows)(db, sub)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            _hook("_rewrite", _rewrite)(db)
            return gone

        return await self._run(go)

    async def purge_copies(
        self,
        sub: str,
        *,
        branch: dict[str, Any] | None = None,
        removed: branch_store.RemovedRecalls | None = None,
        recalls_only: bool = False,
    ) -> list[Path]:
        """The purge, on every copy kept beside the store before a migration. The copies stay,
        for everyone else in them. A half-written copy (`.bak.part`, left by a stop) is removed.
        The copies purged."""

        def go() -> list[Path]:
            self._path.with_name(f"{self._path.name}.part").unlink(missing_ok=True)
            for partial in self._path.parent.glob(f"{self._path.name}.schema-*.bak.part"):
                partial.unlink(missing_ok=True)
            copies = _all_copies(self._path)
            for copy in copies:
                _purge_copy(copy, sub, branch=branch, removed=removed, recalls_only=recalls_only)
            return copies

        return await self._run(go)

    async def export_snapshot(self, sub: str) -> dict[str, Any]:
        """Everything of the person's the store holds that a download carries, whether or not
        they are removed: their chats with every version of every message, their files, media,
        artifacts with every revision, projects and connections (never a token's hash)."""

        def go() -> dict[str, Any]:
            db = self._conn()
            chats = [
                _chat(r)
                for r in db.execute(
                    "SELECT * FROM chats WHERE owner = ? ORDER BY created_at", (sub,)
                )
            ]
            trees = {
                c.id: [
                    _message(r)
                    for r in db.execute(
                        "SELECT * FROM messages WHERE chat_id = ? ORDER BY seq", (c.id,)
                    )
                ]
                for c in chats
            }
            records = [
                _file(r)
                for r in db.execute(
                    "SELECT * FROM files WHERE owner = ? ORDER BY created_at", (sub,)
                )
            ]
            media = [
                _media(r)
                for r in db.execute(
                    "SELECT * FROM media WHERE owner = ? ORDER BY created_at", (sub,)
                )
            ]
            artifacts = []
            for r in db.execute(
                f"{_ARTIFACT_SELECT} WHERE a.owner = ? GROUP BY a.id ORDER BY a.created_at", (sub,)
            ):
                artifact = _artifact(r)
                revisions = [
                    dict(x)
                    for x in db.execute(
                        "SELECT number, source, author, created_at FROM artifact_revisions "
                        "WHERE artifact_id = ? ORDER BY number",
                        (artifact.id,),
                    )
                ]
                artifacts.append((artifact, revisions))
            projects = [
                _project(r)
                for r in db.execute("SELECT * FROM projects WHERE owner = ? ORDER BY name", (sub,))
            ]
            connections = [
                {
                    "name": r["name"],
                    "readsNotes": bool(r["read_notes"]),
                    "searchesDocuments": bool(r["search_documents"]),
                    "suggestsNotes": bool(r["suggest_notes"]),
                    "createdAt": r["created_at"],
                    "expiresAt": r["expires_at"],
                    "lastUsedAt": r["last_used_at"],
                }
                for r in db.execute(
                    "SELECT * FROM connections WHERE owner = ? ORDER BY created_at", (sub,)
                )
            ]
            return {
                "chats": chats,
                "trees": trees,
                "files": records,
                "media": media,
                "artifacts": artifacts,
                "projects": projects,
                "connections": connections,
            }

        return await self._run(go)

    async def add_export(self, row: dict[str, Any]) -> bool:
        """Record a download being made, in the same statement that checks its subject's data
        is not being deleted (row 7): False, and nothing recorded, once their purge has begun,
        so none begins after the purge deleted their downloads."""

        def go() -> bool:
            cursor = self._conn().execute(
                "INSERT INTO exports (id, asker, asker_name, subject, subject_name, scope, state, "
                "created_at, expires_at) SELECT ?, ?, ?, ?, ?, ?, 'making', ?, ? "
                "WHERE NOT EXISTS (SELECT 1 FROM removed_people WHERE sub = ? "
                "AND state IN ('purging', 'purged'))",
                (
                    row["id"],
                    row["asker"],
                    row["asker_name"],
                    row["subject"],
                    row["subject_name"],
                    row["scope"],
                    row["created_at"],
                    row["expires_at"],
                    row["subject"],
                ),
            )
            return bool(cursor.rowcount > 0)

        return await self._run(go)

    @staticmethod
    def _export(row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "holds": json.loads(row["holds"] or "{}")}

    async def export_row(self, export_id: str) -> dict[str, Any] | None:
        def go() -> dict[str, Any] | None:
            r = self._conn().execute("SELECT * FROM exports WHERE id = ?", (export_id,)).fetchone()
            return self._export(r) if r is not None else None

        return await self._run(go)

    async def exports_by(self, asker: str) -> list[dict[str, Any]]:
        """The downloads `asker` asked for, newest first."""
        return await self._run(
            lambda: [
                self._export(r)
                for r in self._conn().execute(
                    "SELECT * FROM exports WHERE asker = ? ORDER BY created_at DESC LIMIT 50",
                    (asker,),
                )
            ]
        )

    async def export_log(self, limit: int = 200) -> list[dict[str, Any]]:
        """Every download the owner made of another person's data, newest first."""
        return await self._run(
            lambda: [
                self._export(r)
                for r in self._conn().execute(
                    "SELECT * FROM exports WHERE scope = 'owner' ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                )
            ]
        )

    async def put_export(self, export_id: str, **values: Any) -> None:
        allowed = {"state", "holds", "size", "error"}
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"not export fields: {sorted(unknown)}")
        if "holds" in values:
            values["holds"] = json.dumps(values["holds"])

        def go() -> None:
            columns = ", ".join(f"{k} = ?" for k in values)
            self._conn().execute(
                f"UPDATE exports SET {columns} WHERE id = ?", (*values.values(), export_id)
            )

        await self._run(go)

    async def exports_holding(self, sub: str) -> list[dict[str, Any]]:
        """Downloads whose file may still hold the person's data: theirs, or of them."""
        return await self._run(
            lambda: [
                self._export(r)
                for r in self._conn().execute(
                    "SELECT * FROM exports WHERE (asker = ? OR subject = ?) "
                    "AND state IN ('making', 'ready', 'failed')",
                    (sub, sub),
                )
            ]
        )

    async def fail_unfinished_exports(self, error: str) -> list[str]:
        """Start: every download still being made was cut off by a stop. Each fails with
        `error`; their ids."""

        def go() -> list[str]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                cut = [r[0] for r in db.execute("SELECT id FROM exports WHERE state = 'making'")]
                db.execute(
                    "UPDATE exports SET state = 'failed', error = ? WHERE state = 'making'",
                    (error,),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return cut

        return await self._run(go)

    async def exports_due(self, now: float) -> list[dict[str, Any]]:
        """Downloads kept past their day: their files go, their log rows stay."""
        return await self._run(
            lambda: [
                self._export(r)
                for r in self._conn().execute(
                    "SELECT * FROM exports WHERE state IN ('ready', 'failed', 'making') "
                    "AND expires_at <= ?",
                    (now,),
                )
            ]
        )
