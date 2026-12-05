"""Files, artifacts, media, saved-document preferences and document folders."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .core import StoreBase
from .models import (
    _ARTIFACT_SELECT,
    _FOLDER_FIELDS,
    _HIDDEN,
    _MEDIA_FIELDS,
    _MEDIA_JSON,
    DOCUMENTS_PREFS_DEFAULT,
    ArtifactLimit,
    ArtifactRecord,
    FileInUse,
    FileRecord,
    FolderRecord,
    MediaRow,
    Revision,
    StaleRevision,
    _artifact,
    _encode,
    _encode_folder,
    _file,
    _folder_record,
    _media,
    _reading,
)


def _artifact_room(db: sqlite3.Connection, owner: str, size: int, limit: int) -> None:
    """`ArtifactLimit` when `size` more bytes would take a person's artifacts past `limit`."""
    kept = int(
        db.execute(
            "SELECT COALESCE(SUM(r.size), 0) FROM artifact_revisions r "
            "JOIN artifacts a ON a.id = r.artifact_id WHERE a.owner = ?",
            (owner,),
        ).fetchone()[0]
    )
    if kept + size > limit:
        mb = 1024 * 1024
        raise ArtifactLimit(
            f"Your artifacts keep {kept // mb} MB of the {limit // mb} MB they may; "
            "deleting a chat that holds some makes room"
        )


def _append_revision(
    db: sqlite3.Connection,
    artifact_id: str,
    revision: Revision,
    *,
    base: int | None,
    most: int,
    person_bytes: int,
) -> Revision:
    """`revision` kept as the artifact's next, numbered here, in the caller's transaction;
    the last one, as it is, when its source is the same. `StaleRevision` when `base` (the
    revision the edit began from) is not the last; `ArtifactLimit` past `most`
    revisions, or the person's `person_bytes`, or when the artifact is no longer kept."""
    owner = db.execute("SELECT owner FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
    if owner is None:
        raise ArtifactLimit("This artifact is no longer kept")
    last = db.execute(
        "SELECT number, source, size, author, created_at FROM artifact_revisions "
        "WHERE artifact_id = ? ORDER BY number DESC LIMIT 1",
        (artifact_id,),
    ).fetchone()
    if last is not None and last["source"] == revision.source:
        return Revision(
            number=last["number"],
            author=last["author"],
            size=last["size"],
            created_at=last["created_at"],
        )
    if base is not None and last is not None and last["number"] != base:
        raise StaleRevision(base, last["number"])
    number = (last["number"] if last is not None else 0) + 1
    if number > most:
        raise ArtifactLimit(
            f"This artifact keeps {most} revisions, the most one may; download this one to keep it"
        )
    _artifact_room(db, owner[0], revision.size, person_bytes)
    db.execute(
        "INSERT INTO artifact_revisions (artifact_id, number, source, size, author, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (artifact_id, number, revision.source, revision.size, revision.author, revision.created_at),
    )
    return Revision(
        number=number, author=revision.author, size=revision.size, created_at=revision.created_at
    )


class KnowledgeMixin(StoreBase):
    """File, artifact, media, document-prefs and folder methods on `Store`."""

    async def add_file(self, record: FileRecord) -> None:
        def go() -> None:
            self._conn().execute(
                "INSERT INTO files (id, owner, chat_id, name, media_type, size, created_at, "
                "media_id, width, height, reading, message_id, origin) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.owner,
                    record.chat_id,
                    record.name,
                    record.media_type,
                    record.size,
                    record.created_at,
                    record.media_id,
                    record.width,
                    record.height,
                    json.dumps(record.reading) if record.reading is not None else None,
                    record.message_id,
                    record.origin,
                ),
            )

        await self._run(go)

    async def tool_bytes(self, owner: str) -> int:
        """How much a person's tool results hold, in bytes (rich content RC3)."""

        def go() -> int:
            row = (
                self._conn()
                .execute(
                    "SELECT COALESCE(SUM(size), 0) FROM files WHERE owner = ? AND origin = 'tool'",
                    (owner,),
                )
                .fetchone()
            )
            return int(row[0])

        return await self._run(go)

    async def tool_orphans(self) -> list[FileRecord]:
        """Tool results no answer refers to: kept, then Workbench stopped before
        the answer that made them was saved with them. Their bytes are the
        caller's to remove."""

        def go() -> list[FileRecord]:
            db = self._conn()
            out = []
            for row in db.execute("SELECT * FROM files WHERE origin = 'tool'").fetchall():
                message = db.execute(
                    "SELECT tool_rounds FROM messages WHERE id = ?", (row["message_id"],)
                ).fetchone()
                if message is None or '"' + row["id"] + '"' not in (message["tool_rounds"] or ""):
                    out.append(_file(row))
            return out

        return await self._run(go)

    async def delete_files(self, file_ids: list[str]) -> None:
        def go() -> None:
            self._conn().executemany("DELETE FROM files WHERE id = ?", [(i,) for i in file_ids])

        await self._run(go)

    async def merge_file_reading(
        self, file_id: str, changes: dict[str, Any], *, chat_id: str | None = None
    ) -> FileRecord | None:
        """Set these keys of a file's reading, and keep the others. The file
        after the change; None when there is no such file (it was removed while
        it was being read), or, with `chat_id`, when it is not that chat's.
        Read, change and write are one step, so a choice made while the reader
        finishes is not lost to it."""

        def go() -> FileRecord | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                sql, params = "SELECT * FROM files WHERE id = ?", [file_id]
                if chat_id is not None:
                    sql, params = sql + " AND chat_id = ?", [file_id, chat_id]
                row = db.execute(sql, params).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return None
                reading = _reading(row["reading"]) or {}
                reading.update(changes)
                db.execute(
                    "UPDATE files SET reading = ? WHERE id = ?", (json.dumps(reading), file_id)
                )
                fresh = db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return _file(fresh)

        return await self._run(go)

    async def files_reading(self) -> list[FileRecord]:
        """The files whose reading had not ended (Workbench was stopped while it
        ran): the reader starts them again at boot."""

        def go() -> list[FileRecord]:
            rows = self._conn().execute(
                f"SELECT * FROM files WHERE reading IS NOT NULL AND owner NOT IN {_HIDDEN}"
            )
            return [
                r
                for r in (_file(row) for row in rows)
                if (r.reading or {}).get("state") == "reading"
            ]

        return await self._run(go)

    async def file(self, file_id: str) -> FileRecord | None:
        def go() -> FileRecord | None:
            r = (
                self._conn()
                .execute(f"SELECT * FROM files WHERE id = ? AND owner NOT IN {_HIDDEN}", (file_id,))
                .fetchone()
            )
            return _file(r) if r is not None else None

        return await self._run(go)

    async def files_for_chat(self, chat_id: str, *, uploads: bool = False) -> list[FileRecord]:
        """A chat's files; with `uploads`, only what people attached, not what tools
        returned (rich content RC3)."""

        def go() -> list[FileRecord]:
            sql = "SELECT * FROM files WHERE chat_id = ?"
            if uploads:
                sql += " AND origin = 'upload'"
            rows = self._conn().execute(sql, (chat_id,))
            return [_file(r) for r in rows]

        return await self._run(go)

    async def delete_unsent_file(self, chat_id: str, file_id: str) -> FileRecord | None:
        """Delete a file of this chat that no message refers to: an upload
        taken back before it was sent (workbench#3). None when the chat has
        no such file; `FileInUse` when a message refers to it. The bytes are
        the caller's to remove."""

        def go() -> FileRecord | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM files WHERE id = ? AND chat_id = ? AND origin = 'upload'",
                    (file_id, chat_id),
                ).fetchone()
                if row is not None:
                    for m in db.execute(
                        "SELECT attachments FROM messages WHERE chat_id = ?", (chat_id,)
                    ):
                        if file_id in json.loads(m["attachments"] or "[]"):
                            raise FileInUse
                    db.execute("DELETE FROM files WHERE id = ?", (file_id,))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return _file(row) if row is not None else None

        return await self._run(go)

    async def files_for_media(self, media_ids: list[str]) -> list[FileRecord]:
        """The files of these media rows, in the order they were made."""
        if not media_ids:
            return []

        def go() -> list[FileRecord]:
            marks = ", ".join("?" for _ in media_ids)
            rows = self._conn().execute(
                f"SELECT * FROM files WHERE media_id IN ({marks}) ORDER BY created_at, rowid",
                media_ids,
            )
            return [_file(r) for r in rows]

        return await self._run(go)

    async def artifacts_for_chat(self, chat_id: str) -> list[ArtifactRecord]:
        """A chat's artifacts, the oldest first, each with its revisions counted."""

        def go() -> list[ArtifactRecord]:
            rows = self._conn().execute(
                f"{_ARTIFACT_SELECT} WHERE a.chat_id = ? GROUP BY a.id ORDER BY a.created_at",
                (chat_id,),
            )
            return [_artifact(r) for r in rows]

        return await self._run(go)

    async def artifact(self, artifact_id: str) -> ArtifactRecord | None:
        def go() -> ArtifactRecord | None:
            row = (
                self._conn()
                .execute(f"{_ARTIFACT_SELECT} WHERE a.id = ? GROUP BY a.id", (artifact_id,))
                .fetchone()
            )
            return _artifact(row) if row is not None else None

        return await self._run(go)

    async def add_artifact(
        self,
        record: ArtifactRecord,
        first: Revision,
        *,
        then: Revision | None = None,
        base: int | None = None,
        per_message: int,
        most: int,
        person_bytes: int,
    ) -> tuple[ArtifactRecord, bool]:
        """The message's artifact for this block, kept now with `first` as its revision 1
        when there is none yet, and whether it was kept now; with `then`, the person's
        edit begun from revision `base`, added in the same transaction (`_append_revision`).
        `ArtifactLimit` when the message has `per_message` already, or past a limit;
        nothing is kept then."""

        def go() -> tuple[str, bool]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                found = db.execute(
                    "SELECT id FROM artifacts WHERE message_id = ? AND kind = ? AND digest = ?",
                    (record.message_id, record.kind, record.digest),
                ).fetchone()
                artifact_id, made = (
                    (str(found[0]), False) if found is not None else (record.id, True)
                )
                if made:
                    count = db.execute(
                        "SELECT COUNT(*) FROM artifacts WHERE message_id = ?",
                        (record.message_id,),
                    ).fetchone()[0]
                    if int(count) >= per_message:
                        raise ArtifactLimit(
                            f"This answer keeps {per_message} artifacts already, the most one may"
                        )
                    _artifact_room(db, record.owner, first.size, person_bytes)
                    db.execute(
                        "INSERT INTO artifacts (id, owner, chat_id, message_id, digest, kind, "
                        "title, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            record.id,
                            record.owner,
                            record.chat_id,
                            record.message_id,
                            record.digest,
                            record.kind,
                            record.title,
                            record.created_at,
                        ),
                    )
                    db.execute(
                        "INSERT INTO artifact_revisions (artifact_id, number, source, size, "
                        "author, created_at) VALUES (?, 1, ?, ?, ?, ?)",
                        (record.id, first.source, first.size, first.author, first.created_at),
                    )
                if then is not None:
                    _append_revision(
                        db, artifact_id, then, base=base, most=most, person_bytes=person_bytes
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return artifact_id, made

        artifact_id, made = await self._run(go)
        kept = await self.artifact(artifact_id)
        assert kept is not None
        return kept, made

    async def add_revision(
        self,
        artifact_id: str,
        revision: Revision,
        *,
        base: int | None = None,
        most: int,
        person_bytes: int,
    ) -> Revision:
        """`revision` kept as the artifact's next (`_append_revision`)."""

        def go() -> Revision:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                kept = _append_revision(
                    db, artifact_id, revision, base=base, most=most, person_bytes=person_bytes
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return kept

        return await self._run(go)

    async def revisions(self, artifact_id: str) -> list[Revision]:
        """An artifact's revisions, the oldest first, without their source."""

        def go() -> list[Revision]:
            rows = self._conn().execute(
                "SELECT number, author, size, created_at FROM artifact_revisions "
                "WHERE artifact_id = ? ORDER BY number",
                (artifact_id,),
            )
            return [
                Revision(
                    number=r["number"],
                    author=r["author"],
                    size=r["size"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

        return await self._run(go)

    async def revision(self, artifact_id: str, number: int) -> Revision | None:
        def go() -> Revision | None:
            r = (
                self._conn()
                .execute(
                    "SELECT number, author, size, created_at, source FROM artifact_revisions "
                    "WHERE artifact_id = ? AND number = ?",
                    (artifact_id, number),
                )
                .fetchone()
            )
            if r is None:
                return None
            return Revision(
                number=r["number"],
                author=r["author"],
                size=r["size"],
                created_at=r["created_at"],
                source=r["source"],
            )

        return await self._run(go)

    async def add_media(self, row: MediaRow) -> None:
        def go() -> None:
            self._conn().execute(
                "INSERT INTO media (id, owner, door, kind, model, request, status, created_at, "
                "finished_at, served, units, text, error, job) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row.id,
                    row.owner,
                    row.door,
                    row.kind,
                    row.model,
                    json.dumps(row.request),
                    row.status,
                    row.created_at,
                    row.finished_at,
                    *(json.dumps(v) if v is not None else None for v in (row.served, row.units)),
                    row.text,
                    *(json.dumps(v) if v is not None else None for v in (row.error, row.job)),
                ),
            )

        await self._run(go)

    async def media(self, media_id: str) -> MediaRow | None:
        def go() -> MediaRow | None:
            r = (
                self._conn()
                .execute(
                    f"SELECT * FROM media WHERE id = ? AND owner NOT IN {_HIDDEN}", (media_id,)
                )
                .fetchone()
            )
            return _media(r) if r is not None else None

        return await self._run(go)

    async def media_list(
        self, owner: str, door: str, *, before: float | None = None, limit: int = 30
    ) -> list[MediaRow]:
        """A person's results on one screen, newest first, a page at a time."""

        def go() -> list[MediaRow]:
            rows = self._conn().execute(
                "SELECT * FROM media WHERE owner = ? AND door = ? AND created_at < ? "
                f"AND owner NOT IN {_HIDDEN} ORDER BY created_at DESC LIMIT ?",
                (owner, door, before if before is not None else float("inf"), limit),
            )
            return [_media(r) for r in rows]

        return await self._run(go)

    async def update_media(self, media_id: str, **values: Any) -> None:
        unknown = set(values) - _MEDIA_FIELDS
        if unknown:
            raise ValueError(f"not media fields: {sorted(unknown)}")
        if not values:
            return

        def go() -> None:
            columns = ", ".join(f"{k} = ?" for k in values)
            params = [
                (json.dumps(v) if v is not None else None) if k in _MEDIA_JSON else v
                for k, v in values.items()
            ]
            self._conn().execute(f"UPDATE media SET {columns} WHERE id = ?", (*params, media_id))

        await self._run(go)

    async def delete_media(self, media_ids: list[str]) -> list[FileRecord]:
        """Delete these rows and their file records together; returns the
        records, so the caller can remove the bytes."""
        if not media_ids:
            return []

        def go() -> list[FileRecord]:
            db = self._conn()
            marks = ", ".join("?" for _ in media_ids)
            db.execute("BEGIN")
            try:
                gone = [
                    _file(r)
                    for r in db.execute(
                        f"SELECT * FROM files WHERE media_id IN ({marks})", media_ids
                    ).fetchall()
                ]
                db.execute(f"DELETE FROM files WHERE media_id IN ({marks})", media_ids)
                db.execute(f"DELETE FROM media WHERE id IN ({marks})", media_ids)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return gone

        return await self._run(go)

    async def media_ids(self, owner: str, door: str) -> list[str]:
        def go() -> list[str]:
            rows = self._conn().execute(
                "SELECT id FROM media WHERE owner = ? AND door = ?", (owner, door)
            )
            return [r["id"] for r in rows]

        return await self._run(go)

    async def media_bytes(self, owner: str) -> int:
        """What a person's bins hold on disk, every screen together (M4)."""

        def go() -> int:
            row = (
                self._conn()
                .execute(
                    "SELECT COALESCE(SUM(size), 0) AS total FROM files "
                    "WHERE owner = ? AND media_id IS NOT NULL",
                    (owner,),
                )
                .fetchone()
            )
            return int(row["total"])

        return await self._run(go)

    async def media_jobs_running(self) -> list[MediaRow]:
        """Boot: long jobs the gateway accepted that had not ended (M11).
        Their handles are kept, so the provider's work is polled again."""

        def go() -> list[MediaRow]:
            rows = self._conn().execute(
                "SELECT * FROM media WHERE status = 'running' AND job IS NOT NULL "
                f"AND owner NOT IN {_HIDDEN} ORDER BY created_at"
            )
            return [_media(r) for r in rows]

        return await self._run(go)

    async def mark_media_interrupted(self) -> int:
        """Boot: a media request still `running` was cut off by a restart.
        The gateway may have been asked, so the provider may have billed it."""

        def go() -> int:
            cursor = self._conn().execute(
                "UPDATE media SET status = 'interrupted', finished_at = ? "
                "WHERE status = 'running' AND job IS NULL",
                (time.time(),),
            )
            return cursor.rowcount

        return await self._run(go)

    async def documents_prefs(self, owner: str) -> dict[str, Any]:
        """A person's settings for their saved documents, with every one filled in."""

        def go() -> dict[str, Any]:
            row = (
                self._conn()
                .execute("SELECT * FROM documents_prefs WHERE owner = ?", (owner,))
                .fetchone()
            )
            if row is None:
                return dict(DOCUMENTS_PREFS_DEFAULT)
            return {"new_chats": bool(row["new_chats"]), "external": row["external"]}

        return await self._run(go)

    async def put_documents_prefs(self, owner: str, **values: Any) -> dict[str, Any]:
        """Change the settings named; the others stay as they were."""
        unknown = set(values) - set(DOCUMENTS_PREFS_DEFAULT)
        if unknown:
            raise ValueError(f"not documents settings: {sorted(unknown)}")

        def go() -> None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR IGNORE INTO documents_prefs (owner) VALUES (?)", (owner,))
                if values:
                    columns = ", ".join(f"{k} = ?" for k in values)
                    params = [_encode(k, v) for k, v in values.items()]
                    db.execute(
                        f"UPDATE documents_prefs SET {columns} WHERE owner = ?", (*params, owner)
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        await self._run(go)
        return await self.documents_prefs(owner)

    async def folder_records(self, owner: str | None = None) -> list[FolderRecord]:
        """Every folder, or one person's, oldest first; never a removed person's (row 7)."""

        def go() -> list[FolderRecord]:
            where, params = ("", ()) if owner is None else (" AND owner = ?", (owner,))
            rows = self._conn().execute(
                f"SELECT * FROM document_folders WHERE owner NOT IN {_HIDDEN}{where} "
                "ORDER BY added_at, rowid",
                params,
            )
            return [_folder_record(r) for r in rows]

        return await self._run(go)

    async def folder_record(self, owner: str, grant_id: str) -> FolderRecord | None:
        def go() -> FolderRecord | None:
            row = (
                self._conn()
                .execute(
                    "SELECT * FROM document_folders WHERE owner = ? AND grant_id = ?",
                    (owner, grant_id),
                )
                .fetchone()
            )
            return _folder_record(row) if row is not None else None

        return await self._run(go)

    async def add_folder_record(self, record: FolderRecord) -> bool:
        """Keep a folder. False when the person already has it."""

        def go() -> bool:
            cursor = self._conn().execute(
                "INSERT OR IGNORE INTO document_folders (owner, grant_id, name, ignore, "
                "include_hidden, use_gitignore, status, problem, report, added_at, synced_at, "
                "checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.owner,
                    record.grant_id,
                    record.name,
                    json.dumps(record.ignore),
                    int(record.include_hidden),
                    int(record.use_gitignore),
                    record.status,
                    json.dumps(record.problem) if record.problem is not None else None,
                    json.dumps(record.report) if record.report is not None else None,
                    record.added_at,
                    record.synced_at,
                    record.checked_at,
                ),
            )
            return cursor.rowcount == 1

        return await self._run(go)

    async def update_folder_record(
        self, owner: str, grant_id: str, **changes: Any
    ) -> FolderRecord | None:
        """Change the fields named, and only those. None when the person has no such folder."""
        unknown = set(changes) - _FOLDER_FIELDS
        if unknown:
            raise ValueError(f"not folder fields: {sorted(unknown)}")

        def go() -> FolderRecord | None:
            db = self._conn()
            if changes:
                columns = ", ".join(f"{k} = ?" for k in changes)
                params = [_encode_folder(k, v) for k, v in changes.items()]
                db.execute(
                    f"UPDATE document_folders SET {columns} WHERE owner = ? AND grant_id = ?",
                    (*params, owner, grant_id),
                )
            row = db.execute(
                "SELECT * FROM document_folders WHERE owner = ? AND grant_id = ?",
                (owner, grant_id),
            ).fetchone()
            return _folder_record(row) if row is not None else None

        return await self._run(go)

    async def delete_folder_record(self, owner: str, grant_id: str) -> bool:
        def go() -> bool:
            cursor = self._conn().execute(
                "DELETE FROM document_folders WHERE owner = ? AND grant_id = ?", (owner, grant_id)
            )
            return cursor.rowcount == 1

        return await self._run(go)

    async def add_scoped_folder_record(self, record: FolderRecord) -> bool:
        """Keep a new folder and its place in the same insert, before any sync can start."""

        def go() -> bool:
            values = {
                "owner": record.owner,
                "grant_id": record.grant_id,
                "name": record.name,
                "added_at": record.added_at,
                "ignore": json.dumps(record.ignore),
                "include_hidden": int(record.include_hidden),
                "use_gitignore": int(record.use_gitignore),
                "project_id": record.project_id,
            }
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                if (
                    record.project_id is not None
                    and db.execute(
                        "SELECT 1 FROM projects WHERE owner = ? AND id = ?",
                        (record.owner, record.project_id),
                    ).fetchone()
                    is None
                ):
                    raise ValueError("This project was deleted before the folder could be added.")
                inserted = db.execute(
                    f"INSERT OR IGNORE INTO document_folders ({', '.join(values)}) "
                    f"VALUES ({', '.join('?' for _ in values)})",
                    tuple(values.values()),
                ).rowcount
                db.execute("COMMIT")
                return bool(inserted)
            except BaseException:
                db.execute("ROLLBACK")
                raise

        return await self._run(go)
