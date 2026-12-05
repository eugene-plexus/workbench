"""Memory notes CRUD, history, search, tags, preferences and model choices."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from collections.abc import Sequence
from typing import Any

from .core import StoreBase
from .models import (
    _HIDDEN,
    _NOTE_LIST,
    FORGOTTEN_RESULT,
    MAX_NOTE_DOCUMENTS,
    MAX_TAGS,
    MEMORY_PREFS_DEFAULT,
    REMOVED_RESULT,
    MemoryFull,
    MemoryNote,
    TagListFull,
    _encode,
    _hook,
    _note,
    _snapshot,
    note_key,
    tag_key,
)


class MemoryMixin(StoreBase):
    """Memory notes, tags, prefs, model choices and measurements on `Store`."""

    @staticmethod
    def _event(
        db: sqlite3.Connection,
        owner: str,
        note_id: str,
        event: str,
        actor: str,
        old: str | None,
        new: str | None,
    ) -> None:
        db.execute(
            "INSERT INTO memory_events (owner, note_id, ts, event, actor, old_text, new_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (owner, note_id, time.time(), event, actor, old, new),
        )

    @staticmethod
    def _drop_from_chats(db: sqlite3.Connection, owner: str, note_ids: set[str] | None) -> None:
        """Take the person's chats' saved copies of these notes (all notes when
        None) away, so the next request in each takes a new copy without them.
        A deleted note is not sent again, and its words are kept nowhere."""
        if note_ids is None:
            db.execute(
                "UPDATE chats SET memory_snapshot = NULL "
                "WHERE owner = ? AND memory_snapshot IS NOT NULL",
                (owner,),
            )
            return
        for row in db.execute(
            "SELECT id, memory_snapshot FROM chats WHERE owner = ? AND memory_snapshot IS NOT NULL",
            (owner,),
        ).fetchall():
            saved = _snapshot(row["memory_snapshot"])
            # A copy that cannot be read is dropped too: it is not worth keeping.
            if saved is None or note_ids & set(saved.get("ids") or []):
                db.execute("UPDATE chats SET memory_snapshot = NULL WHERE id = ?", (row["id"],))

    @staticmethod
    def _tags_of(
        db: sqlite3.Connection, owner: str, note_ids: Sequence[str] | None = None
    ) -> dict[str, list[str]]:
        """Each of the person's notes' tags (only these notes' when given), by note id, as
        their list writes them."""
        found: dict[str, list[str]] = {}
        sql = (
            "SELECT l.note_id, t.tag FROM memory_note_tags AS l JOIN memory_tags AS t "
            "ON t.owner = l.owner AND t.key = l.key WHERE l.owner = ?"
        )
        batches: list[list[str] | None] = [None]
        if note_ids is not None:
            wanted = list(note_ids)
            batches = [wanted[i : i + 500] for i in range(0, len(wanted), 500)]
        for batch in batches:
            where, params = "", [owner]
            if batch is not None:
                where = f" AND l.note_id IN ({', '.join('?' for _ in batch)})"
                params += batch
            for row in db.execute(sql + where + " ORDER BY t.key", params):
                found.setdefault(row["note_id"], []).append(row["tag"])
        return found

    @staticmethod
    def _link_tags(
        db: sqlite3.Connection, owner: str, note_id: str, tags: Sequence[str], now: float
    ) -> None:
        """Set a note's tags to exactly these. A tag not on the person's list is added to it
        (the person wrote it); `TagListFull` when the list has no room for it."""
        db.execute("DELETE FROM memory_note_tags WHERE note_id = ? AND owner = ?", (note_id, owner))
        for tag in tags:
            key = tag_key(tag)
            listed = db.execute(
                "SELECT 1 FROM memory_tags WHERE owner = ? AND key = ?", (owner, key)
            ).fetchone()
            if listed is None:
                held = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_tags WHERE owner = ?", (owner,)
                ).fetchone()["n"]
                if int(held) >= MAX_TAGS:
                    raise TagListFull(MAX_TAGS)
                db.execute(
                    "INSERT INTO memory_tags (owner, key, tag, description, created_at) "
                    "VALUES (?, ?, ?, '', ?)",
                    (owner, key, tag, now),
                )
            db.execute(
                "INSERT OR IGNORE INTO memory_note_tags (owner, note_id, key) VALUES (?, ?, ?)",
                (owner, note_id, key),
            )

    def _notes(
        self,
        db: sqlite3.Connection,
        owner: str,
        where: str,
        params: Sequence[Any],
        *,
        with_body: bool,
        order: str = " ORDER BY created_at DESC, rowid DESC",
    ) -> list[MemoryNote]:
        columns = "*" if with_body else _hook("_NOTE_LIST", _NOTE_LIST)
        rows = db.execute(
            f"SELECT {columns} FROM memory_notes WHERE owner = ?{where}{order}", (owner, *params)
        ).fetchall()
        few = len(rows) <= 500
        tags = self._tags_of(db, owner, [r["id"] for r in rows] if few else None) if rows else {}
        notes = [_note(r) for r in rows]
        for note in notes:
            note.tags = tags.get(note.id, [])
        return notes

    @staticmethod
    def _scrub_notes(db: sqlite3.Connection) -> None:
        """After a delete, leave none of its words in the file: the titles' full-text index
        keeps a deleted word in its segments until they are merged, and the log holds the
        pages it wrote until it is folded in. Best effort: the delete is committed."""
        with contextlib.suppress(sqlite3.Error):
            db.execute("INSERT INTO memory_notes_fts (memory_notes_fts) VALUES ('optimize')")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    @staticmethod
    def _drop_from_answers(
        db: sqlite3.Connection, owner: str, titles: dict[str, str] | None
    ) -> None:
        """Take deleted notes (`titles`: id -> title; every note when None) out of what the
        person's answers kept of them (MV1): a turn's record (`memory_used`) loses them, and a
        `search_memory` result that named one is replaced, so neither the page nor a later
        request carries a deleted note's words."""
        wanted = None if titles is None else {" ".join(t.split()) for t in titles.values()}
        rows = db.execute(
            "SELECT m.id, m.memory_used, m.tool_rounds FROM messages AS m "
            "JOIN chats AS c ON c.id = m.chat_id WHERE c.owner = ? AND m.role = 'assistant' "
            "AND (m.memory_used IS NOT NULL OR m.tool_rounds LIKE '%\"memory%')",
            (owner,),
        ).fetchall()
        for row in rows:
            changes: dict[str, str | None] = {}
            used = _snapshot(row["memory_used"])
            if used is not None:
                notes = [n for n in used.get("notes") or [] if isinstance(n, dict)]
                kept = [] if titles is None else [n for n in notes if n.get("id") not in titles]
                if len(kept) != len(notes):
                    used["notes"] = kept
                    used["forgotten"] = int(used.get("forgotten") or 0) + len(notes) - len(kept)
                    changes["memory_used"] = json.dumps(used)
            try:
                rounds = json.loads(row["tool_rounds"] or "[]")
            except ValueError:
                rounds = []
            touched = False
            for turn in rounds if isinstance(rounds, list) else []:
                for call in turn.get("calls") or [] if isinstance(turn, dict) else []:
                    if (
                        isinstance(call, dict)
                        and call.get("serverId") == "memory-write"
                        and (titles is None or call.get("note") in titles)
                        and call.get("note")
                    ):
                        # MV3b: a note `remember` kept and the person removed since.
                        call["result"] = REMOVED_RESULT
                        call["removed"] = True
                        call.pop("noteText", None)
                        touched = True
                        continue
                    if not isinstance(call, dict) or call.get("serverId") != "memory":
                        continue
                    result = str(call.get("result") or "")
                    if wanted is None or any(t and t in result for t in wanted):
                        call["result"] = FORGOTTEN_RESULT
                        call["content"] = []
                        touched = True
            if touched:
                changes["tool_rounds"] = json.dumps(rounds)
            if changes:
                columns = ", ".join(f"{k} = ?" for k in changes)
                db.execute(
                    f"UPDATE messages SET {columns} WHERE id = ?", (*changes.values(), row["id"])
                )

    @staticmethod
    def _insert_note(db: sqlite3.Connection, note: MemoryNote) -> None:
        # "Newest first" must be a fact, not a coin toss: a clock that ticks in 15 ms
        # steps gives two notes made together one moment, so a note is always later than
        # the person's latest.
        latest = db.execute(
            "SELECT MAX(created_at) AS at FROM memory_notes WHERE owner = ?", (note.owner,)
        ).fetchone()["at"]
        if latest is not None and note.created_at <= latest:
            note.created_at = note.updated_at = latest + 1e-6
        if note.valid_from is None:
            note.valid_from = note.created_at
        db.execute(
            "INSERT INTO memory_notes (id, owner, text, kind, status, pinned, source, "
            "source_chat_id, source_message_id, quote, expires_at, revisit_at, "
            "created_at, updated_at, last_used_at, use_count, replaces, body, valid_from, "
            "source_connection_id, source_connection, proposed_tags, model, policy, auto, "
            "seen_at, project_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?)",
            (
                note.id,
                note.owner,
                note.text,
                note.kind,
                note.status,
                int(note.pinned),
                note.source,
                note.source_chat_id,
                note.source_message_id,
                note.quote,
                note.expires_at,
                note.revisit_at,
                note.created_at,
                note.updated_at,
                note.last_used_at,
                note.use_count,
                note.replaces,
                note.body or "",
                note.valid_from,
                note.source_connection_id,
                note.source_connection,
                json.dumps(note.proposed_tags) if note.proposed_tags else None,
                note.model,
                note.policy,
                int(note.auto),
                note.seen_at,
                note.project_id,
            ),
        )

    @staticmethod
    def _supersede(
        db: sqlite3.Connection, owner: str, old_id: str, new_id: str, at: float, actor: str
    ) -> bool:
        """`old_id` is replaced by `new_id`: kept as history, never sent again, and taken
        from every chat's frozen copy."""
        done = db.execute(
            "UPDATE memory_notes SET status = 'superseded', superseded_at = ?, superseded_by = ?, "
            "updated_at = ? WHERE id = ? AND owner = ? AND status = 'active'",
            (at, new_id, at, old_id, owner),
        ).rowcount
        if done:
            MemoryMixin._event(db, owner, old_id, "supersede", actor, None, None)
            MemoryMixin._drop_from_chats(db, owner, {old_id})
        return bool(done)

    @staticmethod
    def _put_tag(
        db: sqlite3.Connection, owner: str, tag: str, description: str | None, now: float
    ) -> str:
        """`added`, `updated` or `same`."""
        key = tag_key(tag)
        row = db.execute(
            "SELECT description FROM memory_tags WHERE owner = ? AND key = ?", (owner, key)
        ).fetchone()
        if row is None:
            held = db.execute(
                "SELECT COUNT(*) AS n FROM memory_tags WHERE owner = ?", (owner,)
            ).fetchone()["n"]
            if int(held) >= MAX_TAGS:
                raise TagListFull(MAX_TAGS)
            db.execute(
                "INSERT INTO memory_tags (owner, key, tag, description, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (owner, key, tag, description or "", now),
            )
            return "added"
        if description is not None and description != row["description"]:
            db.execute(
                "UPDATE memory_tags SET description = ? WHERE owner = ? AND key = ?",
                (description, owner, key),
            )
            return "updated"
        return "same"

    @staticmethod
    def _carry_documents(db: sqlite3.Connection, owner: str, from_id: str, to_id: str) -> None:
        """`to_id` rests on what `from_id` did: a new version, a kept replacement, a merge.
        A document both name keeps `to_id`'s link; past `MAX_NOTE_DOCUMENTS`, the oldest
        links of `from_id` come over first and the rest do not."""
        held = db.execute(
            "SELECT COUNT(*) AS n FROM memory_note_documents WHERE owner = ? AND note_id = ?",
            (owner, to_id),
        ).fetchone()["n"]
        room = MAX_NOTE_DOCUMENTS - int(held)
        if room <= 0:
            return
        db.execute(
            "INSERT OR IGNORE INTO memory_note_documents (owner, note_id, doc_id, scope, source, "
            "name, sha256, place, how, linked_at, snoozed_until, snoozed_sha) "
            "SELECT owner, ?, doc_id, scope, source, name, sha256, place, how, linked_at, "
            "snoozed_until, snoozed_sha FROM memory_note_documents WHERE owner = ? AND note_id = ? "
            "AND doc_id NOT IN (SELECT doc_id FROM memory_note_documents WHERE note_id = ?) "
            "ORDER BY linked_at, doc_id LIMIT ?",
            (to_id, owner, from_id, to_id, room),
        )

    async def memory_notes(
        self, owner: str, *, status: str | None = "active", with_body: bool = False
    ) -> list[MemoryNote]:
        """The person's notes, newest first; every status when `status` is None. A body is
        read only with `with_body`; otherwise `body` is None and `body_chars` its length."""

        def go() -> list[MemoryNote]:
            where, params = ("", []) if status is None else (" AND status = ?", [status])
            return self._notes(self._conn(), owner, where, params, with_body=with_body)

        return await self._run(go)

    async def memory_notes_by_ids(
        self, owner: str, note_ids: Sequence[str], *, with_body: bool = False
    ) -> list[MemoryNote]:
        """These of the person's notes, whatever their status, in no order. An id that is
        not theirs is not found."""
        wanted = list(dict.fromkeys(note_ids))
        if not wanted:
            return []

        def go() -> list[MemoryNote]:
            db = self._conn()
            found: list[MemoryNote] = []
            for start in range(0, len(wanted), 500):
                part = wanted[start : start + 500]
                marks = ", ".join("?" for _ in part)
                found += self._notes(
                    db, owner, f" AND id IN ({marks})", part, with_body=with_body, order=""
                )
            return found

        return await self._run(go)

    async def memory_note(
        self, owner: str, note_id: str, *, with_body: bool = True
    ) -> MemoryNote | None:
        def go() -> MemoryNote | None:
            found = self._notes(self._conn(), owner, " AND id = ?", [note_id], with_body=with_body)
            return found[0] if found else None

        return await self._run(go)

    async def note_history(self, owner: str, note_id: str) -> list[MemoryNote]:
        """The versions a note replaced, newest first, bodies and all."""

        def go() -> list[MemoryNote]:
            db = self._conn()
            chain: list[MemoryNote] = []
            seen = {note_id}
            current = note_id
            while True:
                found = self._notes(
                    db, owner, " AND superseded_by = ?", [current], with_body=True, order=""
                )
                if not found or found[0].id in seen:
                    return chain
                chain.append(found[0])
                seen.add(found[0].id)
                current = found[0].id

        return await self._run(go)

    async def memory_owners(self) -> list[str]:
        """Everyone who has a note of any kind: whose index holds notes, or may."""

        def go() -> list[str]:
            return [
                r[0]
                for r in self._conn().execute(
                    f"SELECT DISTINCT owner FROM memory_notes WHERE owner NOT IN {_HIDDEN}"
                )
            ]

        return await self._run(go)

    async def memory_count(self, owner: str) -> int:
        def go() -> int:
            row = (
                self._conn()
                .execute("SELECT COUNT(*) AS n FROM memory_notes WHERE owner = ?", (owner,))
                .fetchone()
            )
            return int(row["n"])

        return await self._run(go)

    async def add_memory_note(
        self, note: MemoryNote, *, limit: int, actor: str = "person"
    ) -> tuple[MemoryNote, bool]:
        """Keep a note, with its tags (`note.tags`; one not on the list is added to it):
        `(the note, True)`. The same title and body already kept are not kept twice:
        `(the one already there, False)`. Raises `MemoryFull` at `limit` notes, and
        `TagListFull`. The count, the check and the insert are one step."""

        def go() -> tuple[MemoryNote, bool]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                wanted = note_key(note.text)
                body = note.body or ""
                # Titles first, and a body read only where the title is the same.
                twin = next(
                    (
                        r
                        for r in db.execute(
                            "SELECT id, text FROM memory_notes "
                            "WHERE owner = ? AND status = 'active' AND project_id IS ?",
                            (note.owner, note.project_id),
                        ).fetchall()
                        if note_key(r["text"]) == wanted
                        and db.execute(
                            "SELECT body FROM memory_notes WHERE id = ?", (r["id"],)
                        ).fetchone()["body"]
                        == body
                    ),
                    None,
                )
                if twin is not None:
                    found = self._notes(
                        db, note.owner, " AND id = ?", [twin["id"]], with_body=True
                    )[0]
                    db.execute("COMMIT")
                    return found, False
                total = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_notes "
                    "WHERE owner = ? AND status != 'pending'",
                    (note.owner,),
                ).fetchone()["n"]
                if total >= limit:
                    raise MemoryFull(limit)
                self._insert_note(db, note)
                self._link_tags(db, note.owner, note.id, note.tags, time.time())
                self._event(db, note.owner, note.id, "add", actor, None, note.text)
                note.tags = self._tags_of(db, note.owner).get(note.id, [])
                note.body_chars = len(body)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return note, True

        return await self._run(go)

    async def update_memory_note(
        self,
        owner: str,
        note_id: str,
        *,
        text: str | None = None,
        body: str | None = None,
        kind: str | None = None,
        pinned: bool | None = None,
        tags: Sequence[str] | None = None,
        actor: str = "person",
    ) -> MemoryNote | None:
        """Change a current note in place: its words, body, kind, pin or tags (a typo, a
        better word; a fact that changed is `supersede_memory_note`). None when the person
        has no such current note. The log keeps the title before and after, until the note
        goes."""

        def go() -> MemoryNote | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM memory_notes WHERE id = ? AND owner = ? AND status = 'active'",
                    (note_id, owner),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return None
                changes: dict[str, Any] = {}
                if text is not None and text != row["text"]:
                    changes["text"] = text
                if body is not None and body != row["body"]:
                    changes["body"] = body
                if kind is not None and kind != row["kind"]:
                    changes["kind"] = kind
                if pinned is not None and int(pinned) != row["pinned"]:
                    changes["pinned"] = int(pinned)
                now = time.time()
                retagged = False
                if tags is not None:
                    before = sorted(self._tags_of(db, owner).get(note_id, []), key=tag_key)
                    if [tag_key(t) for t in before] != sorted(tag_key(t) for t in tags):
                        self._link_tags(db, owner, note_id, tags, now)
                        retagged = True
                if changes or retagged:
                    columns = ", ".join(f"{k} = ?" for k in changes)
                    db.execute(
                        f"UPDATE memory_notes SET {columns}{', ' if columns else ''}"
                        # Editing or pinning a note a model kept makes it the person's: no
                        # longer the model's to undo or remove, and seen (call 12).
                        "updated_at = ?, auto = 0 "
                        "WHERE id = ? AND owner = ?",
                        (*changes.values(), now, note_id, owner),
                    )
                    self._event(
                        db,
                        owner,
                        note_id,
                        "edit",
                        actor,
                        row["text"] if "text" in changes else None,
                        changes.get("text"),
                    )
                fresh = self._notes(db, owner, " AND id = ?", [note_id], with_body=True)[0]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return fresh

        return await self._run(go)

    async def supersede_memory_note(
        self,
        owner: str,
        note_id: str,
        new: MemoryNote,
        *,
        limit: int | None = None,
        actor: str = "person",
    ) -> MemoryNote | None:
        """Save a changed fact as a new version: `new` is kept (its tags as `new.tags`) and
        the current note `note_id` becomes its earlier version. None when the person has no
        such current note. Earlier versions are stored notes and count: `MemoryFull` at
        `limit`."""

        def go() -> MemoryNote | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT id FROM memory_notes WHERE id = ? AND owner = ? AND status = 'active'",
                    (note_id, owner),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return None
                if limit is not None:
                    total = db.execute(
                        "SELECT COUNT(*) AS n FROM memory_notes "
                        "WHERE owner = ? AND status != 'pending'",
                        (owner,),
                    ).fetchone()["n"]
                    if total >= limit:
                        raise MemoryFull(limit)
                now = time.time()
                new.valid_from = None
                self._insert_note(db, new)
                self._link_tags(db, owner, new.id, new.tags, now)
                self._event(db, owner, new.id, "add", actor, None, new.text)
                self._supersede(db, owner, note_id, new.id, new.created_at, actor)
                self._carry_documents(db, owner, note_id, new.id)
                fresh = self._notes(db, owner, " AND id = ?", [new.id], with_body=True)[0]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return fresh

        return await self._run(go)

    async def delete_memory_note(self, owner: str, note_id: str) -> list[str]:
        """Forget a note, for real: its row, its index entry and its tags go, its log keeps
        no words, and no chat keeps a copy. A current note takes its earlier versions with
        it; an earlier version goes alone, and the one it replaced now replaces the one it
        followed. Returns the ids that went (none when it is not theirs)."""

        def go() -> list[str]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT id, status, superseded_by FROM memory_notes WHERE id = ? AND owner = ?",
                    (note_id, owner),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return []
                gone = [note_id]
                if row["status"] == "superseded":
                    db.execute(
                        "UPDATE memory_notes SET superseded_by = ? "
                        "WHERE owner = ? AND superseded_by = ?",
                        (row["superseded_by"], owner, note_id),
                    )
                else:
                    current = note_id
                    while True:
                        earlier = db.execute(
                            "SELECT id FROM memory_notes WHERE owner = ? AND superseded_by = ?",
                            (owner, current),
                        ).fetchone()
                        if earlier is None or earlier["id"] in gone:
                            break
                        gone.append(earlier["id"])
                        current = earlier["id"]
                titles = {
                    r["id"]: r["text"]
                    for one in gone
                    for r in db.execute(
                        "SELECT id, text FROM memory_notes WHERE id = ? AND owner = ?", (one, owner)
                    )
                }
                for one in gone:
                    db.execute("DELETE FROM memory_notes WHERE id = ? AND owner = ?", (one, owner))
                    self._event(db, owner, one, "delete", "person", None, None)
                self._drop_from_chats(db, owner, set(gone))
                self._drop_from_answers(db, owner, titles)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            self._scrub_notes(db)
            return gone

        return await self._run(go)

    async def delete_memory_notes(self, owner: str) -> int:
        """Forget every note the person has, as `delete_memory_note` does each. Their tag
        list stays: it is a list of words, not notes."""

        def go() -> int:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO memory_events (owner, note_id, ts, event, actor) "
                    "SELECT owner, id, ?, 'delete', 'person' FROM memory_notes WHERE owner = ?",
                    (time.time(), owner),
                )
                count = db.execute("DELETE FROM memory_notes WHERE owner = ?", (owner,)).rowcount
                db.execute("DELETE FROM memory_note_tags WHERE owner = ?", (owner,))
                db.execute("DELETE FROM memory_dismissed WHERE owner = ?", (owner,))
                db.execute("DELETE FROM memory_tidy WHERE owner = ?", (owner,))
                self._drop_from_chats(db, owner, None)
                self._drop_from_answers(db, owner, None)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            self._scrub_notes(db)
            return count

        return await self._run(go)

    async def memory_tags(self, owner: str) -> list[dict[str, Any]]:
        """The person's tags, by name: each `{tag, key, description, notes}`, where `notes`
        counts the current and pending notes carrying it."""

        def go() -> list[dict[str, Any]]:
            rows = self._conn().execute(
                "SELECT t.tag, t.key, t.description, "
                "(SELECT COUNT(*) FROM memory_note_tags AS l JOIN memory_notes AS n "
                "ON n.id = l.note_id WHERE l.owner = t.owner AND l.key = t.key "
                "AND n.status IN ('active', 'pending')) AS notes "
                "FROM memory_tags AS t WHERE t.owner = ? ORDER BY t.key",
                (owner,),
            )
            return [
                {
                    "tag": r["tag"],
                    "key": r["key"],
                    "description": r["description"],
                    "notes": int(r["notes"]),
                }
                for r in rows
            ]

        return await self._run(go)

    async def put_memory_tag(self, owner: str, tag: str, description: str | None) -> dict[str, Any]:
        """Add a tag to the list, or change the description of one on it (None leaves it).
        Raises `TagListFull`."""

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._put_tag(db, owner, tag, description, time.time())
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)
        found = [t for t in await self.memory_tags(owner) if t["key"] == tag_key(tag)]
        return found[0]

    async def rename_memory_tag(self, owner: str, tag: str, new: str) -> int | None:
        """Rename a tag; every note follows. A new name that is already on the list merges
        the two (each note carries it once, and the old description goes unless the kept
        one has none). Returns how many notes now carry the new name; None when the person
        has no such tag."""

        def go() -> int | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                old_key, new_key = tag_key(tag), tag_key(new)
                old = db.execute(
                    "SELECT description FROM memory_tags WHERE owner = ? AND key = ?",
                    (owner, old_key),
                ).fetchone()
                if old is None:
                    db.execute("COMMIT")
                    return None
                if new_key == old_key:
                    db.execute(
                        "UPDATE memory_tags SET tag = ? WHERE owner = ? AND key = ?",
                        (new, owner, old_key),
                    )
                else:
                    kept = db.execute(
                        "SELECT description FROM memory_tags WHERE owner = ? AND key = ?",
                        (owner, new_key),
                    ).fetchone()
                    if kept is None:
                        db.execute(
                            "UPDATE memory_tags SET tag = ?, key = ? WHERE owner = ? AND key = ?",
                            (new, new_key, owner, old_key),
                        )
                    else:
                        if not kept["description"] and old["description"]:
                            db.execute(
                                "UPDATE memory_tags SET description = ? "
                                "WHERE owner = ? AND key = ?",
                                (old["description"], owner, new_key),
                            )
                        db.execute(
                            "DELETE FROM memory_tags WHERE owner = ? AND key = ?", (owner, old_key)
                        )
                    db.execute(
                        "UPDATE OR IGNORE memory_note_tags SET key = ? WHERE owner = ? AND key = ?",
                        (new_key, owner, old_key),
                    )
                    db.execute(
                        "DELETE FROM memory_note_tags WHERE owner = ? AND key = ?", (owner, old_key)
                    )
                count = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_note_tags WHERE owner = ? AND key = ?",
                    (owner, new_key),
                ).fetchone()["n"]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return int(count)

        return await self._run(go)

    async def delete_memory_tag(self, owner: str, tag: str) -> int | None:
        """Take a tag off the list and off every note (the notes stay). Returns how many
        notes lost it; None when the person has no such tag."""

        def go() -> int | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                key = tag_key(tag)
                gone = db.execute(
                    "DELETE FROM memory_tags WHERE owner = ? AND key = ?", (owner, key)
                ).rowcount
                if not gone:
                    db.execute("COMMIT")
                    return None
                count = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_note_tags AS l JOIN memory_notes AS n "
                    "ON n.id = l.note_id WHERE l.owner = ? AND l.key = ? "
                    "AND n.status IN ('active', 'pending')",
                    (owner, key),
                ).fetchone()["n"]
                db.execute("DELETE FROM memory_note_tags WHERE owner = ? AND key = ?", (owner, key))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return int(count)

        return await self._run(go)

    async def import_memory_tags(
        self, owner: str, rows: Sequence[tuple[str, str | None]], *, replace: bool = False
    ) -> dict[str, Any]:
        """Bring in a list: each `(tag, description or None)` is added, or its description
        updated (None, or an empty one, leaves the kept description). With `replace`, every
        tag not in `rows` is deleted too, from the list and from its notes. In one step;
        raises `TagListFull` and changes nothing when the list would pass the limit.
        Returns `{added, updated, removed: [{tag, notes}]}`."""

        def go() -> dict[str, Any]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                now = time.time()
                added = updated = 0
                wanted = {tag_key(tag) for tag, _ in rows}
                removed: list[dict[str, Any]] = []
                if replace:
                    for row in db.execute(
                        "SELECT tag, key FROM memory_tags WHERE owner = ? ORDER BY key", (owner,)
                    ).fetchall():
                        if row["key"] in wanted:
                            continue
                        notes = db.execute(
                            "DELETE FROM memory_note_tags WHERE owner = ? AND key = ?",
                            (owner, row["key"]),
                        ).rowcount
                        db.execute(
                            "DELETE FROM memory_tags WHERE owner = ? AND key = ?",
                            (owner, row["key"]),
                        )
                        removed.append({"tag": row["tag"], "notes": int(notes)})
                for tag, description in rows:
                    said = self._put_tag(db, owner, tag, description or None, now)
                    added += said == "added"
                    updated += said == "updated"
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return {"added": added, "updated": updated, "removed": removed}

        return await self._run(go)

    async def tags_removed_by(self, owner: str, keep: Sequence[str]) -> list[dict[str, Any]]:
        """What Replace my list would take away, keeping only `keep`: `[{tag, notes}]`."""
        wanted = {tag_key(t) for t in keep}
        return [
            {"tag": t["tag"], "notes": t["notes"]}
            for t in await self.memory_tags(owner)
            if t["key"] not in wanted
        ]

    async def search_memory(self, owner: str, match: str, *, limit: int = 5) -> list[MemoryNote]:
        """The person's active notes that match an FTS5 expression, best first.
        The owner is part of the query that finds them, so what ranks is never
        someone else's note."""

        def go() -> list[MemoryNote]:
            rows = self._conn().execute(
                "SELECT n.* FROM memory_notes_fts JOIN memory_notes AS n "
                "ON n.rowid = memory_notes_fts.rowid "
                "WHERE memory_notes_fts MATCH ? AND n.owner = ? AND n.status = 'active' "
                "ORDER BY bm25(memory_notes_fts), n.created_at DESC LIMIT ?",
                (match, owner, limit),
            )
            return [_note(r) for r in rows]

        return await self._run(go)

    async def mark_memory_used(self, owner: str, note_ids: Sequence[str], now: float) -> None:
        """These notes went into a chat's first request."""
        if not note_ids:
            return

        def go() -> None:
            marks = ", ".join("?" for _ in note_ids)
            self._conn().execute(
                "UPDATE memory_notes SET last_used_at = ?, use_count = use_count + 1 "
                f"WHERE owner = ? AND id IN ({marks})",
                (now, owner, *note_ids),
            )

        await self._run(go)

    async def memory_prefs(self, owner: str) -> dict[str, Any]:
        """The person's memory settings, with every one filled in."""

        def go() -> dict[str, Any]:
            row = (
                self._conn()
                .execute("SELECT * FROM memory_prefs WHERE owner = ?", (owner,))
                .fetchone()
            )
            if row is None:
                return dict(_hook("MEMORY_PREFS_DEFAULT", MEMORY_PREFS_DEFAULT))
            return {
                "enabled": bool(row["enabled"]),
                "learn": row["learn"],
                "external": row["external"],
                "use_mode": row["use_mode"],
                "budget_tokens": row["budget_tokens"],
                "learn_set": bool(row["learn_set"]),
                "offer_dismissed": bool(row["offer_dismissed"]),
                "revisit_asked_at": row["revisit_asked_at"],
                "relevant_budget_tokens": row["relevant_budget_tokens"],
                "search_tool": bool(row["search_tool"]),
                "chats_tool": bool(row["chats_tool"]),
                "write_policy": row["write_policy"],
                "tidy_at": row["tidy_at"],
            }

        return await self._run(go)

    async def put_memory_prefs(self, owner: str, **values: Any) -> dict[str, Any]:
        """Change the settings named; the others stay as they were."""
        unknown = set(values) - set(_hook("MEMORY_PREFS_DEFAULT", MEMORY_PREFS_DEFAULT))
        if unknown:
            raise ValueError(f"not memory settings: {sorted(unknown)}")

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR IGNORE INTO memory_prefs (owner) VALUES (?)", (owner,))
                if values:
                    columns = ", ".join(f"{k} = ?" for k in values)
                    params = [_encode(k, v) for k, v in values.items()]
                    db.execute(
                        f"UPDATE memory_prefs SET {columns} WHERE owner = ?", (*params, owner)
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)
        return await self.memory_prefs(owner)

    async def memory_model_choices(self, owner: str) -> dict[str, str]:
        """The person's choice per model id: `off`, `suggest` or `auto`."""

        def go() -> dict[str, str]:
            rows = (
                self._conn()
                .execute("SELECT model, mode FROM memory_model_choices WHERE owner = ?", (owner,))
                .fetchall()
            )
            return {r["model"]: r["mode"] for r in rows}

        return await self._run(go)

    async def put_memory_model_choice(self, owner: str, model: str, mode: str | None) -> None:
        """Set the person's choice for one model; None forgets it."""

        def go() -> None:
            db = self._conn()
            if mode is None:
                db.execute(
                    "DELETE FROM memory_model_choices WHERE owner = ? AND model = ?",
                    (owner, model),
                )
            else:
                db.execute(
                    "INSERT INTO memory_model_choices (owner, model, mode, set_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (owner, model) "
                    "DO UPDATE SET mode = excluded.mode, set_at = excluded.set_at",
                    (owner, model, mode, time.time()),
                )

        await self._run(go)

    async def memory_measurements(self) -> dict[str, dict[str, Any]]:
        """The install's own measurements, by model id: when, by whom, and the result."""

        def go() -> dict[str, dict[str, Any]]:
            rows = self._conn().execute("SELECT * FROM memory_measurements").fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                try:
                    result = json.loads(r["result"])
                except ValueError:
                    continue
                out[r["model"]] = {
                    "measuredAt": r["measured_at"],
                    "owner": r["owner"],
                    "result": result,
                }
            return out

        return await self._run(go)

    async def put_memory_measurement(
        self, model: str, owner: str | None, result: dict[str, Any]
    ) -> None:
        """Keep a measurement of a model, in place of any earlier one of the same id."""

        def go() -> None:
            self._conn().execute(
                "INSERT INTO memory_measurements (model, measured_at, owner, result) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (model) DO UPDATE SET "
                "measured_at = excluded.measured_at, owner = excluded.owner, "
                "result = excluded.result",
                (model, time.time(), owner, json.dumps(result)),
            )

        await self._run(go)

    async def set_memory_snapshot(
        self, chat_id: str, owner: str, snapshot: dict[str, Any] | None
    ) -> bool:
        """Keep what this chat was first sent (None drops it). False when the
        person has no such chat."""

        def go() -> bool:
            cursor = self._conn().execute(
                "UPDATE chats SET memory_snapshot = ? WHERE id = ? AND owner = ?",
                (json.dumps(snapshot) if snapshot is not None else None, chat_id, owner),
            )
            return cursor.rowcount == 1

        return await self._run(go)
