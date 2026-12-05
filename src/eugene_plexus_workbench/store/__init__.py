"""Where Workbench keeps people's chats, its sessions and its settings.

**One interface, SQLite behind it** (`workbench-v1.md` W8). Every read and
write goes through `Store` and its transactional `interactions` storage helper;
nothing outside storage code names a table. A Postgres store implements this interface
and nothing else changes. No migration tool: `SCHEMA_VERSION`, the statements
under it and `_MIGRATIONS` are the whole history, from `OLDEST_SCHEMA` (what
Workbench v0.1 wrote) on. A store older than that, or newer than this knows, is
refused and left as it is.

**A store is migrated in one transaction with its version, after a copy of it is
kept** (`workbench.sqlite3.schema-<N>.bak`, N the schema it was at): steps 6, 7 and
11 rewrite chats, so what was there is kept whole. A copy is never written over: a
store that has changed since the copy of its schema was kept (the older Workbench ran
again between two starts) gets the next free name, `.schema-<N>.1.bak` and so on, and
one that has not changed makes no second copy. A migration that fails changes
nothing, and `Store.open` raises with the cause; Workbench's lifespan serves a
degraded page naming it instead of crashing (`app.py`).

**One thread owns the connection.** SQLite is fast, but a write that waits
on the disk must not stall every stream on the event loop, so each call
runs on a single dedicated thread. One thread also serializes access, so
there is no lock to get wrong.

**Bytes are not here.** An attachment's name, type, size and owner are;
the file itself is under `files/` in the data directory (W7).

**A chat is a tree** (`workbench-answer-versions.md`). Each message names
the one it follows (`parent_id`); messages that follow the same one are
versions of each other, and one in each group is `chosen`. The **path**,
the chat as it is shown and sent, starts at the chosen first message and
follows each message's chosen version. Nothing in a chat is deleted but the
whole chat.

**Media is a person's bins** (`workbench-media-screens.md`, schema 7): one
`media` row per request a media screen sent, or per file brought in, and
its files under `files/` like an attachment's, with `media_id` in place of
`chat_id`. A media row and its files can be deleted on their own (M8).

**Memory is a person's notes** (`workbench-memory.md`, schema 10): short
notes the person wrote, each filtered by `owner` *in its own query* -- a
note that is not yours is a note that does not exist. A full-text index
over their words (FTS5, kept by triggers) finds what "forget ..." means.
Deleting a note is real: its row and its index entry go, the text of every
event in its log is nulled, and any chat's frozen copy of it is dropped.

**A document is read** (schema 11): a file row of a PDF, Word, Markdown, text,
CSV, HTML or code file carries `reading`, JSON saying how reading it went and
what the person chose to have read of it; the text itself is beside the original
on disk (`files.read_path_of`). A message's `sources` are a union, each with a
`kind`: `web` for a search's citation, `document` for a file sent with the answer.

**Saved documents are not here** (schema 12): a person's documents, their passages
and their search index are one SQLite file each (`knowledge/index.py`), so that
removing a document is one transaction and a damaged index never touches a chat.
What is here is what belongs with the chats: a message's `retrieval`, JSON saying
what searching the person's documents for that answer came to (the words searched
for, how many passages went, why none did), and `documents_prefs`, a person's own
settings for them.

**Folders** (schema 13): `document_folders` is the granted folders a person has pointed their
Documents at (MR7), each filtered by `owner` in its own query. What was read from them is not
here: those are documents in the person's own index, named by `folder:<grant id>/<path>`.

**Artifacts** (schema 15): a block of an answer the person changed, kept with every revision
(`artifacts.py`). `artifacts` names the message, the block (`digest`, the number of its first
revision's words) and its kind and title; `artifact_revisions` holds each revision's source,
numbered from 1 and never rewritten. They go with their chat.

**A removed person** (schema 28, row 7): `people.known_at` is when Eugene last said it has the
person; `removed_people` is each person it no longer has, hidden (`held`, `hidden`, `kept`) until
their data is deleted (`purging`, then `purged`, which keeps only the id, name and dates). Every
read of a person, a chat, a file or a media row leaves out a hidden person's (`_HIDDEN`). The
purge deletes every row `PERSON_TABLES` names, from the store and from every copy kept beside it
(`*.schema-N.bak`), and rewrites each file so no free page or log still holds their words.
`exports` is the log of every download of a person's data, and where each file is while it is
kept.

**Long chats** (schema 31, row 26): an answer keeps what its last request used and could hold
(`prompt_tokens`, `completion_tokens`, `cached_tokens`, `context_length`), whether the backend
said it dropped part of the prompt (`prompt_truncated`), and which summaries it was sent
(`summaries`, JSON). `chat_summaries` holds each summary of a run of a chat's messages: a new copy
of chat text, deleted with its chat, and with any branch delete that removes a message of its
run. The messages themselves are never changed.

**Skills** (schema 34, row 32): `skills` holds each skill's row (its files are under
`<data>/skills/`, `skills.py`), owned by a person's `sub` or by `install` for a skill the owner gave
everyone; `skill_off` is which of the install's skills a person turned off. The SQL is
`skills.SkillStore`'s, through this store's one thread.
"""

from __future__ import annotations

from pathlib import Path

from .. import collection_store
from ..agui_store import AGUIStore
from ..interaction_store import InteractionStore
from .chats import ChatsMixin, _choose, _drop_chat_from_answers
from .core import StoreBase
from .knowledge import KnowledgeMixin, _append_revision, _artifact_room
from .memory import MemoryMixin
from .memory_learning import MemoryLearningMixin
from .memory_servers import MemoryServersMixin
from .migrations import (
    _CONNECTION_NOTE_COLUMNS,
    _LEARNING_COLUMNS,
    _MEMORY_LEARNING_COLUMNS,
    _MEMORY_SCHEMA,
    _MEMORY_V2_COLUMNS,
    _MIGRATIONS,
    _NOTE_COLUMNS,
    _NOTES_FTS,
    _NOTES_TABLE,
    _PAST_CHATS_COLUMNS,
    _SCHEMA,
    LONG_CHATS_SCHEMA,
    OLDEST_SCHEMA,
    SCHEMA_VERSION,
    SKILLS_SCHEMA,
    _connections,
    _copies_of,
    _copy_name,
    _group_claims,
    _initialize_schema,
    _keep_backup,
    _learning,
    _linked_memory_server,
    _long_chats,
    _memory_extras,
    _memory_learning,
    _memory_servers,
    _memory_v2,
    _past_chats,
    _projects,
    _provenance,
    _removal,
    _same_bytes,
    _skills,
    _sources_get_kinds,
    _stored_version,
)
from .models import (
    _ARTIFACT_SELECT,
    _CHAT_FIELDS,
    _FOLDER_FIELDS,
    _HIDDEN,
    _JSON_FIELDS,
    _MEDIA_FIELDS,
    _MEDIA_JSON,
    _MESSAGE_FIELDS,
    _NOTE_LIST,
    CHATS_SERVER,
    DOCUMENTS_PREFS_DEFAULT,
    FORGOTTEN_CHAT,
    FORGOTTEN_RESULT,
    HIDDEN_STATES,
    MAX_NOTE_DOCUMENTS,
    MAX_TAGS,
    MEMORY_PREFS_DEFAULT,
    REMOVED_RESULT,
    REMOVED_STATES,
    ArtifactLimit,
    ArtifactRecord,
    AttachmentGone,
    Chat,
    ConnectionRecord,
    FileInUse,
    FileRecord,
    FolderRecord,
    MediaRow,
    MemoryFull,
    MemoryNote,
    Message,
    Person,
    Project,
    Revision,
    SessionRow,
    StaleRevision,
    StoreProblem,
    SummaryRow,
    TagListFull,
    _artifact,
    _chat,
    _connection,
    _encode,
    _encode_folder,
    _file,
    _folder_record,
    _groups,
    _json_or_none,
    _media,
    _message,
    _note,
    _project,
    _reading,
    _snapshot,
    _summary,
    _tag_list,
    interrupt_tools,
    note_key,
    path,
    public_cause,
    tag_key,
    versions,
)
from .projects import ProjectsMixin
from .purge import (
    _NULLED,
    _PERSON_SETTINGS,
    PERSON_TABLES,
    PURGE_ALLOWLIST,
    PURGE_DELEGATED_TABLES,
    PurgeMixin,
    _all_copies,
    _checkpoint,
    _purge_copy,
    _purge_rows,
    _rewrite,
)


class Store(
    ChatsMixin,
    ProjectsMixin,
    KnowledgeMixin,
    MemoryLearningMixin,
    MemoryServersMixin,
    MemoryMixin,
    PurgeMixin,
    StoreBase,
):
    """Every read and write Workbench makes, as methods. See the module."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.interactions = InteractionStore(self)
        self.agui = AGUIStore(self)
        #: Row 47: team knowledge and shared projects (`collection_store`).
        self.collections = collection_store.CollectionStore(self)


__all__ = [
    "CHATS_SERVER",
    "DOCUMENTS_PREFS_DEFAULT",
    "FORGOTTEN_CHAT",
    "FORGOTTEN_RESULT",
    "HIDDEN_STATES",
    "LONG_CHATS_SCHEMA",
    "MAX_NOTE_DOCUMENTS",
    "MAX_TAGS",
    "MEMORY_PREFS_DEFAULT",
    "OLDEST_SCHEMA",
    "PERSON_TABLES",
    "PURGE_ALLOWLIST",
    "PURGE_DELEGATED_TABLES",
    "REMOVED_RESULT",
    "REMOVED_STATES",
    "SCHEMA_VERSION",
    "SKILLS_SCHEMA",
    "_ARTIFACT_SELECT",
    "_CHAT_FIELDS",
    "_CONNECTION_NOTE_COLUMNS",
    "_FOLDER_FIELDS",
    "_HIDDEN",
    "_JSON_FIELDS",
    "_LEARNING_COLUMNS",
    "_MEDIA_FIELDS",
    "_MEDIA_JSON",
    "_MEMORY_LEARNING_COLUMNS",
    "_MEMORY_SCHEMA",
    "_MEMORY_V2_COLUMNS",
    "_MESSAGE_FIELDS",
    "_MIGRATIONS",
    "_NOTES_FTS",
    "_NOTES_TABLE",
    "_NOTE_COLUMNS",
    "_NOTE_LIST",
    "_NULLED",
    "_PAST_CHATS_COLUMNS",
    "_PERSON_SETTINGS",
    "_SCHEMA",
    "ArtifactLimit",
    "ArtifactRecord",
    "AttachmentGone",
    "Chat",
    "ConnectionRecord",
    "FileInUse",
    "FileRecord",
    "FolderRecord",
    "MediaRow",
    "MemoryFull",
    "MemoryNote",
    "Message",
    "Person",
    "Project",
    "Revision",
    "SessionRow",
    "StaleRevision",
    "Store",
    "StoreProblem",
    "SummaryRow",
    "TagListFull",
    "_all_copies",
    "_append_revision",
    "_artifact",
    "_artifact_room",
    "_chat",
    "_checkpoint",
    "_choose",
    "_connection",
    "_connections",
    "_copies_of",
    "_copy_name",
    "_drop_chat_from_answers",
    "_encode",
    "_encode_folder",
    "_file",
    "_folder_record",
    "_group_claims",
    "_groups",
    "_initialize_schema",
    "_json_or_none",
    "_keep_backup",
    "_learning",
    "_linked_memory_server",
    "_long_chats",
    "_media",
    "_memory_extras",
    "_memory_learning",
    "_memory_servers",
    "_memory_v2",
    "_message",
    "_note",
    "_past_chats",
    "_project",
    "_projects",
    "_provenance",
    "_purge_copy",
    "_purge_rows",
    "_reading",
    "_removal",
    "_rewrite",
    "_same_bytes",
    "_skills",
    "_snapshot",
    "_sources_get_kinds",
    "_stored_version",
    "_summary",
    "_tag_list",
    "interrupt_tools",
    "note_key",
    "path",
    "public_cause",
    "tag_key",
    "versions",
]
