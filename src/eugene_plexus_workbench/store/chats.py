"""Chats, message trees, answer versions, branch deletion, past chats and summaries."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import unicodedata
from collections.abc import Sequence
from typing import Any

from .. import branch_store
from ..agui_store import allow_chat_write
from ..interaction_store import InteractionError, InteractionStore
from .models import (
    _CHAT_FIELDS,
    _HIDDEN,
    _MESSAGE_FIELDS,
    CHATS_SERVER,
    FORGOTTEN_CHAT,
    AttachmentGone,
    Chat,
    Message,
    SummaryRow,
    _chat,
    _encode,
    _hook,
    _message,
    _snapshot,
    _summary,
    interrupt_tools,
    path,
)
from .purge import PurgeMixin, _all_copies, _purge_rows, _rewrite


def _drop_chat_from_answers(db: sqlite3.Connection, owner: str, chat_id: str) -> None:
    """Take a deleted chat out of what the person's other answers kept of it (MV2): a turn's
    record of the past-chat excerpts it was sent loses that chat's (counted `forgotten`), and
    a kept `search_chats` result that quoted it is replaced, so neither the page nor a later
    request carries a deleted chat's words."""
    rows = db.execute(
        "SELECT m.id, m.memory_used, m.tool_rounds FROM messages AS m "
        "JOIN chats AS c ON c.id = m.chat_id WHERE c.owner = ? AND m.chat_id != ? "
        "AND m.role = 'assistant' AND (m.memory_used LIKE ? OR m.tool_rounds LIKE ?)",
        (owner, chat_id, '%"pastChats"%', f'%"{CHATS_SERVER}"%'),
    ).fetchall()
    for row in rows:
        changes: dict[str, str] = {}
        used = _snapshot(row["memory_used"])
        past = used.get("pastChats") if used is not None else None
        if used is not None and isinstance(past, dict):
            listed = [e for e in past.get("exchanges") or [] if isinstance(e, dict)]
            kept = [e for e in listed if e.get("chatId") != chat_id]
            if len(kept) != len(listed):
                past["exchanges"] = kept
                past["forgotten"] = int(past.get("forgotten") or 0) + len(listed) - len(kept)
                changes["memory_used"] = json.dumps(used)
        try:
            rounds = json.loads(row["tool_rounds"] or "[]")
        except ValueError:
            rounds = []
        touched = False
        for turn in rounds if isinstance(rounds, list) else []:
            for call in turn.get("calls") or [] if isinstance(turn, dict) else []:
                if not isinstance(call, dict) or call.get("serverId") != CHATS_SERVER:
                    continue
                if chat_id in (call.get("chats") or []):
                    call["result"] = FORGOTTEN_CHAT
                    call["content"] = []
                    call["chats"] = [c for c in call.get("chats") or [] if c != chat_id]
                    touched = True
        if touched:
            changes["tool_rounds"] = json.dumps(rounds)
        if changes:
            columns = ", ".join(f"{k} = ?" for k in changes)
            db.execute(
                f"UPDATE messages SET {columns} WHERE id = ?", (*changes.values(), row["id"])
            )


def _choose(db: sqlite3.Connection, chat_id: str, message_id: str) -> bool:
    """Put `message_id` on the path: it, and each message before it on its
    own branch, becomes the chosen version in its group. A group already
    right is left alone, so the usual case is one statement."""
    rows = db.execute(
        "SELECT id, parent_id, chosen FROM messages WHERE chat_id = ?", (chat_id,)
    ).fetchall()
    parent = {r["id"]: r["parent_id"] for r in rows}
    if message_id not in parent:
        return False
    chosen = {r["id"] for r in rows if r["chosen"]}
    count: dict[str | None, int] = {}
    for r in rows:
        if r["chosen"]:
            count[r["parent_id"]] = count.get(r["parent_id"], 0) + 1
    node: str | None = message_id
    seen: set[str] = set()
    while node is not None and node in parent and node not in seen:
        seen.add(node)
        above = parent[node]
        if node not in chosen or count.get(above) != 1:
            db.execute(
                "UPDATE messages SET chosen = (id = ?) WHERE chat_id = ? AND parent_id IS ?",
                (node, chat_id, above),
            )
        node = above
    db.execute("UPDATE interaction_cursors SET value=value+1 WHERE chat_id=?", (chat_id,))
    InteractionStore.sweep_in_transaction(db, chat_id)
    return True


class ChatsMixin(PurgeMixin):
    """Chat, branch, message, past-chat and summary methods on `Store`."""

    async def create_chat(self, chat: Chat) -> None:
        def go() -> None:
            self._conn().execute(
                "INSERT INTO chats (id, owner, title, model, settings, search, created_at, "
                "updated_at, project_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    chat.id,
                    chat.owner,
                    chat.title,
                    chat.model,
                    json.dumps(chat.settings),
                    int(chat.search),
                    chat.created_at,
                    chat.updated_at,
                    chat.project_id,
                ),
            )

        await self._run(go)

    async def chat(self, chat_id: str) -> Chat | None:
        """A chat, or None: none such, or its person was removed (row 7)."""

        def go() -> Chat | None:
            r = (
                self._conn()
                .execute(f"SELECT * FROM chats WHERE id = ? AND owner NOT IN {_HIDDEN}", (chat_id,))
                .fetchone()
            )
            return _chat(r) if r is not None else None

        return await self._run(go)

    async def chats(self, owner: str) -> list[Chat]:
        def go() -> list[Chat]:
            rows = self._conn().execute(
                f"SELECT * FROM chats WHERE owner = ? AND owner NOT IN {_HIDDEN} "
                "ORDER BY updated_at DESC",
                (owner,),
            )
            return [_chat(r) for r in rows]

        return await self._run(go)

    async def update_chat(self, chat_id: str, **values: Any) -> None:
        unknown = set(values) - _CHAT_FIELDS
        if unknown:
            raise ValueError(f"not chat fields: {sorted(unknown)}")
        if not values:
            return

        def go() -> None:
            columns = ", ".join(f"{k} = ?" for k in values)
            params = [_encode(k, v) for k, v in values.items()]
            self._conn().execute(f"UPDATE chats SET {columns} WHERE id = ?", (*params, chat_id))

        await self._run(go)

    async def delete_chat(self, chat_id: str) -> branch_store.RemovedRecalls:
        """Delete a chat and everything of it, and (MV2) every copy of its exchanges the
        person's other answers kept, in one transaction: a turn's record of the excerpts it
        was sent (`memory_used.pastChats`) and a kept `search_chats` result that quoted it.
        Its exchanges in the person's index go first, by the route (`exchanges_index`)."""

        now = time.time()
        removed = branch_store.RemovedRecalls()

        def recall_payload() -> dict[str, Any] | None:
            db = self._conn()
            chat = db.execute("SELECT owner FROM chats WHERE id=?", (chat_id,)).fetchone()
            if chat is None:
                return None
            messages = [r for r in branch_store.rows(db, "messages") if r["chat_id"] == chat_id]
            for archive in branch_store.rows(db, "deleted_branches"):
                if archive["chat_id"] == chat_id:
                    messages += branch_store.flatten(json.loads(archive["payload"]))["tables"][
                        "messages"
                    ]
            return {
                "owner": chat["owner"],
                "chat": chat_id,
                "ids": [m["id"] for m in messages],
                "tables": {"messages": messages},
            }

        payload = await self._run(recall_payload)
        if payload is not None:
            await self.purge_copies(
                payload["owner"], branch=payload, removed=removed, recalls_only=True
            )
        await self.expire_chat_branches(chat_id, now=now)
        for archive in await self.deleted_branches(chat_id):
            result = await self.purge_branch(archive["id"], now=now, queue_forget=True)
            if result is not None:
                removed.keys.update(result.keys)

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN")
            try:
                recalls = branch_store.legacy_recalls(db, payload) if payload is not None else []
                if payload is not None:
                    branch_store.remove_legacy_recalls(db, payload)
                found = db.execute("SELECT owner FROM chats WHERE id = ?", (chat_id,)).fetchone()
                if found is not None:
                    _drop_chat_from_answers(db, found["owner"], chat_id)
                db.execute(
                    "DELETE FROM artifact_revisions WHERE artifact_id IN "
                    "(SELECT id FROM artifacts WHERE chat_id = ?)",
                    (chat_id,),
                )
                db.execute("DELETE FROM artifacts WHERE chat_id = ?", (chat_id,))
                # Row 26: a summary is a copy of the chat's words, and goes with it.
                db.execute("DELETE FROM chat_summaries WHERE chat_id = ?", (chat_id,))
                db.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
                db.execute("DELETE FROM files WHERE chat_id = ?", (chat_id,))
                # Suggestions waiting from it go with it (their quotes are its words); notes
                # kept from it stay, as the delete dialog says.
                db.execute(
                    "DELETE FROM memory_notes WHERE source_chat_id = ? AND status = 'pending'",
                    (chat_id,),
                )
                # MV5: what was sent to the person's memory server is to be forgotten there;
                # what was waiting to be sent is not sent.
                db.execute(
                    "DELETE FROM memory_server_sent WHERE chat_id = ? AND state = 'send'",
                    (chat_id,),
                )
                # Its day to be forgotten in starts now, not when it was sent.
                now = time.time()
                db.execute(
                    "UPDATE memory_server_sent SET state = 'forget', attempts = 0, next_at = ?, "
                    "created_at = ? WHERE chat_id = ? AND state = 'sent'",
                    (now, now, chat_id),
                )
                db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
                db.execute("COMMIT")
                removed.add(recalls)
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)
        if payload is not None:
            await self._run(lambda: _hook("_rewrite", _rewrite)(self._conn()))
        return removed

    async def branch_payload(self, chat_id: str, message_id: str) -> dict[str, Any]:
        return await self._run(lambda: branch_store.capture(self._conn(), chat_id, message_id))

    async def branch_summary(self, chat_id: str, message_id: str) -> dict[str, Any]:
        payload = await self.branch_payload(chat_id, message_id)
        summary = branch_store.summary(
            await self._run(lambda: branch_store.resolve(self._conn(), payload))
        )
        summary["token"] = branch_store.fingerprint(payload)
        summary["legacyRecalls"] = bool(
            await self._run(lambda: self._branch_legacy_recalls(payload, overlapping=False))
        )
        return summary

    async def prepare_branch(
        self, chat_id: str, message_id: str, index: dict[str, Any], *, now: float
    ) -> None:
        def go() -> None:
            db = self._conn()
            payload = branch_store.capture(db, chat_id, message_id)
            payload["index"] = index
            db.execute(
                "INSERT INTO deleted_branches "
                "(id,chat_id,owner,deleted_at,delete_at,state,payload) "
                "VALUES (?,?,?,?,?,'preparing',?)",
                (
                    message_id,
                    chat_id,
                    payload["owner"],
                    now,
                    now + 30 * branch_store.DAY,
                    json.dumps(payload),
                ),
            )

        await self._run(go)

    async def cancel_branch_preparation(self, message_id: str) -> None:
        await self._run(
            lambda: self._conn().execute(
                "DELETE FROM deleted_branches WHERE id=? AND state='preparing'", (message_id,)
            )
        )

    async def branch_forgets_owed(self, owner: str) -> list[dict[str, Any]]:
        return [
            r
            for archive in await self.deleted_branches()
            if archive["owner"] == owner
            for r in json.loads(archive["payload"])["tables"].get("memory_server_sent", [])
            if r["state"] != "send"
        ]

    async def deleted_branches(self, chat_id: str | None = None) -> list[dict[str, Any]]:
        def go() -> list[dict[str, Any]]:
            return [
                r
                for r in branch_store.rows(self._conn(), "deleted_branches")
                if chat_id is None or r["chat_id"] == chat_id
            ]

        return await self._run(go)

    async def delete_branch(
        self,
        chat_id: str,
        message_id: str,
        *,
        now: float | None = None,
        index: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hide a branch transactionally in this store, keeping its exact rows for Undo."""
        now = time.time() if now is None else now

        def go() -> dict[str, Any]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                payload = branch_store.capture(db, chat_id, message_id)
                payload["index"] = index or {}
                root = next(r for r in payload["tables"]["messages"] if r["id"] == message_id)
                siblings = [
                    r
                    for r in branch_store.rows(db, "messages")
                    if r["chat_id"] == chat_id and r["parent_id"] == root["parent_id"]
                ]
                before = [r for r in siblings if r["seq"] < root["seq"]]
                after = [r for r in siblings if r["seq"] > root["seq"]]
                replacement = (
                    max(before, key=lambda r: r["seq"])
                    if before
                    else (min(after, key=lambda r: r["seq"]) if after else None)
                )
                branch_store.purge_rows(db, payload, hiding=True)
                if root["chosen"] and replacement:
                    _choose(db, chat_id, replacement["id"])
                db.execute(
                    "INSERT INTO deleted_branches (id,chat_id,owner,deleted_at,delete_at,payload) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                    "state='hidden',payload=excluded.payload,problem=NULL",
                    (
                        message_id,
                        chat_id,
                        payload["owner"],
                        now,
                        now + 30 * branch_store.DAY,
                        json.dumps(payload),
                    ),
                )
                db.execute("UPDATE chats SET updated_at=? WHERE id=?", (now, chat_id))
                db.execute("COMMIT")
                self._branch_forget.append((message_id, payload["owner"], chat_id, now))
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return {"id": message_id, "deleteAt": now + 30 * branch_store.DAY}

        return await self._run(go)

    async def undo_branch(self, chat_id: str, message_id: str, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM deleted_branches WHERE id=? AND chat_id=? "
                    "AND ((state='hidden' AND delete_at>?) OR state='restoring')",
                    (message_id, chat_id, now),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return False
                if not db.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone():
                    db.execute("COMMIT")
                    return False
                allow_chat_write(db, chat_id)
                if db.execute(
                    "SELECT 1 FROM messages WHERE chat_id=? AND status='running'", (chat_id,)
                ).fetchone():
                    raise InteractionError("Wait for the answer, or stop it.")
                payload = json.loads(row["payload"])
                root = next(r for r in payload["tables"]["messages"] if r["id"] == message_id)
                if (
                    root["parent_id"] is not None
                    and not db.execute(
                        "SELECT 1 FROM messages WHERE id=? AND chat_id=?",
                        (root["parent_id"], chat_id),
                    ).fetchone()
                ):
                    raise InteractionError("Restore the deleted version before this one first.")
                db.execute("DELETE FROM deleted_branches WHERE id=?", (message_id,))
                db.execute(
                    "UPDATE messages SET chosen=0 WHERE chat_id=? AND parent_id IS ?",
                    (chat_id, root["parent_id"]),
                )
                payload["tables"]["files"] = payload.get("shared_files", payload["tables"]["files"])
                branch_store.restore_rows(db, payload["tables"])
                branch_store.restore_projections(db, payload)
                for mid, chosen in payload["chosen"].items():
                    db.execute(
                        "UPDATE messages SET chosen=? WHERE id=? AND chat_id=?",
                        (chosen, mid, chat_id),
                    )
                db.execute("UPDATE chats SET updated_at=? WHERE id=?", (now, chat_id))
                db.execute("COMMIT")
                self._branch_forget = [r for r in self._branch_forget if r[0] != message_id]
                return True
            except BaseException:
                db.execute("ROLLBACK")
                raise

        return await self._run(go)

    async def put_branch(self, message_id: str, **values: Any) -> None:
        if set(values) - {"state", "payload", "problem", "steps"}:
            raise ValueError("not branch deletion fields")
        await self._run(
            lambda: self._conn().execute(
                f"UPDATE deleted_branches SET {', '.join(f'{k}=?' for k in values)} WHERE id=?",
                (*values.values(), message_id),
            )
        )

    async def expire_chat_branches(self, chat_id: str, *, now: float) -> None:
        def go() -> None:
            db = self._conn()
            db.execute(
                "UPDATE deleted_branches SET delete_at=?,state='purging' WHERE chat_id=?",
                (now, chat_id),
            )

        await self._run(go)

    def _branch_legacy_recalls(
        self, payload: dict[str, Any], *, overlapping: bool = True
    ) -> list[dict[str, str]]:
        found = branch_store.legacy_recalls(self._conn(), payload, overlapping=overlapping)
        for copy_path in _all_copies(self._path):
            copy = sqlite3.connect(f"{copy_path.as_uri()}?mode=ro", uri=True)
            try:
                found.extend(branch_store.legacy_recalls(copy, payload, overlapping=overlapping))
            finally:
                copy.close()
        return sorted(
            {tuple(r.items()): r for r in found}.values(),
            key=lambda r: (r["id"], r["signature"]),
        )

    async def branch_legacy_recalls(
        self, message_id: str, *, deleting_chat: bool = False
    ) -> list[dict[str, str]]:
        def go() -> list[dict[str, str]]:
            row = (
                self._conn()
                .execute("SELECT payload FROM deleted_branches WHERE id=?", (message_id,))
                .fetchone()
            )
            if row is None:
                return []
            payload = branch_store.resolve(self._conn(), json.loads(row[0]))
            payload["deleting_chat"] = deleting_chat
            return self._branch_legacy_recalls(payload)

        return await self._run(go)

    async def remove_answer_recall(
        self, chat_id: str, message_id: str, recall: dict[str, Any]
    ) -> bool:
        """Remove the exact recall reviewed by the owner, without trusting a stale list index."""

        def go() -> bool:
            db = self._conn()
            row = db.execute(
                "SELECT memory_used FROM messages WHERE id=? AND chat_id=?", (message_id, chat_id)
            ).fetchone()
            used = json.loads(row[0] or "null") if row else None
            server = (used or {}).get("memoryServer") or {}
            memories = server.get("memories") or []
            if recall not in memories:
                return False
            for copy_path in _all_copies(self._path):
                copy = sqlite3.connect(copy_path, isolation_level=None)
                try:
                    copy.execute("PRAGMA secure_delete=ON")
                    if branch_store.remove_recall(copy, chat_id, message_id, recall):
                        _hook("_rewrite", _rewrite)(copy)
                finally:
                    copy.close()
            branch_store.remove_recall(db, chat_id, message_id, recall)
            _hook("_rewrite", _rewrite)(db)
            return True

        return await self._run(go)

    async def purge_branch(
        self, message_id: str, *, now: float | None = None, queue_forget: bool = False
    ) -> branch_store.RemovedRecalls | None:
        """Use row 7's scoped purge, VACUUM/checkpoints and every-backup cleanup."""
        now = time.time() if now is None else now
        row = next((r for r in await self.deleted_branches() if r["id"] == message_id), None)
        if row is None or row["delete_at"] > now:
            return None
        payload = await self._run(
            lambda: branch_store.resolve(self._conn(), json.loads(row["payload"]))
        )
        payload["deleting_chat"] = queue_forget
        await self.put_branch(message_id, state="purging")
        removed = branch_store.RemovedRecalls()
        # Copies first: the durable recovery record survives any failed copy or rewrite.
        await self.purge_copies(row["owner"], branch=payload, removed=removed)

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                recalls = branch_store.legacy_recalls(db, payload)
                _hook("_purge_rows", _purge_rows)(db, row["owner"], branch=payload)
                if queue_forget:
                    # Chat deletion uses the same durable courier queue as its live answers.
                    for sent in payload["tables"].get("memory_server_sent", []):
                        if sent["state"] != "send":
                            record = {
                                **sent,
                                "state": "forget",
                                "attempts": 0,
                                "created_at": now,
                                "next_at": now,
                            }
                            branch_store.restore_rows(db, {"memory_server_sent": [record]})
                # This recovery flag carries no person's words or branch identifiers.
                # It survives a failed rewrite after the deletion transaction commits.
                db.execute("INSERT OR REPLACE INTO settings VALUES ('branchRewrite', 'true')")
                db.execute("COMMIT")
                removed.add(recalls)
            except BaseException:
                db.execute("ROLLBACK")
                raise
            _hook("_rewrite", _rewrite)(db)
            db.execute("DELETE FROM settings WHERE key='branchRewrite'")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        await self._run(go)
        return removed

    async def finish_branch_rewrite(self) -> None:
        def go() -> None:
            db = self._conn()
            if db.execute("SELECT 1 FROM settings WHERE key='branchRewrite'").fetchone():
                _hook("_rewrite", _rewrite)(db)
                db.execute("DELETE FROM settings WHERE key='branchRewrite'")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        await self._run(go)

    async def branch_purge_payload(self, message_id: str) -> dict[str, Any]:
        def go() -> dict[str, Any]:
            row = (
                self._conn()
                .execute("SELECT payload FROM deleted_branches WHERE id=?", (message_id,))
                .fetchone()
            )
            if row is None:
                return {}
            payload = branch_store.resolve(self._conn(), json.loads(row[0]))
            payload["tables"]["files"] = branch_store.purge_files(self._conn(), payload)
            return payload

        return await self._run(go)

    async def branch_undo_payload(self, message_id: str) -> dict[str, Any]:
        def go() -> dict[str, Any]:
            row = (
                self._conn()
                .execute("SELECT payload FROM deleted_branches WHERE id=?", (message_id,))
                .fetchone()
            )
            payload = json.loads(row[0])
            payload["index"] = branch_store.undo_index(self._conn(), payload)
            return dict(payload)

        return await self._run(go)

    async def name_version(self, chat_id: str, message_id: str, name: str | None) -> bool:
        if name is not None and (
            not 1 <= len(name) <= 60 or any(unicodedata.category(c).startswith("C") for c in name)
        ):
            raise ValueError("Use 1 to 60 characters, with no control characters.")

        def go() -> bool:
            return (
                self._conn()
                .execute(
                    "UPDATE messages SET branch_name=? WHERE chat_id=? AND id=?",
                    (name, chat_id, message_id),
                )
                .rowcount
                > 0
            )

        return await self._run(go)

    async def add_message(
        self, message: Message, *, parent_id: str | None, agui_run_id: str | None = None
    ) -> Message:
        """Add `message` after `parent_id`, numbered after the chat's last row.

        It becomes the chosen version among those that follow its parent, so
        the path now runs through it. A new message's parent is the path's
        last message; a version's parent is its sibling's.

        Its attachments must be files of its chat: a file removed after the
        send checked it raises `AttachmentGone`, and nothing is added.
        """

        def go() -> Message:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                allow_chat_write(db, message.chat_id, agui_run_id)
                if (
                    parent_id is not None
                    and not db.execute(
                        "SELECT 1 FROM messages WHERE id=? AND chat_id=?",
                        (parent_id, message.chat_id),
                    ).fetchone()
                ):
                    raise InteractionError(
                        "This version was deleted. Reload the chat and try again."
                    )
                if message.attachments:
                    marks = ", ".join("?" for _ in message.attachments)
                    found = {
                        r["id"]
                        for r in db.execute(
                            f"SELECT id FROM files WHERE chat_id = ? AND id IN ({marks})",
                            (message.chat_id, *message.attachments),
                        )
                    }
                    if not found.issuperset(message.attachments):
                        raise AttachmentGone
                row = db.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS last FROM messages WHERE chat_id = ?",
                    (message.chat_id,),
                ).fetchone()
                message.seq = int(row["last"]) + 1
                for archive in branch_store.rows(db, "deleted_branches"):
                    if archive["chat_id"] == message.chat_id:
                        archived = json.loads(archive["payload"])["tables"].get("messages", [])
                        message.seq = max(
                            message.seq, max((r["seq"] + 1 for r in archived), default=1)
                        )
                message.parent_id, message.chosen = parent_id, True
                db.execute(
                    "INSERT INTO messages (id, chat_id, seq, role, content, reasoning, "
                    "attachments, status, error, sources, searches, search, model, finish, "
                    "created_at, finished_at, parent_id, chosen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        message.id,
                        message.chat_id,
                        message.seq,
                        message.role,
                        message.content,
                        message.reasoning,
                        json.dumps(message.attachments),
                        message.status,
                        message.error,
                        json.dumps(message.sources),
                        message.searches,
                        int(message.search),
                        message.model,
                        message.finish,
                        message.created_at,
                        message.finished_at,
                        parent_id,
                    ),
                )
                _choose(db, message.chat_id, message.id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return message

        return await self._run(go)

    async def tree(self, chat_id: str) -> list[Message]:
        """Every row of a chat, every version, in the order they were made."""

        def go() -> list[Message]:
            rows = self._conn().execute(
                "SELECT * FROM messages WHERE chat_id = ? ORDER BY seq", (chat_id,)
            )
            return [_message(r) for r in rows]

        return await self._run(go)

    async def messages(self, chat_id: str, via: str | None = None) -> list[Message]:
        """The chat's path (see `path`): what is shown and what the model is sent."""
        return path(await self.tree(chat_id), via)

    async def exchange_tree(self, chat_id: str) -> list[Message]:
        """Every row of a chat with only what its exchanges are made of (`exchanges_index`):
        no reasoning, tool rounds or records, which can be most of a chat's bytes."""

        def go() -> list[Message]:
            rows = self._conn().execute(
                "SELECT id, chat_id, seq, role, status, created_at, content, answer_from, "
                "parent_id, chosen FROM messages WHERE chat_id = ? ORDER BY seq",
                (chat_id,),
            )
            return [
                Message(
                    id=r["id"],
                    chat_id=r["chat_id"],
                    seq=r["seq"],
                    role=r["role"],
                    status=r["status"],
                    created_at=r["created_at"],
                    content=r["content"],
                    answer_from=r["answer_from"],
                    parent_id=r["parent_id"],
                    chosen=bool(r["chosen"]),
                )
                for r in rows
            ]

        return await self._run(go)

    async def chat_signatures(self, owner: str, chat_id: str | None = None) -> dict[str, str]:
        """Each of the person's chats, newest first, by id: a signature that moves whenever
        what its exchanges are could have (its title, its rows, which are chosen, which are
        running). One grouped query for every chat."""

        def go() -> dict[str, str]:
            rows = self._conn().execute(
                "SELECT c.id, c.title, COUNT(m.id) AS n, COALESCE(MAX(m.seq), 0) AS last, "
                "COALESCE(SUM(CASE WHEN m.chosen THEN m.seq ELSE 0 END), 0) AS chosen, "
                "COALESCE(SUM(m.status = 'running'), 0) AS running "
                "FROM chats AS c LEFT JOIN messages AS m ON m.chat_id = c.id "
                f"WHERE c.owner = ?{' AND c.id = ?' if chat_id is not None else ''} "
                "GROUP BY c.id ORDER BY c.updated_at DESC, c.id",
                (owner,) if chat_id is None else (owner, chat_id),
            )
            return {
                r["id"]: hashlib.sha256(
                    json.dumps(
                        [r["title"], r["n"], r["last"], r["chosen"], r["running"]],
                        ensure_ascii=False,
                    ).encode("utf-8")
                ).hexdigest()[:32]
                for r in rows
            }

        return await self._run(go)

    async def chat_people(self) -> list[str]:
        """Everyone with a chat."""

        def go() -> list[str]:
            return [
                r[0]
                for r in self._conn().execute(
                    f"SELECT DISTINCT owner FROM chats WHERE owner NOT IN {_HIDDEN} ORDER BY 1"
                )
            ]

        return await self._run(go)

    async def exchange_rows(
        self, owner: str, answer_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """The exchanges these answers end, as the store has them now, by answer id: only
        answers that exist, in one of `owner`'s chats, after a message of the person's, and
        are not running. What past chats show or send is read here, never from the index."""
        ids = list(dict.fromkeys(answer_ids))
        if not ids:
            return {}

        def go() -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for start in range(0, len(ids), 500):
                part = ids[start : start + 500]
                marks = ", ".join("?" for _ in part)
                rows = self._conn().execute(
                    "SELECT a.id, a.chat_id, a.content AS answer, a.answer_from, "
                    "u.content AS question, u.created_at, c.title, u.id AS question_id, "
                    "c.project_id "
                    "FROM messages AS a JOIN messages AS u ON u.id = a.parent_id "
                    "AND u.chat_id = a.chat_id JOIN chats AS c ON c.id = a.chat_id "
                    f"WHERE a.id IN ({marks}) AND c.owner = ? AND a.role = 'assistant' "
                    "AND u.role = 'user' AND a.status != 'running' "
                    "AND a.chosen = 1 AND u.chosen = 1",
                    (*part, owner),
                )
                for r in rows:
                    out[r["id"]] = dict(r)
            return out

        return await self._run(go)

    async def choose(self, chat_id: str, message_id: str) -> bool:
        """Show this version, and the branch it remembers after it. False when
        the chat has no such message."""

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                allow_chat_write(db, chat_id)
                found = _choose(db, chat_id, message_id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return found

        return await self._run(go)

    async def message(self, message_id: str) -> Message | None:
        def go() -> Message | None:
            r = (
                self._conn()
                .execute("SELECT * FROM messages WHERE id = ?", (message_id,))
                .fetchone()
            )
            return _message(r) if r is not None else None

        return await self._run(go)

    async def update_message(self, message_id: str, **values: Any) -> None:
        unknown = set(values) - _MESSAGE_FIELDS
        if unknown:
            raise ValueError(f"not message fields: {sorted(unknown)}")
        if not values:
            return

        def go() -> None:
            db = self._conn()
            clean = (
                branch_store.filter_retained(db, message_id, values, self._branch_forget)
                if self._branch_forget
                else values
            )
            columns = ", ".join(f"{k} = ?" for k in clean)
            params = [_encode(k, v) for k, v in clean.items()]
            self._conn().execute(
                f"UPDATE messages SET {columns} WHERE id = ?", (*params, message_id)
            )

        await self._run(go)

    async def chat_summaries(self, chat_id: str) -> list[SummaryRow]:
        """Every summary of the chat's messages, oldest first."""

        def go() -> list[SummaryRow]:
            rows = self._conn().execute(
                "SELECT * FROM chat_summaries WHERE chat_id = ? ORDER BY made_at, id", (chat_id,)
            )
            return [_summary(r) for r in rows]

        return await self._run(go)

    async def add_summary(self, row: SummaryRow) -> bool:
        """Keep a summary, in one transaction with the check that its chat is still its owner's
        and both ends of its run are still messages of that chat. False when not (a delete won):
        nothing is kept."""

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                chat = db.execute(
                    "SELECT 1 FROM chats WHERE id = ? AND owner = ?", (row.chat_id, row.owner)
                ).fetchone()
                ends = db.execute(
                    "SELECT COUNT(*) FROM messages WHERE chat_id = ? AND id IN (?, ?)",
                    (row.chat_id, row.first_id, row.last_id),
                ).fetchone()[0]
                if chat is None or ends != len({row.first_id, row.last_id}):
                    db.execute("ROLLBACK")
                    return False
                db.execute(
                    "INSERT INTO chat_summaries (id, chat_id, owner, first_id, last_id, digest, "
                    "text, nonce, tokens, source_tokens, model, made_at, carries, cut, how, "
                    "instruction) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row.id,
                        row.chat_id,
                        row.owner,
                        row.first_id,
                        row.last_id,
                        row.digest,
                        row.text,
                        row.nonce,
                        row.tokens,
                        row.source_tokens,
                        row.model,
                        row.made_at,
                        json.dumps(row.carries),
                        int(row.cut),
                        row.how,
                        row.instruction,
                    ),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return True

        return await self._run(go)

    async def filter_retained(self, message_id: str, **values: Any) -> dict[str, Any]:
        if not self._branch_forget:
            return values
        return await self._run(
            lambda: branch_store.filter_retained(
                self._conn(), message_id, values, self._branch_forget
            )
        )

    async def mark_interrupted(self) -> int:
        """Boot: an answer still `running` was cut off by a restart (W1)."""

        def go() -> int:
            # A sent call may have acted. Never replay it after a restart.
            for row in self._conn().execute("SELECT * FROM messages WHERE status = 'running'"):
                rounds = json.loads(row["tool_rounds"])
                interrupt_tools(rounds)
                self._conn().execute(
                    "UPDATE messages SET tool_rounds = ? WHERE id = ?",
                    (json.dumps(rounds), row["id"]),
                )
            cursor = self._conn().execute(
                "UPDATE messages SET status = 'interrupted', finished_at = ? "
                "WHERE status = 'running'",
                (time.time(),),
            )
            return cursor.rowcount

        return await self._run(go)
