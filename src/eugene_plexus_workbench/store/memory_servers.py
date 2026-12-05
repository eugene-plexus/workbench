"""External app connections and external memory server sync/backfill queues."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Any

from .memory import MemoryMixin
from .models import (
    _HIDDEN,
    ConnectionRecord,
    MemoryNote,
    _connection,
    note_key,
)


class MemoryServersMixin(MemoryMixin):
    """External connection and memory-server queue/backfill methods on `Store`."""

    async def add_connection(
        self, record: ConnectionRecord, token_hash: str, *, limit: int
    ) -> ConnectionRecord | None:
        """Keep a new connection, or None when the person already has `limit`."""

        def go() -> ConnectionRecord | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                held = db.execute(
                    "SELECT COUNT(*) AS n FROM connections WHERE owner = ?", (record.owner,)
                ).fetchone()["n"]
                if int(held) >= limit:
                    db.execute("COMMIT")
                    return None
                db.execute(
                    "INSERT INTO connections (id, owner, name, token_hash, read_notes, "
                    "search_documents, suggest_notes, created_at, expires_at, search_chats) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.id,
                        record.owner,
                        record.name,
                        token_hash,
                        int(record.read_notes),
                        int(record.search_documents),
                        int(record.suggest_notes),
                        record.created_at,
                        record.expires_at,
                        int(record.search_chats),
                    ),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return record

        return await self._run(go)

    async def connections(self, owner: str) -> list[ConnectionRecord]:
        def go() -> list[ConnectionRecord]:
            rows = self._conn().execute(
                "SELECT * FROM connections WHERE owner = ? ORDER BY created_at DESC, id",
                (owner,),
            )
            return [_connection(r) for r in rows]

        return await self._run(go)

    async def connection_by_token(self, token_hash: str) -> ConnectionRecord | None:
        """The connection whose token hashes to this, whoever holds it."""

        def go() -> ConnectionRecord | None:
            row = (
                self._conn()
                .execute(
                    f"SELECT * FROM connections WHERE token_hash = ? AND owner NOT IN {_HIDDEN}",
                    (token_hash,),
                )
                .fetchone()
            )
            return _connection(row) if row is not None else None

        return await self._run(go)

    async def connection_used(self, connection_id: str, at: float, day: str) -> None:
        """Count one call: `last_used_at`, and today's calls (a new day starts at one)."""

        def go() -> None:
            self._conn().execute(
                "UPDATE connections SET last_used_at = ?, "
                "calls_today = CASE WHEN calls_day = ? THEN calls_today + 1 ELSE 1 END, "
                "calls_day = ? WHERE id = ?",
                (at, day, day, connection_id),
            )

        await self._run(go)

    async def delete_connection(self, owner: str, connection_id: str) -> bool:
        """Revoke: the connection goes, with the suggestions of its the person has not kept.
        False when the person has no such connection."""

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                gone = db.execute(
                    "DELETE FROM connections WHERE id = ? AND owner = ?", (connection_id, owner)
                ).rowcount
                if gone:
                    db.execute(
                        "DELETE FROM memory_notes WHERE owner = ? AND status = 'pending' "
                        "AND source_connection_id = ?",
                        (owner, connection_id),
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return bool(gone)

        return await self._run(go)

    async def add_connection_suggestion(
        self,
        owner: str,
        connection: ConnectionRecord,
        note: MemoryNote,
        *,
        limit: int,
        per_day: int,
        since: float,
    ) -> str | None:
        """Offer one note a connection suggested; None when it is offered, else why not:
        `revoked` (the connection was revoked or ran out since its call was let in),
        `duplicate` (the person has those words, kept or offered), `full` (no room under
        `limit`) or `daily` (the person's `per_day` suggestions since `since` are used up,
        counted here with every chat's, so neither can pass the cap)."""

        def go() -> str | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                # Checked in the write, so a call let in before Revoke leaves nothing behind.
                live = db.execute(
                    "SELECT 1 FROM connections WHERE id = ? AND owner = ? AND expires_at > ?",
                    (connection.id, owner, time.time()),
                ).fetchone()
                if live is None:
                    db.execute("COMMIT")
                    return "revoked"
                # A connection's note is general (MV7-C4): only general notes are its twins,
                # so its answer never says a project holds the words.
                held = {
                    note_key(r["text"])
                    for r in db.execute(
                        "SELECT text FROM memory_notes WHERE owner = ? "
                        "AND status IN ('active', 'pending') AND project_id IS NULL",
                        (owner,),
                    )
                }
                total = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_notes WHERE owner = ?", (owner,)
                ).fetchone()["n"]
                today = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_events "
                    "WHERE owner = ? AND event = 'suggest' AND ts >= ?",
                    (owner, since),
                ).fetchone()["n"]
                why = (
                    "duplicate"
                    if note_key(note.text) in held
                    else "full"
                    if int(total) >= limit
                    else "daily"
                    if int(today) >= per_day
                    else None
                )
                if why is None:
                    latest = db.execute(
                        "SELECT MAX(created_at) AS at FROM memory_notes WHERE owner = ?", (owner,)
                    ).fetchone()["at"]
                    if latest is not None and note.created_at <= latest:
                        note.created_at = note.updated_at = latest + 1e-6
                    db.execute(
                        "INSERT INTO memory_notes (id, owner, text, kind, status, pinned, source, "
                        "quote, created_at, updated_at, source_connection_id, source_connection, "
                        "proposed_tags) "
                        "VALUES (?, ?, ?, ?, 'pending', 0, 'suggested', NULL, ?, ?, ?, ?, ?)",
                        (
                            note.id,
                            owner,
                            note.text,
                            note.kind,
                            note.created_at,
                            note.updated_at,
                            connection.id,
                            connection.name,
                            json.dumps(note.proposed_tags) if note.proposed_tags else None,
                        ),
                    )
                    # The words are in the note; the log says only that it was offered.
                    self._event(db, owner, note.id, "suggest", "connection", None, None)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return why

        return await self._run(go)

    async def memory_server(self, owner: str) -> dict[str, Any] | None:
        """A person's memory server, with its verbs decoded, or None."""

        def go() -> dict[str, Any] | None:
            row = (
                self._conn()
                .execute("SELECT * FROM memory_servers WHERE owner = ?", (owner,))
                .fetchone()
            )
            if row is None:
                return None
            server = dict(row)
            server["verbs"] = json.loads(server["verbs"] or "{}")
            return server

        return await self._run(go)

    async def backfill_owners(self) -> list[str]:
        return await self._run(
            lambda: [
                r[0]
                for r in self._conn().execute(
                    "SELECT owner FROM memory_servers WHERE backfill IS NOT NULL"
                )
            ]
        )

    async def memory_server_live_due(self, now: float) -> list[dict[str, Any]]:
        """Due live work, including forgetting, ahead of any past-chat send."""
        return await self._run(
            lambda: [
                dict(r)
                for r in self._conn().execute(
                    "SELECT q.* FROM memory_server_sent q "
                    "LEFT JOIN memory_servers s ON s.owner = q.owner "
                    "WHERE q.state IN ('send', 'forget') AND q.next_at <= ? AND "
                    "(q.state = 'forget' OR NOT EXISTS "
                    "(SELECT 1 FROM json_each(s.backfill, '$.pending') "
                    "WHERE value = q.document_id)) ORDER BY q.next_at, q.document_id LIMIT 20",
                    (now,),
                )
            ]
        )

    async def memory_server_pending(self, owner: str) -> set[str]:
        return await self._run(
            lambda: {
                r[0]
                for r in self._conn().execute(
                    "SELECT document_id FROM memory_server_sent WHERE owner = ? AND state = 'send'",
                    (owner,),
                )
            }
        )

    async def put_backfill(
        self,
        owner: str,
        url: str,
        state: dict[str, Any],
        queue: Sequence[tuple[str, str]] = (),
        *,
        expected: str | None = None,
    ) -> bool:
        """Commit a cursor and its queue together, only for the server the person confirmed.
        Compare the previous JSON too: Stop or a completed send wins over a stale scan."""

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT url, backfill FROM memory_servers WHERE owner = ?", (owner,)
                ).fetchone()
                if row is None or row["url"] != url or row["backfill"] != expected:
                    db.execute("COMMIT")
                    return False
                pending = list(state.get("pending", []))
                for chat_id, message_id in queue:
                    doc_id = f"{chat_id}:{message_id}"
                    now = time.time()
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO memory_server_sent "
                        "(document_id, owner, chat_id, message_id, state, created_at, next_at) "
                        "VALUES (?, ?, ?, ?, 'send', ?, ?)",
                        (doc_id, owner, chat_id, message_id, now, now),
                    ).rowcount
                    if inserted:
                        pending.append(doc_id)
                    else:
                        state["sent"] += 1
                state["pending"] = pending
                if state.get("exhausted") and not pending and state["state"] == "running":
                    state["state"] = "done"
                db.execute(
                    "UPDATE memory_servers SET backfill = ? WHERE owner = ?",
                    (json.dumps(state), owner),
                )
                db.execute("COMMIT")
                return True
            except BaseException:
                db.execute("ROLLBACK")
                raise

        return await self._run(go)

    async def backfill_result(
        self,
        owner: str,
        url: str,
        document_id: str,
        outcome: str,
        ms: float = 0,
        reason: str | None = None,
    ) -> bool:
        """Record a send and its progress in one transaction; stable document ids replace
        an uncertain remote write after a crash. No exchange words are kept here."""

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT url, backfill FROM memory_servers WHERE owner = ?", (owner,)
                ).fetchone()
                if row is None or row["url"] != url or not row["backfill"]:
                    db.execute("COMMIT")
                    return False
                state = json.loads(row["backfill"])
                if document_id not in state.get("pending", []):
                    db.execute("COMMIT")
                    return False
                if outcome == "failed":
                    state["failures"] = state.get("failures", 0) + 1
                    state["error"] = reason
                    state["errorAt"] = time.time()
                    if state["failures"] >= 3:
                        state["state"] = "stopped"
                else:
                    state["pending"].remove(document_id)
                    state["failures"] = 0
                    state["error"] = None
                    if outcome == "sent":
                        changed = db.execute(
                            "UPDATE memory_server_sent SET state = 'sent', attempts = 0 "
                            "WHERE owner = ? AND document_id = ? AND state = 'send'",
                            (owner, document_id),
                        ).rowcount
                        state["sent"] += bool(changed)
                        samples = [*state.get("samples", []), ms][-20:]
                        state["samples"] = samples
                        state["msPerExchange"] = sum(samples) / len(samples)
                    else:
                        state["skipped"] += 1
                        db.execute(
                            "DELETE FROM memory_server_sent WHERE owner = ? "
                            "AND document_id = ? AND state = 'send'",
                            (owner, document_id),
                        )
                    if (
                        not state["pending"]
                        and state.get("exhausted")
                        and state["state"] == "running"
                    ):
                        state["state"] = "done"
                db.execute(
                    "UPDATE memory_servers SET backfill = ? WHERE owner = ?",
                    (json.dumps(state), owner),
                )
                db.execute("COMMIT")
                return outcome != "sent" or bool(changed)
            except BaseException:
                db.execute("ROLLBACK")
                raise

        return await self._run(go)

    async def connect_memory_server(
        self,
        owner: str,
        url: str,
        token: str,
        name: str,
        verbs: dict[str, Any],
        *,
        linked: bool = False,
    ) -> None:
        """An address change ends consent. A new token at the same address keeps progress."""

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                old = db.execute(
                    "SELECT url FROM memory_servers WHERE owner = ?", (owner,)
                ).fetchone()
                if old is not None and old["url"] != url:
                    db.execute("DELETE FROM memory_server_sent WHERE owner = ?", (owner,))
                db.execute(
                    "INSERT INTO memory_servers "
                    "(owner, url, token, name, verbs, connected_at, linked) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(owner) DO UPDATE SET "
                    "backfill = CASE WHEN memory_servers.url = excluded.url "
                    "THEN backfill ELSE NULL END, "
                    "url = excluded.url, token = excluded.token, name = excluded.name, "
                    "verbs = excluded.verbs, connected_at = excluded.connected_at, "
                    "linked = excluded.linked",
                    (
                        owner,
                        url,
                        "" if linked else token,
                        name,
                        json.dumps(verbs),
                        time.time(),
                        int(linked),
                    ),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)

    async def put_memory_server(
        self,
        owner: str,
        url: str,
        token: str,
        name: str,
        verbs: dict[str, Any],
        *,
        linked: bool = False,
    ) -> None:
        """Legacy entry point, with the same address-change consent as the connect route."""
        await self.connect_memory_server(owner, url, token, name, verbs, linked=linked)

    async def pause_backfill(self, owner: str, paused: bool) -> None:
        """A memory-off pause consumes neither exchanges nor their day for retrying."""

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT backfill FROM memory_servers WHERE owner = ?", (owner,)
                ).fetchone()
                state = json.loads(row[0]) if row and row[0] else {}
                if state.get("state") == "running":
                    now = time.time()
                    if paused and state.get("pausedAt") is None:
                        state.update(pausedAt=now, pauseReason="Paused: memory is off")
                    elif not paused and state.get("pausedAt") is not None:
                        seconds = max(0, now - state.pop("pausedAt"))
                        state.pop("pauseReason", None)
                        db.execute(
                            "UPDATE memory_server_sent SET created_at = created_at + ?, "
                            "next_at = next_at + ? WHERE owner = ? AND state = 'send' "
                            "AND document_id IN (SELECT value FROM json_each(?, '$.pending'))",
                            (seconds, seconds, owner, row[0]),
                        )
                    else:
                        db.execute("COMMIT")
                        return
                    db.execute(
                        "UPDATE memory_servers SET backfill = ? WHERE owner = ?",
                        (json.dumps(state), owner),
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)

    async def group_memory_servers(self) -> list[dict[str, Any]]:
        """Every group's memory server (row 70c): kept as owner `group:<id>`, which no person's
        id is, with its verbs decoded, by owner."""

        def go() -> list[dict[str, Any]]:
            rows = (
                self._conn()
                .execute("SELECT * FROM memory_servers WHERE owner LIKE 'group:%' ORDER BY owner")
                .fetchall()
            )
            found = []
            for row in rows:
                server = dict(row)
                server["verbs"] = json.loads(server["verbs"] or "{}")
                found.append(server)
            return found

        return await self._run(go)

    async def delete_memory_server(self, owner: str) -> None:
        def go() -> None:
            db = self._conn()
            db.execute("BEGIN")
            try:
                db.execute("DELETE FROM memory_server_sent WHERE owner = ?", (owner,))
                db.execute("DELETE FROM memory_servers WHERE owner = ?", (owner,))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)

    async def memory_server_reached(self, owner: str, error: str | None) -> None:
        """Record what the last call to a person's server came to: reached, or the reason."""

        def go() -> None:
            if error is None:
                self._conn().execute(
                    "UPDATE memory_servers SET last_ok_at = ?, last_error = NULL, "
                    "last_error_at = NULL WHERE owner = ?",
                    (time.time(), owner),
                )
            else:
                self._conn().execute(
                    "UPDATE memory_servers SET last_error = ?, last_error_at = ? WHERE owner = ?",
                    (error[:300], time.time(), owner),
                )

        await self._run(go)

    async def memory_server_skipped(self, owner: str) -> None:
        """Count one turn not sent because it looked like a secret."""
        await self._run(
            lambda: self._conn().execute(
                "UPDATE memory_servers SET skipped = skipped + 1 WHERE owner = ?", (owner,)
            )
        )

    async def queue_memory_server_send(self, owner: str, chat_id: str, message_id: str) -> bool:
        """Queue an answered exchange for the person's server, when they have one. Whether
        it was queued."""

        def go() -> bool:
            now = time.time()
            cursor = self._conn().execute(
                "INSERT OR IGNORE INTO memory_server_sent (document_id, owner, chat_id, "
                "message_id, state, next_at, created_at) SELECT ?, ?, ?, ?, 'send', ?, ? "
                "WHERE EXISTS (SELECT 1 FROM memory_servers WHERE owner = ?)",
                (f"{chat_id}:{message_id}", owner, chat_id, message_id, now, now, owner),
            )
            return cursor.rowcount > 0

        return await self._run(go)

    async def memory_server_due(self, now: float, limit: int = 20) -> list[dict[str, Any]]:
        """Exchanges waiting to be sent or forgotten, oldest first."""

        def go() -> list[dict[str, Any]]:
            return [
                dict(row)
                # A removed person's are the purge's to forget (`removal.py`), not the courier's.
                for row in self._conn().execute(
                    "SELECT * FROM memory_server_sent WHERE state IN ('send','forget') "
                    f"AND next_at <= ? AND owner NOT IN {_HIDDEN} ORDER BY next_at LIMIT ?",
                    (now, limit),
                )
            ]

        return await self._run(go)

    async def memory_server_settled(self, document_id: str, state: str) -> bool:
        """A send or forget the server confirmed: a sent exchange is kept as `sent`, a
        forgotten one goes. False when the row had gone meanwhile (its chat was deleted while
        it was being sent)."""

        def go() -> bool:
            db = self._conn()
            if state == "forget":
                cursor = db.execute(
                    "DELETE FROM memory_server_sent WHERE document_id = ? AND state = 'forget'",
                    (document_id,),
                )
            else:
                cursor = db.execute(
                    "UPDATE memory_server_sent SET state = 'sent', attempts = 0 "
                    "WHERE document_id = ? AND state = 'send'",
                    (document_id,),
                )
            return cursor.rowcount > 0

        return await self._run(go)

    async def memory_server_forget_later(self, row: dict[str, Any]) -> None:
        """An exchange sent while its chat was being deleted: to be forgotten, from now."""
        now = time.time()
        await self._run(
            lambda: self._conn().execute(
                "INSERT OR REPLACE INTO memory_server_sent (document_id, owner, chat_id, "
                "message_id, state, attempts, next_at, created_at) "
                "VALUES (?, ?, ?, ?, 'forget', 0, ?, ?)",
                (row["document_id"], row["owner"], row["chat_id"], row["message_id"], now, now),
            )
        )

    async def memory_server_unsent(self, owner: str) -> None:
        """Delete all memory: what waits to be sent is not sent."""
        await self._run(
            lambda: self._conn().execute(
                "DELETE FROM memory_server_sent WHERE owner = ? AND state = 'send'", (owner,)
            )
        )

    async def memory_server_retry(self, document_id: str, next_at: float) -> bool:
        """Try this exchange again at `next_at`. False when its row had gone meanwhile (its
        chat was deleted, or its person removed, while it was being sent)."""
        cursor = await self._run(
            lambda: self._conn().execute(
                "UPDATE memory_server_sent SET attempts = attempts + 1, next_at = ? "
                "WHERE document_id = ?",
                (next_at, document_id),
            )
        )
        return bool(cursor.rowcount > 0)

    async def memory_server_drop(self, document_id: str) -> None:
        await self._run(
            lambda: self._conn().execute(
                "DELETE FROM memory_server_sent WHERE document_id = ?", (document_id,)
            )
        )

    async def memory_server_counts(self, owner: str) -> dict[str, int]:
        """How many exchanges are sent, waiting to be sent, and waiting to be forgotten."""

        def go() -> dict[str, int]:
            counts = {"send": 0, "sent": 0, "forget": 0}
            for row in self._conn().execute(
                "SELECT state, COUNT(*) AS n FROM memory_server_sent WHERE owner = ? "
                "GROUP BY state",
                (owner,),
            ):
                counts[row["state"]] = row["n"]
            return counts

        return await self._run(go)

    async def memory_server_cleared(self, owner: str) -> None:
        """After the server was cleared (Delete all memory): nothing of it is recorded."""
        await self._run(
            lambda: self._conn().execute("DELETE FROM memory_server_sent WHERE owner = ?", (owner,))
        )
