"""Memory suggestions, learning, note-document provenance, web checks and tidy passes."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Sequence
from typing import Any

from .memory import MemoryMixin
from .models import MemoryFull, MemoryNote, _tag_list, note_key, tag_key


class MemoryLearningMixin(MemoryMixin):
    """Memory suggestions, learning, provenance and tidy-pass methods on `Store`."""

    async def memory_learning(self, chat_id: str, owner: str) -> tuple[float | None, int] | None:
        """How far this chat's messages have been read for suggestions, and how many
        it has made: `(read_at, suggested)`. None when the person has no such chat."""

        def go() -> tuple[float | None, int] | None:
            row = (
                self._conn()
                .execute(
                    "SELECT memory_read_at, memory_suggested FROM chats WHERE id = ? AND owner = ?",
                    (chat_id, owner),
                )
                .fetchone()
            )
            return (row["memory_read_at"], int(row["memory_suggested"])) if row else None

        return await self._run(go)

    async def suggested_since(self, owner: str, since: float) -> int:
        """How many suggestions the person has been offered since `since`."""

        def go() -> int:
            row = (
                self._conn()
                .execute(
                    "SELECT COUNT(*) AS n FROM memory_events "
                    "WHERE owner = ? AND event IN ('suggest', 'learn') AND ts >= ?",
                    (owner, since),
                )
                .fetchone()
            )
            return int(row["n"])

        return await self._run(go)

    async def add_suggestions(
        self,
        owner: str,
        chat_id: str,
        notes: Sequence[MemoryNote],
        *,
        read_at: float,
        limit: int,
        per_chat: int | None = None,
        per_day: int | None = None,
        since: float = 0.0,
    ) -> list[MemoryNote]:
        """Offer these notes to the person, and mark the chat read up to `read_at`. A note
        with `auto` set is kept instead (MV3b: a model the person set to Keep automatically,
        its policy allowing it): active at once, with its model and policy, the listed tags it
        came with, and, when it names one, the note it replaces kept as its earlier version.
        This is the one store method every model's note goes through.

        In one step: a note whose words the person already has (kept or offered) is
        not offered twice, no more are offered than `limit` notes in all leaves room
        for, nor than `per_chat` this chat has left or `per_day` the person has left since
        `since` (counted here, so chats read at once cannot pass them together), and the
        chat counts what it offered. Returns what was offered."""

        def go() -> list[MemoryNote]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                if (
                    db.execute(
                        "SELECT 1 FROM chats WHERE id = ? AND owner = ?", (chat_id, owner)
                    ).fetchone()
                    is None
                ):
                    db.execute("COMMIT")
                    return []
                # The same words twice is one note within one place (MV7).
                held = {
                    (r["project_id"], note_key(r["text"]))
                    for r in db.execute(
                        "SELECT text, project_id FROM memory_notes WHERE owner = ? "
                        "AND status IN ('active', 'pending')",
                        (owner,),
                    )
                }
                total = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_notes WHERE owner = ?", (owner,)
                ).fetchone()["n"]
                latest = db.execute(
                    "SELECT MAX(created_at) AS at FROM memory_notes WHERE owner = ?", (owner,)
                ).fetchone()["at"]
                room = len(notes)
                if per_chat is not None:
                    made = db.execute(
                        "SELECT memory_suggested AS n FROM chats WHERE id = ?", (chat_id,)
                    ).fetchone()["n"]
                    room = min(room, per_chat - int(made))
                if per_day is not None:
                    today = db.execute(
                        "SELECT COUNT(*) AS n FROM memory_events "
                        "WHERE owner = ? AND event IN ('suggest', 'learn') AND ts >= ?",
                        (owner, since),
                    ).fetchone()["n"]
                    room = min(room, per_day - int(today))
                offered: list[MemoryNote] = []
                for note in notes:
                    key = note_key(note.text)
                    if (note.project_id, key) in held or total >= limit or len(offered) >= room:
                        continue
                    if latest is not None and note.created_at <= latest:
                        note.created_at = note.updated_at = latest + 1e-6
                    latest = note.created_at
                    auto = bool(note.auto)
                    db.execute(
                        "INSERT INTO memory_notes (id, owner, text, kind, status, pinned, source, "
                        "source_chat_id, source_message_id, quote, expires_at, revisit_at, "
                        "created_at, updated_at, replaces, proposed_tags, model, policy, auto, "
                        "valid_from, project_id) "
                        "VALUES (?, ?, ?, ?, ?, 0, 'suggested', ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                        "?, ?, ?, ?, ?)",
                        (
                            note.id,
                            owner,
                            note.text,
                            note.kind,
                            "active" if auto else "pending",
                            chat_id,
                            note.source_message_id,
                            note.quote,
                            note.expires_at,
                            note.revisit_at,
                            note.created_at,
                            note.updated_at,
                            None if auto else note.replaces,
                            None
                            if auto or not note.proposed_tags
                            else json.dumps(note.proposed_tags),
                            note.model,
                            note.policy,
                            int(auto),
                            note.created_at if auto else None,
                            note.project_id,
                        ),
                    )
                    # The words are in the note; the log says only that it was offered or kept.
                    self._event(
                        db, owner, note.id, "learn" if auto else "suggest", "model", None, None
                    )
                    if auto:
                        self._keep_learned(db, owner, note)
                    note.status = "active" if auto else "pending"
                    note.source, note.source_chat_id = "suggested", chat_id
                    held.add((note.project_id, key))
                    total += 1
                    offered.append(note)
                db.execute(
                    "UPDATE chats SET memory_read_at = MAX(COALESCE(memory_read_at, 0), ?), "
                    "memory_suggested = memory_suggested + ? WHERE id = ? AND owner = ?",
                    (read_at, len(offered), chat_id, owner),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return offered

        return await self._run(go)

    def _keep_learned(self, db: sqlite3.Connection, owner: str, note: MemoryNote) -> None:
        """What keeping a model's note adds beside its row: the tags it came with that are on
        the person's list, and the note it replaces kept as its earlier version (with its pin,
        body and tags, as a person's Keep new does)."""
        now = note.created_at
        listed = {
            r["key"] for r in db.execute("SELECT key FROM memory_tags WHERE owner = ?", (owner,))
        }
        self._link_tags(
            db, owner, note.id, [t for t in note.proposed_tags if tag_key(t) in listed], now
        )
        if not note.replaces:
            return
        old = db.execute(
            "SELECT pinned, body FROM memory_notes "
            "WHERE id = ? AND owner = ? AND status = 'active'",
            (note.replaces, owner),
        ).fetchone()
        if old is None or not self._supersede(db, owner, note.replaces, note.id, now, "model"):
            return
        db.execute(
            "UPDATE memory_notes SET pinned = ?, body = ? WHERE id = ?",
            (old["pinned"], old["body"], note.id),
        )
        carried = self._tags_of(db, owner, [note.replaces]).get(note.replaces, [])
        self._link_tags(db, owner, note.id, carried, now)

    async def learned_notes(self, owner: str, since: float) -> list[MemoryNote]:
        """Notes a model kept automatically since `since`, current ones, newest first."""

        def go() -> list[MemoryNote]:
            return self._notes(
                self._conn(),
                owner,
                " AND auto = 1 AND status = 'active' AND created_at >= ?",
                [since],
                with_body=False,
            )

        return await self._run(go)

    async def mark_learned_seen(self, owner: str, note_ids: Sequence[str]) -> int:
        """The person has seen these notes a model kept (call 12): from now on they go where
        the person's notes go."""

        def go() -> int:
            db = self._conn()
            now = time.time()
            return sum(
                db.execute(
                    "UPDATE memory_notes SET seen_at = ? "
                    "WHERE id = ? AND owner = ? AND auto = 1 AND seen_at IS NULL",
                    (now, one, owner),
                ).rowcount
                for one in note_ids
            )

        return await self._run(go)

    async def learned_since(self, owner: str, model: str | None, since: float) -> list[str]:
        """The ids of current notes `model` (any model when None) kept since `since`."""

        def go() -> list[str]:
            rows = (
                self._conn()
                .execute(
                    "SELECT id FROM memory_notes WHERE owner = ? AND auto = 1 "
                    "AND status = 'active' AND created_at >= ? AND (? IS NULL OR model = ?) "
                    "ORDER BY created_at DESC",
                    (owner, since, model, model),
                )
                .fetchall()
            )
            return [r["id"] for r in rows]

        return await self._run(go)

    async def undo_learned(
        self, owner: str, note_ids: Sequence[str]
    ) -> tuple[list[str], list[str]]:
        """Undo notes a model kept automatically: each goes, for real (as a delete), and the
        note it replaced is current again. Returns `(the ids that went, the ids made current
        again)`. A note no model kept, or not the person's, is left alone."""

        def go() -> tuple[list[str], list[str]]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                gone: list[str] = []
                back: list[str] = []
                titles: dict[str, str] = {}
                for one in note_ids:
                    row = db.execute(
                        "SELECT id, text FROM memory_notes "
                        "WHERE id = ? AND owner = ? AND auto = 1 AND status = 'active'",
                        (one, owner),
                    ).fetchone()
                    if row is None:
                        continue
                    for earlier in db.execute(
                        "SELECT id FROM memory_notes WHERE owner = ? AND superseded_by = ? "
                        "AND status = 'superseded'",
                        (owner, one),
                    ).fetchall():
                        db.execute(
                            "UPDATE memory_notes SET status = 'active', superseded_at = NULL, "
                            "superseded_by = NULL, updated_at = ? WHERE id = ?",
                            (time.time(), earlier["id"]),
                        )
                        self._event(db, owner, earlier["id"], "restore", "person", None, None)
                        back.append(earlier["id"])
                    titles[one] = row["text"]
                    db.execute("DELETE FROM memory_notes WHERE owner = ? AND id = ?", (owner, one))
                    self._event(db, owner, one, "undo", "person", None, None)
                    gone.append(one)
                if gone:
                    self._drop_from_chats(db, owner, set(gone) | set(back))
                    self._drop_from_answers(db, owner, titles=titles)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            if gone:
                self._scrub_notes(db)
            return gone, back

        return await self._run(go)

    async def keep_suggestion(
        self,
        owner: str,
        note_id: str,
        *,
        text: str | None = None,
        kind: str | None = None,
        replace: bool = False,
        tags: Sequence[str] | None = None,
    ) -> tuple[MemoryNote, str | None] | None:
        """Keep a suggestion as a note, with the person's own edits: `(the note, the id
        of the note it replaced, if any)`. With `replace`, the note it names becomes the
        kept one's earlier version (MV1: kept as history, never sent). `tags` are the ones
        the person kept (a tag not on their list is added to it: they chose it); None
        keeps those it came with that are on the list. None when the person has no such
        suggestion."""

        def go() -> tuple[MemoryNote, str | None] | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM memory_notes WHERE id = ? AND owner = ? AND status = 'pending'",
                    (note_id, owner),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return None
                now = time.time()
                words = text if text is not None else row["text"]
                db.execute(
                    "UPDATE memory_notes SET status = 'active', text = ?, kind = ?, "
                    "replaces = NULL, proposed_tags = NULL, valid_from = ?, updated_at = ? "
                    "WHERE id = ?",
                    (words, kind or row["kind"], now, now, note_id),
                )
                if tags is None:
                    listed = {
                        r["key"]
                        for r in db.execute("SELECT key FROM memory_tags WHERE owner = ?", (owner,))
                    }
                    kept_tags = [t for t in _tag_list(row["proposed_tags"]) if tag_key(t) in listed]
                else:
                    kept_tags = list(tags)
                self._link_tags(db, owner, note_id, kept_tags, now)
                self._event(
                    db,
                    owner,
                    note_id,
                    "keep",
                    "person",
                    row["text"] if words != row["text"] else None,
                    words if words != row["text"] else None,
                )
                replaced = None
                old = (
                    db.execute(
                        "SELECT pinned, body FROM memory_notes "
                        "WHERE id = ? AND owner = ? AND status = 'active'",
                        (row["replaces"], owner),
                    ).fetchone()
                    if replace and row["replaces"]
                    else None
                )
                if old is not None and self._supersede(
                    db, owner, row["replaces"], note_id, now, "person"
                ):
                    replaced = row["replaces"]
                    # The new version keeps what the person gave the old one: its pin, its
                    # body and its tags (MV1 section 4); only the title is the suggestion's.
                    db.execute(
                        "UPDATE memory_notes SET pinned = ?, body = ? WHERE id = ?",
                        (old["pinned"], old["body"], note_id),
                    )
                    carried = self._tags_of(db, owner, [replaced]).get(replaced, [])
                    held = self._tags_of(db, owner, [note_id]).get(note_id, [])
                    self._link_tags(db, owner, note_id, [*held, *carried], now)
                    self._carry_documents(db, owner, replaced, note_id)
                fresh = self._notes(db, owner, " AND id = ?", [note_id], with_body=True)[0]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return fresh, replaced

        return await self._run(go)

    async def dismiss_suggestion(self, owner: str, note_id: str, words: str) -> bool:
        """Turn a suggestion away: the note goes (its log keeps no words), and `words`,
        its stems, are kept so it is never offered again. At most 500 are kept, the
        newest. False when the person has no such suggestion."""

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                gone = db.execute(
                    "DELETE FROM memory_notes WHERE id = ? AND owner = ? AND status = 'pending'",
                    (note_id, owner),
                ).rowcount
                if gone:
                    self._event(db, owner, note_id, "dismiss", "person", None, None)
                    db.execute(
                        "INSERT INTO memory_dismissed (owner, words, at) VALUES (?, ?, ?)",
                        (owner, words, time.time()),
                    )
                    db.execute(
                        "DELETE FROM memory_dismissed WHERE owner = ? AND rowid NOT IN ("
                        "SELECT rowid FROM memory_dismissed WHERE owner = ? "
                        "ORDER BY at DESC LIMIT 500)",
                        (owner, owner),
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return bool(gone)

        return await self._run(go)

    async def expire_suggestions(self, owner: str, before: float) -> int:
        """Forget suggestions the person has left waiting since before `before`."""

        def go() -> int:
            cursor = self._conn().execute(
                "DELETE FROM memory_notes "
                "WHERE owner = ? AND status = 'pending' AND created_at < ?",
                (owner, before),
            )
            return int(cursor.rowcount)

        return await self._run(go)

    async def dismissed_words(self, owner: str) -> list[str]:
        def go() -> list[str]:
            rows = self._conn().execute(
                "SELECT words FROM memory_dismissed WHERE owner = ? ORDER BY at DESC", (owner,)
            )
            return [r["words"] for r in rows]

        return await self._run(go)

    async def note_documents(
        self, owner: str, note_ids: Sequence[str] | None = None, *, current: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        """The documents each note rests on, as they were when linked: every note of the
        person's that has any when `note_ids` is None; with `current`, only current notes'."""

        def go() -> dict[str, list[dict[str, Any]]]:
            db = self._conn()
            where, params = " WHERE owner = ?", [owner]
            if current:
                where += (
                    " AND note_id IN (SELECT id FROM memory_notes WHERE owner = ? "
                    "AND status = 'active')"
                )
                params.append(owner)
            if note_ids is not None:
                wanted = list(dict.fromkeys(note_ids))
                if not wanted:
                    return {}
                where += f" AND note_id IN ({', '.join('?' for _ in wanted)})"
                params += wanted
            found: dict[str, list[dict[str, Any]]] = {}
            for r in db.execute(
                f"SELECT * FROM memory_note_documents{where} ORDER BY linked_at, doc_id", params
            ):
                try:
                    place = json.loads(r["place"])
                except ValueError:
                    place = []
                found.setdefault(r["note_id"], []).append(
                    {
                        "doc_id": r["doc_id"],
                        "scope": r["scope"],
                        "source": r["source"],
                        "name": r["name"],
                        "sha256": r["sha256"],
                        "place": place if isinstance(place, list) else [],
                        "how": r["how"],
                        "linked_at": r["linked_at"],
                        "snoozed_until": r["snoozed_until"],
                        "snoozed_sha": r["snoozed_sha"],
                    }
                )
            return found

        return await self._run(go)

    async def link_note_documents(
        self, owner: str, note_id: str, links: Sequence[dict[str, Any]], how: str, limit: int
    ) -> int:
        """Name documents a current note of the person's rests on, each as it is now
        (`doc_id`, `scope`, `source`, `name`, `sha256`, `place`), at most `limit` a note; a
        document it already names is linked again as it is now. How many it names now; -1
        when it is not theirs or not current."""

        def go() -> int:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT 1 FROM memory_notes WHERE id = ? AND owner = ? AND status = 'active'",
                    (note_id, owner),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return -1
                now = time.time()
                for link in links:
                    held = db.execute(
                        "SELECT COUNT(*) AS n FROM memory_note_documents WHERE note_id = ? "
                        "AND doc_id != ?",
                        (note_id, link["doc_id"]),
                    ).fetchone()["n"]
                    if int(held) >= limit:
                        break
                    db.execute(
                        "INSERT INTO memory_note_documents (owner, note_id, doc_id, "
                        "scope, source, name, sha256, place, how, linked_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (note_id, doc_id) DO UPDATE SET scope = excluded.scope, "
                        "source = excluded.source, name = excluded.name, "
                        "sha256 = excluded.sha256, snoozed_until = NULL, snoozed_sha = NULL",
                        (
                            owner,
                            note_id,
                            link["doc_id"],
                            link["scope"],
                            link["source"],
                            link["name"],
                            link["sha256"],
                            json.dumps(link.get("place") or []),
                            how,
                            now,
                        ),
                    )
                count = db.execute(
                    "SELECT COUNT(*) AS n FROM memory_note_documents WHERE note_id = ?",
                    (note_id,),
                ).fetchone()["n"]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return int(count)

        return await self._run(go)

    async def unlink_note_document(self, owner: str, note_id: str, doc_id: str) -> bool:
        def go() -> bool:
            db = self._conn()
            return bool(
                db.execute(
                    "DELETE FROM memory_note_documents WHERE owner = ? AND note_id = ? "
                    "AND doc_id = ?",
                    (owner, note_id, doc_id),
                ).rowcount
            )

        return await self._run(go)

    async def settle_note_documents(
        self, owner: str, note_id: str, moved: dict[str, dict[str, Any] | None]
    ) -> None:
        """The person said a note is still true of its documents as they are now: each link
        in `moved` (by the doc id it holds) moves to the document it names, or goes when that
        is None (the document was removed), with a line in the note's history."""

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                for old_id, now_doc in moved.items():
                    row = db.execute(
                        "SELECT name FROM memory_note_documents WHERE owner = ? AND note_id = ? "
                        "AND doc_id = ?",
                        (owner, note_id, old_id),
                    ).fetchone()
                    if row is None:
                        continue
                    if now_doc is None:
                        db.execute(
                            "DELETE FROM memory_note_documents WHERE owner = ? AND note_id = ? "
                            "AND doc_id = ?",
                            (owner, note_id, old_id),
                        )
                        self._event(
                            db,
                            owner,
                            note_id,
                            "unlink",
                            "person",
                            f"'{row['name']}' was removed; you said this is still true.",
                            None,
                        )
                        continue
                    if (
                        now_doc["doc_id"] != old_id
                        and db.execute(
                            "SELECT 1 FROM memory_note_documents WHERE note_id = ? AND doc_id = ?",
                            (note_id, now_doc["doc_id"]),
                        ).fetchone()
                    ):
                        # The new version is linked already, as it is now: one link is enough.
                        db.execute(
                            "DELETE FROM memory_note_documents WHERE owner = ? AND note_id = ? "
                            "AND doc_id = ?",
                            (owner, note_id, old_id),
                        )
                        continue
                    db.execute(
                        "UPDATE memory_note_documents SET doc_id = ?, scope = ?, source = ?, "
                        "name = ?, sha256 = ?, place = '[]', snoozed_until = NULL, "
                        "snoozed_sha = NULL "
                        "WHERE owner = ? AND note_id = ? AND doc_id = ?",
                        (
                            now_doc["doc_id"],
                            now_doc["scope"],
                            now_doc["source"],
                            now_doc["name"],
                            now_doc["sha256"],
                            owner,
                            note_id,
                            old_id,
                        ),
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)

    async def snooze_note_documents(
        self, owner: str, note_id: str, seen: dict[str, str], until: float
    ) -> int:
        """Put these links off until `until`, each while its document stays as it is now:
        `seen` maps the doc id a link holds to the `sha256` of the document now ('' when it
        was removed), so a second change asks again at once."""

        def go() -> int:
            db = self._conn()
            done = 0
            for doc_id, sha in seen.items():
                done += db.execute(
                    "UPDATE memory_note_documents SET snoozed_until = ?, snoozed_sha = ? "
                    "WHERE owner = ? AND note_id = ? AND doc_id = ?",
                    (until, sha, owner, note_id, doc_id),
                ).rowcount
            return done

        return await self._run(go)

    async def check_web_hash(
        self, owner: str, note_id: str, link: dict[str, Any], sha256: str
    ) -> bool:
        """Keep only Workbench's last check of this version of this page, never its words.
        Web links do not snooze: their existing snoozed_sha slot holds the checked hash.
        Relinking the page clears it, as it clears a document's snooze."""
        return await self._run(
            lambda: bool(
                self._conn()
                .execute(
                    "UPDATE memory_note_documents SET snoozed_sha = ? "
                    "WHERE owner = ? AND note_id = ? AND doc_id = ? AND scope = 'web' "
                    "AND source = ? AND sha256 = ?",
                    (sha256, owner, note_id, link["doc_id"], link["source"], link["sha256"]),
                )
                .rowcount
            )
        )

    async def accept_web_hash(self, owner: str, note_id: str, doc_id: str, sha256: str) -> bool:
        """The person's Still true: accept the explicitly checked page's hash, never its words."""
        return await self._run(
            lambda: bool(
                self._conn()
                .execute(
                    "UPDATE memory_note_documents SET sha256 = snoozed_sha, "
                    "linked_at = ?, snoozed_sha = NULL "
                    "WHERE owner = ? AND note_id = ? AND doc_id = ? AND scope = 'web' "
                    "AND snoozed_sha = ?",
                    (time.time(), owner, note_id, doc_id, sha256),
                )
                .rowcount
            )
        )

    async def tidy_rows(self, owner: str) -> list[dict[str, Any]]:
        """Every proposal of the tidy pass the person has, answered or not, oldest first."""

        def go() -> list[dict[str, Any]]:
            rows = (
                self._conn()
                .execute(
                    "SELECT * FROM memory_tidy WHERE owner = ? ORDER BY created_at, id", (owner,)
                )
                .fetchall()
            )
            return [
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "note_ids": json.loads(r["pair"]),
                    "created_at": r["created_at"],
                    "settled": r["settled"],
                    "settled_at": r["settled_at"],
                }
                for r in rows
            ]

        return await self._run(go)

    async def add_tidy(self, owner: str, kind: str, note_ids: Sequence[str]) -> bool:
        """Propose this, unless the same was proposed before (answered or not)."""
        pair = json.dumps(sorted(note_ids))

        def go() -> bool:
            return bool(
                self._conn()
                .execute(
                    "INSERT OR IGNORE INTO memory_tidy (id, owner, kind, pair, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (secrets.token_hex(8), owner, kind, pair, time.time()),
                )
                .rowcount
            )

        return await self._run(go)

    async def settle_tidy(self, owner: str, tidy_id: str, settled: str) -> bool:
        def go() -> bool:
            return bool(
                self._conn()
                .execute(
                    "UPDATE memory_tidy SET settled = ?, settled_at = ? "
                    "WHERE owner = ? AND id = ? AND settled IS NULL",
                    (settled, time.time(), owner, tidy_id),
                )
                .rowcount
            )

        return await self._run(go)

    async def drop_tidy(self, owner: str, tidy_ids: Sequence[str]) -> None:
        def go() -> None:
            db = self._conn()
            for one in tidy_ids:
                db.execute("DELETE FROM memory_tidy WHERE owner = ? AND id = ?", (owner, one))

        await self._run(go)

    async def merge_memory_notes(
        self, owner: str, keep_id: str, other_id: str
    ) -> MemoryNote | None:
        """Two current notes said the same thing and the person kept `keep_id`: the other
        becomes the earliest of its versions (so a history stays one line, and deleting the
        kept note takes it too), never sent again. The kept note gains the other's tags and
        documents, its pin, and its body when it had none. None when either is not a
        current note of theirs."""

        def go() -> MemoryNote | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = {
                    r["id"]: r
                    for r in db.execute(
                        "SELECT id, text, pinned, body FROM memory_notes WHERE owner = ? "
                        "AND status = 'active' AND id IN (?, ?)",
                        (owner, keep_id, other_id),
                    )
                }
                if keep_id == other_id or set(rows) != {keep_id, other_id}:
                    db.execute("COMMIT")
                    return None
                keep, other = rows[keep_id], rows[other_id]
                now = time.time()
                # The kept note's earliest version: the other goes below it.
                tail, seen = keep_id, {keep_id}
                while True:
                    earlier = db.execute(
                        "SELECT id FROM memory_notes WHERE owner = ? AND superseded_by = ?",
                        (owner, tail),
                    ).fetchone()
                    if earlier is None or earlier["id"] in seen:
                        break
                    tail = earlier["id"]
                    seen.add(tail)
                tags = [
                    *self._tags_of(db, owner, [keep_id]).get(keep_id, []),
                    *self._tags_of(db, owner, [other_id]).get(other_id, []),
                ]
                self._link_tags(db, owner, keep_id, list(dict.fromkeys(tags)), now)
                self._carry_documents(db, owner, other_id, keep_id)
                db.execute(
                    "UPDATE memory_notes SET pinned = ?, body = ?, updated_at = ? WHERE id = ?",
                    (
                        1 if keep["pinned"] or other["pinned"] else 0,
                        keep["body"] or other["body"] or "",
                        now,
                        keep_id,
                    ),
                )
                db.execute(
                    "UPDATE memory_notes SET status = 'superseded', superseded_at = ?, "
                    "superseded_by = ?, updated_at = ? WHERE id = ? AND owner = ?",
                    (now, tail, now, other_id, owner),
                )
                self._event(db, owner, other_id, "merge", "person", None, None)
                self._event(db, owner, keep_id, "merge", "person", None, None)
                self._drop_from_chats(db, owner, {other_id})
                fresh = self._notes(db, owner, " AND id = ?", [keep_id], with_body=True)[0]
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return fresh

        return await self._run(go)

    async def set_revisit(self, owner: str, note_id: str, revisit_at: str | None) -> bool:
        """When a project is next asked about ("Still true?"). False when it is not theirs."""

        def go() -> bool:
            cursor = self._conn().execute(
                "UPDATE memory_notes SET revisit_at = ? WHERE id = ? AND owner = ?",
                (revisit_at, note_id, owner),
            )
            return cursor.rowcount == 1

        return await self._run(go)

    async def note_merge_history(self, owner: str, note_id: str) -> list[str]:
        return await self._run(
            lambda: [
                r[0]
                for r in self._conn().execute(
                    "SELECT old_text FROM memory_events WHERE owner = ? AND note_id = ? "
                    "AND event = 'merge' AND old_text LIKE 'merged as %' ORDER BY ts",
                    (owner, note_id),
                )
            ]
        )

    async def add_model_tidy(
        self,
        owner: str,
        ids: Sequence[str],
        model: str,
        merged: dict[str, str],
        *,
        inputs: dict[str, str] | None = None,
    ) -> bool:
        """A model's wording is a waiting duplicate proposal, never a note."""

        def go() -> bool:
            fingerprints = inputs
            if fingerprints is None:
                held = self._notes(
                    self._conn(), owner, " AND id IN (?, ?)", list(ids), with_body=True
                )
                fingerprints = {note.id: self.tidy_fingerprint(note) for note in held}
            return bool(
                self._conn()
                .execute(
                    "INSERT OR IGNORE INTO memory_tidy "
                    "(id, owner, kind, pair, created_at, model, merged) "
                    "SELECT ?, ?, 'duplicate', ?, ?, ?, ? WHERE "
                    "(SELECT COUNT(*) FROM memory_tidy WHERE owner = ? AND settled IS NULL) < 20",
                    (
                        secrets.token_hex(8),
                        owner,
                        json.dumps(sorted(ids)),
                        time.time(),
                        model,
                        json.dumps({**merged, "inputs": fingerprints}),
                        owner,
                    ),
                )
                .rowcount
            )

        return await self._run(go)

    @staticmethod
    def tidy_fingerprint(note: MemoryNote) -> str:
        content = json.dumps([note.text, note.body or "", note.kind, note.project_id])
        return hashlib.sha256(content.encode()).hexdigest()

    async def model_tidy_wording(self, owner: str) -> dict[str, dict[str, Any]]:
        return await self._run(
            lambda: {
                r["id"]: {"model": r["model"], "merged": json.loads(r["merged"])}
                for r in self._conn().execute(
                    "SELECT id, model, merged FROM memory_tidy "
                    "WHERE owner = ? AND model IS NOT NULL",
                    (owner,),
                )
            }
        )

    async def keep_model_merge(
        self, owner: str, tidy_id: str, new: MemoryNote, limit: int
    ) -> MemoryNote | None:
        """The person's Keep: new wording supersedes both notes in one transaction."""

        def go() -> MemoryNote | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                proposal = db.execute(
                    "SELECT * FROM memory_tidy WHERE owner = ? AND id = ? "
                    "AND settled IS NULL AND model IS NOT NULL",
                    (owner, tidy_id),
                ).fetchone()
                if proposal is None:
                    db.execute("COMMIT")
                    return None
                ids = json.loads(proposal["pair"])
                notes = self._notes(
                    db, owner, " AND id IN (?, ?) AND status = 'active'", ids, with_body=True
                )
                if (
                    len(notes) != 2
                    or notes[0].project_id != notes[1].project_id
                    or notes[0].kind != notes[1].kind
                    or any(
                        json.loads(proposal["merged"]).get("inputs", {}).get(n.id)
                        != self.tidy_fingerprint(n)
                        for n in notes
                    )
                ):
                    db.execute("COMMIT")
                    return None
                count = db.execute(
                    "SELECT COUNT(*) FROM memory_notes WHERE owner = ?", (owner,)
                ).fetchone()[0]
                if count >= limit:
                    raise MemoryFull(limit)
                new.project_id = notes[0].project_id
                new.kind = notes[0].kind
                new.pinned = any(n.pinned for n in notes)
                self._insert_note(db, new)
                self._link_tags(
                    db,
                    owner,
                    new.id,
                    list(dict.fromkeys(t for n in notes for t in n.tags)),
                    new.created_at,
                )
                tail, seen = notes[0].id, {notes[0].id}
                while True:
                    previous = db.execute(
                        "SELECT id FROM memory_notes WHERE owner = ? AND superseded_by = ?",
                        (owner, tail),
                    ).fetchone()
                    if previous is None or previous["id"] in seen:
                        break
                    tail = previous["id"]
                    seen.add(tail)
                for i, note in enumerate(notes):
                    self._supersede(
                        db, owner, note.id, new.id if i == 0 else tail, new.created_at, "person"
                    )
                    self._carry_documents(db, owner, note.id, new.id)
                self._event(
                    db,
                    owner,
                    new.id,
                    "merge",
                    "person",
                    f"merged as {proposal['model']} proposed; you kept it",
                    None,
                )
                db.execute(
                    "UPDATE memory_tidy SET settled = 'merged', settled_at = ? WHERE id = ?",
                    (new.created_at, tidy_id),
                )
                db.execute("COMMIT")
                return new
            except BaseException:
                db.execute("ROLLBACK")
                raise

        return await self._run(go)
