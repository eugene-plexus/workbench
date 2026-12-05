"""Store base class: connection lifecycle, people, sessions, settings and grants."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import branch_store
from .migrations import _initialize_schema
from .models import _HIDDEN, Person, SessionRow, StoreProblem, _hook

if TYPE_CHECKING:
    from .. import collection_store
    from ..agui_store import AGUIStore
    from ..interaction_store import InteractionStore


class StoreBase:
    """Core SQLite connection, thread executor, people, sessions and settings."""

    _path: Path
    _executor: ThreadPoolExecutor
    _db: sqlite3.Connection | None
    _branch_forget: list[tuple[str, str, str, float]]
    interactions: InteractionStore
    agui: AGUIStore
    collections: collection_store.CollectionStore
    backup: Path | None

    def __init__(self, path: Path) -> None:
        self._path = path
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="workbench-store")
        self._db = None
        self._branch_forget = []
        #: The copy that holds this store as it was before it was migrated, if it was: a
        #: new one, or the one an earlier start kept of the same content. What a failure
        #: after the copy points the person to.
        self.backup = None

    @property
    def path(self) -> Path:
        return self._path

    def _kept(self, backup: Path) -> None:
        self.backup = backup

    async def _run[T](self, fn: Callable[..., T], *args: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            # A deleted note's words are overwritten where they lay, not left in a free page.
            db.execute("PRAGMA secure_delete=ON")
            try:
                _hook("_initialize_schema", _initialize_schema)(db, self._path, self._kept)
            except sqlite3.OperationalError as exc:
                db.close()
                if "fts5" in str(exc).lower():
                    # Memory's search needs it; name the cause rather than a
                    # bare "no such module".
                    raise StoreProblem(
                        f"{self._path}: this Python's SQLite was built without full-text search "
                        f"(FTS5), which Workbench's memory needs ({exc}). Reinstall Workbench "
                        "from Eugene's console, which brings a Python that has it.",
                        "this Python's SQLite was built without full-text search (FTS5), which "
                        "Workbench's memory needs",
                    ) from exc
                raise
            except BaseException:
                db.close()
                raise
            self._db = db
            self._branch_forget = [
                (r["id"], r["owner"], r["chat_id"], r["deleted_at"])
                for r in branch_store.rows(db, "deleted_branches")
                if r["state"] != "preparing"
            ]
        return self._db

    async def open(self) -> None:
        await self._run(self._conn)

    async def close(self) -> None:
        def shut() -> None:
            if self._db is not None:
                self._db.close()
                self._db = None

        await self._run(shut)
        self._executor.shutdown(wait=True)

    async def upsert_person(self, person: Person) -> None:
        """A sign-in or a refresh: Eugene vouched for the person just now (`known_at`)."""

        def go() -> None:
            now = time.time()
            self._conn().execute(
                "INSERT INTO people (sub, name, username, role, first_seen, last_seen, known_at, "
                "email, groups_json, policies_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(sub) DO UPDATE SET "
                "name = excluded.name, username = excluded.username, role = excluded.role, "
                "last_seen = excluded.last_seen, known_at = excluded.known_at, "
                "email = excluded.email, groups_json = excluded.groups_json, "
                "policies_json = excluded.policies_json",
                (
                    person.sub,
                    person.name,
                    person.username,
                    person.role,
                    now,
                    now,
                    now,
                    person.email,
                    None if person.groups is None else json.dumps(person.groups),
                    None if person.policies is None else json.dumps(person.policies),
                ),
            )

        await self._run(go)

    async def person(self, sub: str) -> Person | None:
        """Who `sub` is, or None: never signed in here, or removed from Eugene (row 7)."""

        def go() -> Person | None:
            row = (
                self._conn()
                .execute(f"SELECT * FROM people WHERE sub = ? AND sub NOT IN {_HIDDEN}", (sub,))
                .fetchone()
            )
            if row is None:
                return None
            groups, policies = row["groups_json"], row["policies_json"]
            return Person(
                sub=row["sub"],
                name=row["name"],
                role=row["role"],
                username=row["username"],
                groups=None if groups is None else json.loads(groups),
                policies=None if policies is None else json.loads(policies),
            )

        return await self._run(go)

    async def people(self) -> list[tuple[Person, int, int]]:
        """Everyone who has signed in and is not removed, with how many chats and how many
        media results each has."""

        def go() -> list[tuple[Person, int, int]]:
            rows = self._conn().execute(
                "SELECT p.*, (SELECT COUNT(*) FROM chats c WHERE c.owner = p.sub) AS chats, "
                "(SELECT COUNT(*) FROM media m WHERE m.owner = p.sub) AS media "
                f"FROM people p WHERE p.sub NOT IN {_HIDDEN} ORDER BY p.name COLLATE NOCASE"
            )
            return [
                (
                    Person(
                        sub=r["sub"],
                        name=r["name"],
                        role=r["role"],
                        username=r["username"],
                        # Row 47: who shares a group with whom (`team_api.shareable_people`).
                        groups=None if r["groups_json"] is None else json.loads(r["groups_json"]),
                    ),
                    int(r["chats"]),
                    int(r["media"]),
                )
                for r in rows
            ]

        return await self._run(go)

    async def put_session(self, row: SessionRow) -> None:
        def go() -> None:
            self._conn().execute(
                "INSERT INTO sessions (id_hash, secret_hash, sub, refresh_token, "
                "access_expires_at, created_at, expires_at, access_token) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row.id_hash,
                    row.secret_hash,
                    row.sub,
                    row.refresh_token,
                    row.access_expires_at,
                    row.created_at,
                    row.expires_at,
                    row.access_token,
                ),
            )

        await self._run(go)

    async def session(self, id_hash: str) -> SessionRow | None:
        def go() -> SessionRow | None:
            r = (
                self._conn()
                .execute("SELECT * FROM sessions WHERE id_hash = ?", (id_hash,))
                .fetchone()
            )
            if r is None:
                return None
            return SessionRow(
                id_hash=r["id_hash"],
                secret_hash=r["secret_hash"],
                sub=r["sub"],
                refresh_token=r["refresh_token"],
                access_expires_at=r["access_expires_at"],
                created_at=r["created_at"],
                expires_at=r["expires_at"],
                access_token=r["access_token"],
            )

        return await self._run(go)

    async def refreshed(
        self,
        id_hash: str,
        refresh_token: str | None,
        expires_at: float,
        access_token: str | None = None,
    ) -> None:
        def go() -> None:
            self._conn().execute(
                "UPDATE sessions SET refresh_token = COALESCE(?, refresh_token), "
                "access_expires_at = ?, access_token = ? WHERE id_hash = ?",
                (refresh_token, expires_at, access_token, id_hash),
            )

        await self._run(go)

    async def latest_session(self, sub: str, now: float) -> SessionRow | None:
        """A background job may use only an unexpired sign-in of its owner."""

        def go() -> str | None:
            row = (
                self._conn()
                .execute(
                    "SELECT id_hash FROM sessions WHERE sub = ? AND expires_at > ? "
                    f"AND sub NOT IN {_HIDDEN} ORDER BY created_at DESC, id_hash DESC LIMIT 1",
                    (sub, now),
                )
                .fetchone()
            )
            return str(row[0]) if row else None

        ident = await self._run(go)
        return await self.session(ident) if ident else None

    async def delete_session(self, id_hash: str) -> None:
        await self._run(
            lambda: self._conn().execute("DELETE FROM sessions WHERE id_hash = ?", (id_hash,))
        )
        await self.interactions.sweep()

    async def sweep_sessions(self, now: float) -> None:
        """Delete every session whose month is over: the row is the whole session, the cookie
        and secret hashes and Eugene's two tokens. One still inside its month is kept. As with
        `delete_session`, an action waiting on a deleted session is then cancelled."""
        cursor = await self._run(
            lambda: self._conn().execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        )
        if cursor.rowcount:
            await self.interactions.sweep()

    async def tool_servers(self) -> list[dict[str, Any]]:
        def go() -> list[dict[str, Any]]:
            rows = []
            for row in self._conn().execute("SELECT * FROM tool_servers"):
                server = dict(row)
                for key in ("args", "environment"):
                    server[key] = json.loads(server[key])
                rows.append(server)
            return rows

        return await self._run(go)

    async def add_tool_server(self, server: dict[str, Any]) -> None:
        await self._run(
            lambda: self._conn().execute(
                "INSERT INTO tool_servers (id, name, url, token, transport, command, args, "
                "environment) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    server["id"],
                    server["name"],
                    server.get("url", ""),
                    server.get("token", ""),
                    server.get("transport", "http"),
                    server.get("command", ""),
                    json.dumps(server.get("args", [])),
                    json.dumps(server.get("environment", {})),
                ),
            )
        )

    async def delete_tool_server(self, server_id: str) -> None:
        await self._run(
            lambda: self._conn().execute("DELETE FROM tool_servers WHERE id = ?", (server_id,))
        )
        await self.interactions.sweep()

    async def folder_grants(self) -> list[dict[str, Any]]:
        return await self._run(
            lambda: [dict(row) for row in self._conn().execute("SELECT * FROM folder_grants")]
        )

    async def add_folder_grant(self, grant: dict[str, Any]) -> None:
        await self._run(
            lambda: self._conn().execute(
                "INSERT INTO folder_grants (id, name, path, identity, subject, writable) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                tuple(grant[k] for k in ("id", "name", "path", "identity", "subject", "writable")),
            )
        )

    async def delete_folder_grant(self, grant_id: str) -> None:
        await self._run(
            lambda: self._conn().execute("DELETE FROM folder_grants WHERE id = ?", (grant_id,))
        )

    async def setting(self, key: str) -> Any:
        def go() -> Any:
            r = self._conn().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return json.loads(r["value"]) if r is not None else None

        return await self._run(go)

    async def put_setting(self, key: str, value: Any) -> None:
        def go() -> None:
            if value is None:
                self._conn().execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                self._conn().execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value)),
                )

        await self._run(go)
