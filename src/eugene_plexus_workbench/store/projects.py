"""Projects and project-scoped chat/note/owner queries (MV7)."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable, Sequence

from .core import StoreBase
from .memory import MemoryMixin
from .models import _HIDDEN, Project, note_key


class ProjectsMixin(StoreBase):
    """Project CRUD, chat/note moves and ownership lookups on `Store`."""

    @staticmethod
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

    async def projects(self, owner: str) -> list[Project]:
        """The person's projects, by name."""

        def go() -> list[Project]:
            rows = self._conn().execute(
                "SELECT * FROM projects WHERE owner = ? ORDER BY name COLLATE NOCASE, id",
                (owner,),
            )
            return [self._project(r) for r in rows]

        return await self._run(go)

    async def project(self, owner: str, project_id: str) -> Project | None:
        def go() -> Project | None:
            row = (
                self._conn()
                .execute("SELECT * FROM projects WHERE owner = ? AND id = ?", (owner, project_id))
                .fetchone()
            )
            return self._project(row) if row is not None else None

        return await self._run(go)

    async def shared_project(self, project_id: str) -> Project | None:
        """Row 47: a project by its id, whoever's it is, for the people it is shared with. Never
        a hidden person's (row 7). Who may see it is `team.project_role`'s to say."""

        def go() -> Project | None:
            row = (
                self._conn()
                .execute(
                    f"SELECT * FROM projects WHERE id = ? AND owner NOT IN {_HIDDEN}",
                    (project_id,),
                )
                .fetchone()
            )
            return self._project(row) if row is not None else None

        return await self._run(go)

    async def others_chats_in(self, project_id: str, owner: str) -> int:
        """Row 47: how many chats other people have in a project of `owner`'s. A count: what
        the project's owner sees of them, never their content."""

        def go() -> int:
            return int(
                self._conn()
                .execute(
                    f"SELECT COUNT(*) FROM chats WHERE project_id = ? AND owner != ? "
                    f"AND owner NOT IN {_HIDDEN}",
                    (project_id, owner),
                )
                .fetchone()[0]
            )

        return await self._run(go)

    async def put_project(
        self, project: Project, *, limit: int, retake: bool = False
    ) -> str | None:
        """Make or rename a project: None when done, else why not (`limit` reached, or another
        of the person's projects has that name once case and spacing are set aside). With
        `retake`, its chats' frozen pinned blocks go in the same step (the general memory
        switch changed what they are given)."""

        def go() -> str | None:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                same = [
                    r["id"]
                    for r in db.execute(
                        "SELECT id, name FROM projects WHERE owner = ?", (project.owner,)
                    )
                    if note_key(r["name"]) == note_key(project.name) and r["id"] != project.id
                ]
                if same:
                    db.execute("COMMIT")
                    return "taken"
                held = db.execute(
                    "SELECT 1 FROM projects WHERE owner = ? AND id = ?", (project.owner, project.id)
                ).fetchone()
                if held is None:
                    count = db.execute(
                        "SELECT COUNT(*) AS n FROM projects WHERE owner = ?", (project.owner,)
                    ).fetchone()["n"]
                    if int(count) >= limit:
                        db.execute("COMMIT")
                        return "full"
                    db.execute(
                        "INSERT INTO projects (id, owner, name, general_memory, "
                        "general_documents, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            project.id,
                            project.owner,
                            project.name,
                            int(project.general_memory),
                            int(project.general_documents),
                            project.created_at,
                            project.updated_at,
                        ),
                    )
                else:
                    db.execute(
                        "UPDATE projects SET name = ?, general_memory = ?, general_documents = ?, "
                        "updated_at = ? WHERE owner = ? AND id = ?",
                        (
                            project.name,
                            int(project.general_memory),
                            int(project.general_documents),
                            project.updated_at,
                            project.owner,
                            project.id,
                        ),
                    )
                if retake:
                    db.execute(
                        "UPDATE chats SET memory_snapshot = NULL "
                        "WHERE owner = ? AND project_id = ?",
                        (project.owner, project.id),
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return None

        return await self._run(go)

    async def move_chat(self, owner: str, chat_id: str, project_id: str | None) -> bool:
        """Put a chat of the person's in a project, or in none. Its frozen pinned block goes:
        the next turn is given the notes of where it is now."""

        def go() -> bool:
            return bool(
                self._conn()
                .execute(
                    "UPDATE chats SET project_id = ?, memory_snapshot = NULL "
                    "WHERE owner = ? AND id = ?",
                    (project_id, owner, chat_id),
                )
                .rowcount
            )

        return await self._run(go)

    async def move_notes(self, owner: str, note_ids: Sequence[str], project_id: str | None) -> int:
        """Keep these notes of the person's to a project, or make them general. The chats that
        froze a copy of them take it again."""

        def go() -> int:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                done = 0
                for one in note_ids:
                    done += db.execute(
                        "UPDATE memory_notes SET project_id = ?, updated_at = ? "
                        "WHERE owner = ? AND id = ?",
                        (project_id, time.time(), owner, one),
                    ).rowcount
                MemoryMixin._drop_from_chats(db, owner, set(note_ids))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return done

        return await self._run(go)

    async def release_project(self, owner: str, project_id: str) -> tuple[int, int]:
        """Delete a project and keep what was in it: its chats and notes become general.
        `(chats, notes)` released; nothing is left under its id."""

        def go() -> tuple[int, int]:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                chats = db.execute(
                    "UPDATE chats SET project_id = NULL, memory_snapshot = NULL "
                    "WHERE owner = ? AND project_id = ?",
                    (owner, project_id),
                ).rowcount
                released = {
                    r["id"]
                    for r in db.execute(
                        "SELECT id FROM memory_notes WHERE owner = ? AND project_id = ?",
                        (owner, project_id),
                    )
                }
                notes = db.execute(
                    "UPDATE memory_notes SET project_id = NULL WHERE owner = ? AND project_id = ?",
                    (owner, project_id),
                ).rowcount
                db.execute("DELETE FROM projects WHERE owner = ? AND id = ?", (owner, project_id))
                # A chat that froze a copy of them takes it again (its project's were cleared).
                MemoryMixin._drop_from_chats(db, owner, released)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return int(chats), int(notes)

        return await self._run(go)

    async def drop_project_row(self, owner: str, project_id: str) -> bool:
        """The project itself, once its chats and notes are gone. Whatever is still under its
        id (a suggestion waiting from a chat moved out of it, an earlier version, a chat made
        while it was being deleted) becomes general in the same step: nothing is left under an
        id that no longer exists."""

        def go() -> bool:
            db = self._conn()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "UPDATE chats SET project_id = NULL, memory_snapshot = NULL "
                    "WHERE owner = ? AND project_id = ?",
                    (owner, project_id),
                )
                db.execute(
                    "UPDATE memory_notes SET project_id = NULL WHERE owner = ? AND project_id = ?",
                    (owner, project_id),
                )
                done = db.execute(
                    "DELETE FROM projects WHERE owner = ? AND id = ?", (owner, project_id)
                ).rowcount
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return bool(done)

        return await self._run(go)

    async def project_counts(self, owner: str) -> tuple[dict[str, int], dict[str, int]]:
        """How many chats, and how many current notes, each of the person's projects holds."""

        def go() -> tuple[dict[str, int], dict[str, int]]:
            db = self._conn()
            chats = {
                r[0]: int(r[1])
                for r in db.execute(
                    "SELECT project_id, COUNT(*) FROM chats WHERE owner = ? "
                    "AND project_id IS NOT NULL GROUP BY project_id",
                    (owner,),
                )
            }
            notes = {
                r[0]: int(r[1])
                for r in db.execute(
                    "SELECT project_id, COUNT(*) FROM memory_notes WHERE owner = ? "
                    "AND status = 'active' AND project_id IS NOT NULL GROUP BY project_id",
                    (owner,),
                )
            }
            return chats, notes

        return await self._run(go)

    async def set_project_model(self, owner: str, project_id: str, model: str | None) -> None:
        await self._run(
            lambda: self._conn().execute(
                "UPDATE projects SET model = ? WHERE owner = ? AND id = ?",
                (model, owner, project_id),
            )
        )

    async def project_owners(self, project_ids: Iterable[str]) -> dict[str, str]:
        """Whose each of these projects is, for the ones that exist: what the boot reconcile
        asks to find a project's documents whose project is gone (MV7b)."""
        ids = list(project_ids)
        if not ids:
            return {}

        def go() -> dict[str, str]:
            found: dict[str, str] = {}
            for start in range(0, len(ids), 500):
                part = ids[start : start + 500]
                marks = ", ".join("?" for _ in part)
                for row in self._conn().execute(
                    f"SELECT id, owner FROM projects WHERE id IN ({marks})", part
                ):
                    found[row["id"]] = row["owner"]
            return found

        return await self._run(go)

    async def chat_owners(self, chat_ids: Iterable[str]) -> dict[str, str]:
        """Whose each of these chats is, for the ones that exist: what the boot
        reconcile asks to find a chat's own documents whose chat is gone."""
        ids = list(chat_ids)
        if not ids:
            return {}

        def go() -> dict[str, str]:
            found: dict[str, str] = {}
            for start in range(0, len(ids), 500):
                part = ids[start : start + 500]
                marks = ", ".join("?" for _ in part)
                for row in self._conn().execute(
                    f"SELECT id, owner FROM chats WHERE id IN ({marks})", part
                ):
                    found[row["id"]] = row["owner"]
            return found

        return await self._run(go)
