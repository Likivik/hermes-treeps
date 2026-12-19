"""SQLite storage for hermes-treeps, in the host's sanctioned plugin-data dir.

WHY a database and not files: the old implementation stored a session's record
in one JSON file and the workspace's record in another, and every mutation was
a read-modify-write of a JSON document. Eight concurrent ``bind_session``
calls on one workspace lost four of them (the last writer won with a list it
had read before the others wrote). A row per binding with one transaction per
mutation removes the class of bug.

WHERE the file lives: ``<hermes home>/plugin-data/hermes-treeps/data.db``,
opened through the host's ``plugins.plugin_storage.plugin_db``. The plugin
install directory is git-pulled and deleted on update, so state must never
live there.

The module is import-safe without a Hermes install (CI runs the suite with
the stdlib alone): the host API is imported lazily and a plain sqlite file is
used as the fallback. ``HERMES_TREEPS_DB_PATH`` overrides the path, which is
how the tests stay out of the live database.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)

PLUGIN_NAME = "hermes-treeps"
DB_FILENAME = "data.db"

SCHEMA_VERSION = 7

# One lock for every multi-statement write. It is NEVER held across a
# subprocess call: those can take seconds, and a lock held that long would
# serialise every other session in the process.
#
# WHY the lock is still needed with per-thread connections: WAL allows many
# readers and ONE writer at a time. The lock is what keeps two writers in
# this process from colliding on that single writer slot (and from seeing
# "database is locked" instead of waiting).
_WRITE_LOCK = threading.RLock()

# ── one connection per THREAD ───────────────────────────────────────────────
#
# WHY: python's sqlite3 caches ONE prepared statement per (connection, sql)
# pair. Two threads executing on the SAME connection therefore clobber each
# other's statement state. The audit reproduced this on the live code:
# "sqlite3.InterfaceError: bad parameter or other API misuse" out of
# db.read_binding, reads that returned 0/2/14 rows for a five-row SELECT, and
# a read that returned ANOTHER workspace's row.
#
# WHY that was a security bug and not a flake: bind_session keys its INSERT
# on the record it just read, so a corrupted read became a corrupted WRITE -
# a session landed under a workspace it was never given, and one session was
# seen claimed by two workspaces at once. The gate catches that exception and
# fails OPEN, so an unbound session kept running gated tools (616 of 2667
# tool calls in the audit's control run; 0 with per-thread connections).
#
# The per-thread connection is held in thread-local storage. The module-level
# registry below records each connection's IDENTITY and the GENERATION it was
# opened in, so reset() can invalidate every connection in the process
# without ever closing one another thread is using.
_THREAD_LOCAL = threading.local()

# Identity + generation of every live connection, keyed by the owning
# THREAD OBJECT (not its ident: idents are reused, and a dead thread's
# entry would be inherited by an unrelated new thread). The registry holds
# IDs, not connections: a strong reference to the connection would keep a
# dead thread's file descriptor open forever.
_REGISTRY: dict[object, dict[str, Any]] = {}
_REGISTRY_LOCK = threading.RLock()

# Bumped by reset(). A connection opened in an older generation is stale:
# its owner closes it (and opens a fresh one) the next time it asks for a
# connection. Nobody closes another thread's connection - that is exactly
# what segfaulted the process.
_GENERATION = 0

# Serialises "open a connection + make sure the schema exists" so two
# threads opening the database at the same time cannot race the DDL.
_INIT_LOCK = threading.RLock()

# How long to wait for a lock that another process holds. SQLite's busy
# handler covers ordinary locking; the JOURNAL MODE change does NOT go
# through it, so that one gets an explicit retry loop (see _set_wal).
_BUSY_TIMEOUT_S = 30.0
_WAL_RETRIES = 60
_WAL_RETRY_DELAY_S = 0.1

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    repo        TEXT NOT NULL,
    slug        TEXT NOT NULL,
    path        TEXT NOT NULL DEFAULT '',
    vcs         TEXT NOT NULL DEFAULT 'jj',
    purpose     TEXT NOT NULL DEFAULT '',
    creator     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT '',
    last_synced TEXT,
    extra       TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (repo, slug)
);
CREATE INDEX IF NOT EXISTS workspaces_path_idx ON workspaces(path);
CREATE INDEX IF NOT EXISTS workspaces_slug_idx ON workspaces(slug);

CREATE TABLE IF NOT EXISTS bindings (
    session_id       TEXT PRIMARY KEY,
    mode             TEXT,
    repo             TEXT,
    slug             TEXT,
    path             TEXT,
    repo_id          TEXT NOT NULL DEFAULT '',
    title            TEXT,
    inherited_from   TEXT,
    inherited_at     TEXT,
    -- The lineage edge: the session that spawned this one, written once at
    -- subagent_start. It replaces three overlapping markers (payload.purpose,
    -- inherited_from, child_runs) as the source of truth for "is this a
    -- child?". See db.set_parent_edge.
    parent_session_id TEXT NOT NULL DEFAULT '',
    session_ended_at TEXT,
    updated_at       TEXT,
    extra            TEXT NOT NULL DEFAULT '{}',
    payload          TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS bindings_path_idx ON bindings(path);
CREATE INDEX IF NOT EXISTS bindings_parent_idx ON bindings(parent_session_id);

CREATE TABLE IF NOT EXISTS workspace_sessions (
    repo       TEXT NOT NULL,
    slug       TEXT NOT NULL,
    session_id TEXT NOT NULL,
    PRIMARY KEY (repo, slug, session_id)
);

-- History, not the live pointer: bindings stays one row per session (what it is
-- bound to NOW); memberships is append-only (every workspace it ever bound).
CREATE TABLE IF NOT EXISTS memberships (
    session_id  TEXT NOT NULL,
    repo        TEXT NOT NULL,
    slug        TEXT NOT NULL,
    first_bound TEXT NOT NULL DEFAULT '',
    last_bound  TEXT NOT NULL DEFAULT '',
    end_reason  TEXT NOT NULL DEFAULT 'bound',
    ended_at    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (session_id, repo, slug)
);
CREATE INDEX IF NOT EXISTS memberships_workspace_idx ON memberships(repo, slug);

CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_at TEXT
);

-- ── child lifecycle (v3) ────────────────────────────────────────────────────
--
-- WHY these tables exist: the plugin must tell the PARENT session, on its next
-- turn, which workspace a finished child used, whether that workspace is
-- clean, and how many unpushed commits it left. The host's subagent_start /
-- subagent_stop hooks give us the child's identity and the parent's, but
-- neither tells us which workspace the child was bound to - that lookup is
-- what these two tables make cheap and explicit.
--
-- child_runs: one row per child, written at subagent_start. It is the map
--   from a child session to its parent, so subagent_stop never has to guess
--   which parent a report belongs to (a reverse lookup over bindings is
--   ambiguous when a session id is reused).
--
-- child_reports: one row per child, written at subagent_stop and read once by
--   the parent's next prompt. The row is DELETED after it is delivered
--   (one-time delivery), so a stale report can never be shown twice.

CREATE TABLE IF NOT EXISTS child_runs (
    child_session_id TEXT PRIMARY KEY,
    child_subagent_id TEXT NOT NULL DEFAULT '',
    parent_session_id TEXT NOT NULL DEFAULT '',
    parent_turn_id   TEXT NOT NULL DEFAULT '',
    parent_subagent_id TEXT NOT NULL DEFAULT '',
    child_role       TEXT NOT NULL DEFAULT '',
    child_goal       TEXT NOT NULL DEFAULT '',
    started_at       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS child_runs_parent_idx ON child_runs(parent_session_id);

CREATE TABLE IF NOT EXISTS child_reports (
    child_session_id TEXT PRIMARY KEY,
    parent_session_id TEXT NOT NULL DEFAULT '',
    child_role       TEXT NOT NULL DEFAULT '',
    child_status     TEXT NOT NULL DEFAULT '',
    workspace_path   TEXT NOT NULL DEFAULT '',
    workspace_slug   TEXT NOT NULL DEFAULT '',
    workspace_repo   TEXT NOT NULL DEFAULT '',
    dirty            TEXT NOT NULL DEFAULT 'unknown',
    unpushed         INTEGER,
    created_at       TEXT NOT NULL DEFAULT '',
    -- WHY report_seq: the row is rewritten in place when the child is
    -- re-dispatched, so "delete by child id" can destroy a report that was
    -- never delivered. The sequence lets the delivery name the exact
    -- version it read - see V5_COLUMNS.
    report_seq       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS child_reports_parent_idx ON child_reports(parent_session_id);

-- ── child reclamation (v4) ───────────────────────────────────────────────────
--
-- WHY this table exists: when a delegated child's workspace is reclaimed
-- IMMEDIATELY (the child finished, so its tree is free), the work is not
-- thrown away - `jj workspace remove` snapshots the working copy into a
-- commit in the SHARED store, and that commit id is recorded HERE. This
-- table IS the index: jj never auto-gcs, so the commit stays reachable
-- through this row until a manual `jj gc --expire` evicts it.
--
-- WHY a table and not a column on `workspaces`: the workspace row is DELETED
-- on reclamation (the tree is gone), so the record of what its work turned
-- into has to live somewhere else. The primary key is (repo, slug): one
-- reclamation per child workspace, and a second reclamation of the same slug
-- is an idempotent no-op that does not overwrite the first snapshot.
CREATE TABLE IF NOT EXISTS child_reclaims (
    repo              TEXT NOT NULL,
    slug              TEXT NOT NULL,
    session_id        TEXT NOT NULL DEFAULT '',
    workspace_path    TEXT NOT NULL DEFAULT '',
    snapshot_commit_id TEXT NOT NULL DEFAULT '',
    was_dirty         INTEGER NOT NULL DEFAULT 0,
    reclaimed_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo, slug)
);
CREATE INDEX IF NOT EXISTS child_reclaims_snapshot_idx
    ON child_reclaims(snapshot_commit_id);

-- ── child capacity ledger (v5) ────────────────────────────────────────────────
--
-- WHY this table exists: the delegation gate must know how many delegated
-- children are LIVE before it can refuse an over-capacity delegate_task. The
-- host fires subagent_start / subagent_stop hooks, which are the only moments
-- a child's life is observable to a plugin; each start opens a row (with the
-- pid of the gateway process that wrote it, so a crashed gateway's rows can
-- be told from a live gateway's) and each stop stamps `ended_at`.
--
-- WHY `subagent_id` is UNIQUE and the upsert rewrites in place: a re-dispatched
-- child reuses its subagent id, so the second start must not stack a second
-- open row for the same child (it would be counted twice against the cap).
CREATE TABLE IF NOT EXISTS child_capacity (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    subagent_id      TEXT NOT NULL UNIQUE,
    child_session_id TEXT NOT NULL DEFAULT '',
    delegation_id    TEXT NOT NULL DEFAULT '',
    model            TEXT NOT NULL DEFAULT '',
    provider         TEXT NOT NULL DEFAULT '',
    gateway_pid      INTEGER NOT NULL DEFAULT 0,
    started_at       TEXT NOT NULL,
    ended_at         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS child_capacity_open_idx
    ON child_capacity(ended_at);

-- session_edges is NOT here: it lives in LATE_TABLES, because it must be
-- created on every open, not only when the schema version changes.
""""""
CREATE TABLE IF NOT EXISTS workspaces (
    repo        TEXT NOT NULL,
    slug        TEXT NOT NULL,
    path        TEXT NOT NULL DEFAULT '',
    vcs         TEXT NOT NULL DEFAULT 'jj',
    purpose     TEXT NOT NULL DEFAULT '',
    creator     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT '',
    last_synced TEXT,
    extra       TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (repo, slug)
);
CREATE INDEX IF NOT EXISTS workspaces_path_idx ON workspaces(path);
CREATE INDEX IF NOT EXISTS workspaces_slug_idx ON workspaces(slug);

CREATE TABLE IF NOT EXISTS bindings (
    session_id       TEXT PRIMARY KEY,
    mode             TEXT,
    repo             TEXT,
    slug             TEXT,
    path             TEXT,
    repo_id          TEXT NOT NULL DEFAULT '',
    title            TEXT,
    inherited_from   TEXT,
    inherited_at     TEXT,
    -- The lineage edge: the session that spawned this one, written once at
    -- subagent_start. It replaces three overlapping markers (payload.purpose,
    -- inherited_from, child_runs) as the source of truth for "is this a
    -- child?". See db.set_parent_edge.
    parent_session_id TEXT NOT NULL DEFAULT '',
    session_ended_at TEXT,
    updated_at       TEXT,
    extra            TEXT NOT NULL DEFAULT '{}',
    payload          TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS bindings_path_idx ON bindings(path);
CREATE INDEX IF NOT EXISTS bindings_parent_idx ON bindings(parent_session_id);

CREATE TABLE IF NOT EXISTS workspace_sessions (
    repo       TEXT NOT NULL,
    slug       TEXT NOT NULL,
    session_id TEXT NOT NULL,
    PRIMARY KEY (repo, slug, session_id)
);

-- History, not the live pointer: bindings stays one row per session (what it is
-- bound to NOW); memberships is append-only (every workspace it ever bound).
CREATE TABLE IF NOT EXISTS memberships (
    session_id  TEXT NOT NULL,
    repo        TEXT NOT NULL,
    slug        TEXT NOT NULL,
    first_bound TEXT NOT NULL DEFAULT '',
    last_bound  TEXT NOT NULL DEFAULT '',
    end_reason  TEXT NOT NULL DEFAULT 'bound',
    ended_at    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (session_id, repo, slug)
);
CREATE INDEX IF NOT EXISTS memberships_workspace_idx ON memberships(repo, slug);

CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_at TEXT
);

-- ── child lifecycle (v3) ────────────────────────────────────────────────────
--
-- WHY these tables exist: the plugin must tell the PARENT session, on its next
-- turn, which workspace a finished child used, whether that workspace is
-- clean, and how many unpushed commits it left. The host's subagent_start /
-- subagent_stop hooks give us the child's identity and the parent's, but
-- neither tells us which workspace the child was bound to - that lookup is
-- what these two tables make cheap and explicit.
--
-- child_runs: one row per child, written at subagent_start. It is the map
--   from a child session to its parent, so subagent_stop never has to guess
--   which parent a report belongs to (a reverse lookup over bindings is
--   ambiguous when a session id is reused).
--
-- child_reports: one row per child, written at subagent_stop and read once by
--   the parent's next prompt. The row is DELETED after it is delivered
--   (one-time delivery), so a stale report can never be shown twice.

CREATE TABLE IF NOT EXISTS child_runs (
    child_session_id TEXT PRIMARY KEY,
    child_subagent_id TEXT NOT NULL DEFAULT '',
    parent_session_id TEXT NOT NULL DEFAULT '',
    parent_turn_id   TEXT NOT NULL DEFAULT '',
    parent_subagent_id TEXT NOT NULL DEFAULT '',
    child_role       TEXT NOT NULL DEFAULT '',
    child_goal       TEXT NOT NULL DEFAULT '',
    started_at       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS child_runs_parent_idx ON child_runs(parent_session_id);

CREATE TABLE IF NOT EXISTS child_reports (
    child_session_id TEXT PRIMARY KEY,
    parent_session_id TEXT NOT NULL DEFAULT '',
    child_role       TEXT NOT NULL DEFAULT '',
    child_status     TEXT NOT NULL DEFAULT '',
    workspace_path   TEXT NOT NULL DEFAULT '',
    workspace_slug   TEXT NOT NULL DEFAULT '',
    workspace_repo   TEXT NOT NULL DEFAULT '',
    dirty            TEXT NOT NULL DEFAULT 'unknown',
    unpushed         INTEGER,
    created_at       TEXT NOT NULL DEFAULT '',
    -- WHY report_seq: the row is rewritten in place when the child is
    -- re-dispatched, so "delete by child id" can destroy a report that was
    -- never delivered. The sequence lets the delivery name the exact
    -- version it read - see V5_COLUMNS.
    report_seq       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS child_reports_parent_idx ON child_reports(parent_session_id);

CREATE TABLE IF NOT EXISTS child_reclaims (
    repo              TEXT NOT NULL,
    slug              TEXT NOT NULL,
    session_id        TEXT NOT NULL DEFAULT '',
    workspace_path    TEXT NOT NULL DEFAULT '',
    snapshot_commit_id TEXT NOT NULL DEFAULT '',
    was_dirty         INTEGER NOT NULL DEFAULT 0,
    reclaimed_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo, slug)
);
CREATE INDEX IF NOT EXISTS child_reclaims_snapshot_idx
    ON child_reclaims(snapshot_commit_id);
"""

# Tables added after v2. The schema script above creates them for a FRESH
# database; an EXISTING live database needs them created too, and it must
# happen WITHOUT rewriting the rows it already has.
#
# WHY an explicit list and not "run the whole SCHEMA again": the script is
# already idempotent (every statement is CREATE ... IF NOT EXISTS), but
# running it wholesale on every open would take the DDL lock on every
# connection. Listing the additions keeps the open path cheap and makes the
# migration auditable: this tuple IS the migration.
#
# WHY the statements are IF NOT EXISTS and the migration runs them
# UNCONDITIONALLY: two branches that both bumped the schema version would
# otherwise race for it - whichever landed second saw a version row that
# already said 3, skipped its own migration, and never created its table.
# The child-report branch and the child-reclamation branch both did exactly
# that. Running the CREATEs unconditionally makes the tables independent of
# the version row; only the SCHEMA_VERSION constant itself is a merge
# decision.
V3_TABLES = """
CREATE TABLE IF NOT EXISTS child_runs (
    child_session_id TEXT PRIMARY KEY,
    child_subagent_id TEXT NOT NULL DEFAULT '',
    parent_session_id TEXT NOT NULL DEFAULT '',
    parent_turn_id   TEXT NOT NULL DEFAULT '',
    parent_subagent_id TEXT NOT NULL DEFAULT '',
    child_role       TEXT NOT NULL DEFAULT '',
    child_goal       TEXT NOT NULL DEFAULT '',
    started_at       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS child_runs_parent_idx ON child_runs(parent_session_id);

CREATE TABLE IF NOT EXISTS child_reports (
    child_session_id TEXT PRIMARY KEY,
    parent_session_id TEXT NOT NULL DEFAULT '',
    child_role       TEXT NOT NULL DEFAULT '',
    child_status     TEXT NOT NULL DEFAULT '',
    workspace_path   TEXT NOT NULL DEFAULT '',
    workspace_slug   TEXT NOT NULL DEFAULT '',
    workspace_repo   TEXT NOT NULL DEFAULT '',
    dirty            TEXT NOT NULL DEFAULT 'unknown',
    unpushed         INTEGER,
    created_at       TEXT NOT NULL DEFAULT '',
    -- WHY report_seq: the row is rewritten in place when the child is
    -- re-dispatched, so "delete by child id" can destroy a report that was
    -- never delivered. The sequence lets the delivery name the exact
    -- version it read - see V5_COLUMNS.
    report_seq       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS child_reports_parent_idx ON child_reports(parent_session_id);

CREATE TABLE IF NOT EXISTS child_reclaims (
    repo              TEXT NOT NULL,
    slug              TEXT NOT NULL,
    session_id        TEXT NOT NULL DEFAULT '',
    workspace_path    TEXT NOT NULL DEFAULT '',
    snapshot_commit_id TEXT NOT NULL DEFAULT '',
    was_dirty         INTEGER NOT NULL DEFAULT 0,
    reclaimed_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo, slug)
);
CREATE INDEX IF NOT EXISTS child_reclaims_snapshot_idx
    ON child_reclaims(snapshot_commit_id);
"""

# v5: the child capacity ledger (see the comment block in SCHEMA above).
# Created for a fresh database by the schema script and for an EXISTING
# database by _migrate_to_current, unconditionally (same reasoning as
# V3_TABLES: IF NOT EXISTS keeps it free and idempotent, independent of the
# version row).
V5_TABLES = """
CREATE TABLE IF NOT EXISTS child_capacity (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    subagent_id      TEXT NOT NULL UNIQUE,
    child_session_id TEXT NOT NULL DEFAULT '',
    delegation_id    TEXT NOT NULL DEFAULT '',
    model            TEXT NOT NULL DEFAULT '',
    provider         TEXT NOT NULL DEFAULT '',
    gateway_pid      INTEGER NOT NULL DEFAULT 0,
    started_at       TEXT NOT NULL,
    ended_at         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS child_capacity_open_idx
    ON child_capacity(ended_at);
"""

# Tables that must exist on EVERY open, version gate or not.
#
# WHY separate from V5_TABLES: V5_TABLES runs inside _migrate_to_current, which
# only fires when user_version changes. A table added in a release that keeps
# the same version would therefore never be created on an install that had
# already migrated.
# The repo registry: one row per remote identity.
#
# WHY its own table and its own executescript: same reason as LATE_TABLES - a
# table added inside a versioned migration never reaches an install that already
# migrated. "WHERE the repo lives" (root/path) changes; the id does not.
REPO_TABLES = """
CREATE TABLE IF NOT EXISTS repos (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    root       TEXT NOT NULL DEFAULT '',
    path       TEXT NOT NULL DEFAULT '',
    vcs        TEXT NOT NULL DEFAULT 'jj',
    origin_url TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL DEFAULT '',
    last_seen  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS repos_name_idx ON repos(name);
CREATE INDEX IF NOT EXISTS repos_path_idx ON repos(path);
"""

# The membership ledger. Created for a fresh database by SCHEMA and for an
# EXISTING database on EVERY open (same reason as LATE_TABLES: a table added
# later must reach a database that already migrated). Append-only: nothing
# here ever deletes or rewrites history; an existing binding row seeds exactly
# one membership row, and no timestamp is invented beyond the row's own.
MEMBERSHIP_TABLES = """
CREATE TABLE IF NOT EXISTS memberships (
    session_id  TEXT NOT NULL,
    repo        TEXT NOT NULL,
    slug        TEXT NOT NULL,
    first_bound TEXT NOT NULL DEFAULT '',
    last_bound  TEXT NOT NULL DEFAULT '',
    end_reason  TEXT NOT NULL DEFAULT 'bound',
    ended_at    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (session_id, repo, slug)
);
CREATE INDEX IF NOT EXISTS memberships_workspace_idx ON memberships(repo, slug);
"""

LATE_TABLES = """
-- The lineage edge, in its own table.
--
-- WHY not a column on bindings: subagent_start fires BEFORE the child's
-- workspace (and therefore its binding) exists, so a column on a row that is
-- not there yet silently drops the edge. The edge is a fact about a session,
-- not a property of a workspace record, and it must be writable before the
-- record is.
CREATE TABLE IF NOT EXISTS session_edges (
    child_session_id  TEXT PRIMARY KEY,
    parent_session_id TEXT NOT NULL,
    created_at        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS session_edges_parent_idx
    ON session_edges(parent_session_id);
"""

# Columns added to a table that already exists in the live install.
#
# WHY an explicit list and not "run the whole SCHEMA again": a CREATE TABLE
# IF NOT EXISTS does NOT add a column to a table that is already there, so
# the CREATE-based migration cannot deliver a new column. These are the
# ALTER TABLE ADD COLUMN statements, and they are additive: SQLite's
# ADD COLUMN cannot drop or retype anything, so running it on the live
# database can never lose a row.
#
# WHY a new column at all (report_seq): the child's report row is keyed by
# child_session_id and REWRITTEN in place when the child is re-dispatched.
# The delivery side read the pending rows, then deleted "the rows for these
# child ids" - so a report that arrived between the read and the delete was
# destroyed WITHOUT EVER BEING DELIVERED. The sequence number lets the
# delete name the exact version it read: a rewrite bumps the sequence, the
# stale delete no longer matches, and the newer report survives to the
# parent's next turn.
V5_COLUMNS = (
    ("child_reports", "report_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("bindings", "parent_session_id", "TEXT NOT NULL DEFAULT ''"),
    ("bindings", "repo_id", "TEXT NOT NULL DEFAULT ''"),
)

# v6: creator-forever ownership on the workspace row. Set at creation for a
# minted tree; the bind path refuses any other session. Additive ADD COLUMN
# runs unconditionally on every open (same reasoning as V5_COLUMNS).
V6_COLUMNS = (
    ("workspaces", "creator", "TEXT NOT NULL DEFAULT ''"),
)

# The keys of a session record that get their own column. Everything else a
# caller stored (e.g. ``not_a_repo``) rides along in ``extra``.
# NOTE: parent_session_id is deliberately NOT here. The edge lives in
# session_edges, and listing a column that write_binding's INSERT does not name
# made the key vanish from both the column AND extra - the bug that left every
# post-restart child with no edge.
BINDING_COLUMNS = (
    "mode", "repo", "repo_id", "slug", "path", "title",
    "inherited_from", "inherited_at", "session_ended_at",
)

# The keys of a workspace record that get their own column.
WORKSPACE_COLUMNS = ("repo", "slug", "path", "vcs", "purpose", "creator", "created_at", "last_synced")


# ── where the database lives ─────────────────────────────────────────────────


def hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home  # type: ignore

        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()


def plugin_data_dir() -> Path:
    """``<hermes home>/plugin-data/hermes-treeps`` (created on demand).

    ``HERMES_TREEPS_PLUGIN_DATA_DIR`` overrides it (tests).
    """
    override = os.environ.get("HERMES_TREEPS_PLUGIN_DATA_DIR")
    if override:
        d = Path(override)
        d.mkdir(parents=True, exist_ok=True)
        return d
    try:
        from plugins.plugin_storage import plugin_data_dir as _host_dir  # type: ignore

        return Path(_host_dir(PLUGIN_NAME))
    except Exception:
        d = hermes_home() / "plugin-data" / PLUGIN_NAME
        d.mkdir(parents=True, exist_ok=True)
        return d


def db_path() -> Path:
    """The database file. ``HERMES_TREEPS_DB_PATH`` overrides it (tests).

    WHY a thread-local PIN comes first: a background thread (the child
    report thread) can outlive the code that scheduled it, and the
    environment it resolves when it gets there may no longer be the one its
    caller meant. :func:`pinned_path` lets the caller hand the thread the
    database it wants, for as long as the thread needs it - without a
    process-wide environment variable that another thread would race on.
    """
    pinned = getattr(_THREAD_LOCAL, "pinned_path", None)
    if pinned:
        return Path(pinned)
    override = os.environ.get("HERMES_TREEPS_DB_PATH")
    if override:
        return Path(override)
    return plugin_data_dir() / DB_FILENAME


@contextlib.contextmanager
def pinned_path(path: str | Path) -> Iterator[Path]:
    """Pin the database file for the CURRENT THREAD only.

    WHY this exists: the child report thread writes its report row into a
    database file its caller named, and then reclaims the child's workspace
    - which also touches the database (reading the workspace record,
    writing the reclaim row). Without a pin, that second half would resolve
    ``db_path()`` on its own and could land in a DIFFERENT database than the
    report - the exact leak the pinned-path write was invented to stop.

    WHY thread-local and not an environment variable: an env var is
    process-wide, so two threads reporting at the same time would fight
    over it and one would write into the other's database.

    WHY it is a context manager and not a plain setter: the pin must be
    released even when the body raises, or the thread would keep writing
    into a database nobody chose for it afterwards.
    """
    previous = getattr(_THREAD_LOCAL, "pinned_path", None)
    _THREAD_LOCAL.pinned_path = str(path)
    try:
        yield Path(path)
    finally:
        _THREAD_LOCAL.pinned_path = previous


def _env_override_active() -> bool:
    """True when the caller pinned the database location with an env var.

    WHY: ``db_path()`` honours BOTH ``HERMES_TREEPS_DB_PATH`` and
    ``HERMES_TREEPS_PLUGIN_DATA_DIR``, but the old ``connect()`` only
    checked the first one before calling the host's ``plugin_db()``. The
    host's ``plugin_db()`` ALWAYS resolves the LIVE data dir, so with only
    the data-dir override set, ``db_path()`` reported a tmp path while
    ``PRAGMA database_list`` showed
    ``/var/lib/hermes/.hermes/plugin-data/hermes-treeps/data.db``: the
    override did not isolate anything. Any override means "open this file
    directly".
    """
    return bool(
        os.environ.get("HERMES_TREEPS_DB_PATH")
        or os.environ.get("HERMES_TREEPS_PLUGIN_DATA_DIR")
    )


def _set_wal(conn: sqlite3.Connection) -> None:
    """Put the database in WAL mode, retrying while another process holds it.

    WHY the retry: changing the journal mode needs a brief exclusive lock
    and does NOT go through SQLite's busy handler, so two processes opening
    a FRESH database at the same time crashed with "database is locked" -
    a crash that ``timeout=30`` does not save. Retrying with a short sleep
    turns that race into a wait.
    """
    last: Exception | None = None
    for attempt in range(_WAL_RETRIES):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            last = exc
            time.sleep(_WAL_RETRY_DELAY_S)
    raise last if last is not None else sqlite3.OperationalError("could not set WAL mode")


def _host_connection(path: str) -> sqlite3.Connection | None:
    """Open the host's sanctioned database, or None to open it ourselves.

    WHY the host API is only used when NOTHING is overridden: the host's
    ``plugin_db()`` always resolves the LIVE plugin-data dir, so an
    override that still went through it would read and write the install
    the caller meant to stay out of. With any override set we open the
    requested file directly.

    WHY the retry: ``plugin_db()`` sets the journal mode itself, and that
    change does not go through SQLite's busy handler - two processes
    opening a FRESH database at the same time crash with "database is
    locked" there. Retrying turns the race into a wait.
    """
    last: Exception | None = None
    for _ in range(_WAL_RETRIES):
        try:
            from plugins.plugin_storage import plugin_db  # type: ignore

            conn = plugin_db(PLUGIN_NAME)
        except ImportError:
            return None
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            last = exc
            time.sleep(_WAL_RETRY_DELAY_S)
            continue
        # The host may resolve a different file than we asked for (a profile
        # switch, say). If it does, use OUR path instead: a connection to
        # the wrong file is worse than no connection at all.
        try:
            row = conn.execute("PRAGMA database_list").fetchone()
            opened = str(row[2]) if row is not None and len(row) > 2 else ""
        except Exception:
            opened = ""
        if opened and Path(opened) != Path(path):
            _close_quietly(conn)
            return None
        return conn
    if last is not None:
        raise last
    return None


def _migrate_to_current(conn: sqlite3.Connection) -> None:
    """Bring an EXISTING database up to ``SCHEMA_VERSION``, additively.

    WHY this exists: the schema script only runs for a FRESH database (the
    ``bindings`` table has to be absent). The live install's database already
    has it, so the tables added after v2 would never be created there and
    every child report or immediate reclamation would fail with "no such
    table".

    WHY it is safe to run on every open: every step only CREATEs a missing
    table or index. Nothing is dropped, retyped or rewritten, so opening an
    old database can never lose a live session's binding.

    WHY the CREATEs run UNCONDITIONALLY and not behind a version check: the
    statements are ``IF NOT EXISTS``, so running them is free and idempotent
    - and it makes the migration independent of the version row. Two
    branches that both bumped the schema version would otherwise race for
    it: whichever landed second saw a version row that already said 3,
    skipped its own migration, and never created its table. The child-report
    branch and the child-reclamation branch both did exactly that. Running
    the CREATEs unconditionally removes the coupling: every table is there
    after any open, whatever the version row says.

    WHY the failure is swallowed: a database that cannot be migrated (a
    read-only file, a locked disk) must not make every plugin call fail. The
    report code degrades to "no report" and the reclamation code to "could
    not record the snapshot" instead.
    """
    try:
        conn.executescript(V3_TABLES)
        conn.executescript(V5_TABLES)
        conn.commit()
        _add_missing_columns(conn)
        conn.commit()
    except Exception:
        logger.warning("plugin db migration failed; continuing on the old schema", exc_info=True)


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """Add the columns a newer release needs to an OLDER table.

    WHY this exists: the CREATE-based migration above cannot add a column to
    a table that already exists, and the live install's database predates
    every column added after v3. SQLite's ``ALTER TABLE ... ADD COLUMN`` is
    additive by construction - it cannot drop or retype a row - so this is
    safe to run on the live database.

    WHY the failure is swallowed per column: one missing column must not
    stop the others from being added, and a database that cannot be altered
    must still open.
    """
    for table, column, decl in (*V5_COLUMNS, *V6_COLUMNS):
        try:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        except Exception:
            logger.debug("could not inspect %s for the %s column", table, column, exc_info=True)
            continue
        if not cols:
            # The table itself does not exist yet (a fresh database): the
            # CREATE-based migration creates it with the column inline.
            continue
        if column in cols:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        except Exception:
            logger.warning("could not add the %s.%s column", table, column, exc_info=True)


def _open_connection(path: str) -> sqlite3.Connection:
    """Open a fresh connection to ``path`` with the schema in place.

    The schema is created BEFORE the connection is handed out, and the
    creation happens under ``_INIT_LOCK``: the old code published the
    connection and only then created the schema, so a concurrent reader
    could hit "no such table: bindings" on a database that existed for
    microseconds.
    """
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection | None = None
    if not _env_override_active():
        try:
            conn = _host_connection(path)
        except Exception:
            logger.debug("host plugin_db unavailable; using a local sqlite file", exc_info=True)
            conn = None
    if conn is None:
        conn = sqlite3.connect(path, check_same_thread=False, timeout=_BUSY_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    try:
        with _INIT_LOCK:
            # A long busy timeout: the host's connection defaults to five
            # seconds, which turns a busy database into "database is
            # locked" instead of a wait.
            conn.execute(f"PRAGMA busy_timeout={int(_BUSY_TIMEOUT_S * 1000)}")
            _set_wal(conn)
            conn.execute("PRAGMA foreign_keys=ON")
            # WHY the existence check instead of a "have I done this already"
            # flag: the database file can be replaced under us (a test
            # pointing at a fresh path, a profile switch), and then the
            # schema has to be created again.
            have = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='bindings'"
            ).fetchone()
            if have is None:
                conn.executescript(SCHEMA)
                conn.commit()
            else:
                # An EXISTING database (the live install, or one a test made
                # before this release): bring it forward ADDITIVELY. The
                # migration only ever CREATEs a missing table - it never
                # drops, rewrites or retypes a row - so opening an old
                # database can never lose a live session's binding.
                _migrate_to_current(conn)
            # ALWAYS, fresh and existing databases alike. The version gate
            # above only fires when user_version CHANGES, so a table added to
            # V5_TABLES in a release that keeps the same version never reaches
            # an install that already migrated - which is exactly how
            # session_edges was born missing on the live database.
            # CREATE TABLE IF NOT EXISTS is a no-op on the second open.
            conn.executescript(LATE_TABLES)
            conn.executescript(REPO_TABLES)
            conn.executescript(MEMBERSHIP_TABLES)
            try:
                _backfill_memberships(conn)
            except Exception:
                logger.warning("membership backfill failed; continuing", exc_info=True)
            conn.commit()
            # Record the version on the SAME connection, for fresh AND existing
            # databases alike: a future migration reads this row to decide what
            # to do, and an upgraded install must not look like a v1 database.
            row = conn.execute("SELECT value FROM kv WHERE key='schema_version'").fetchone()
            if row is None or str(row[0]) != str(SCHEMA_VERSION):
                _write_kv(conn, "schema_version", str(SCHEMA_VERSION))
                conn.commit()
    except Exception:
        # Never hand out a half-initialised connection.
        try:
            conn.close()
        except Exception:
            logger.debug("could not close a failed connection", exc_info=True)
        raise
    return conn


def connect_to(path: str | Path) -> sqlite3.Connection:
    """Open a connection to a SPECIFIC database file, bypassing ``db_path()``.

    WHY this exists: ``connect()`` resolves the path when it is called, so a
    background thread that outlives the code that scheduled it can resolve a
    DIFFERENT database than the one its caller meant. That is not
    hypothetical: the plugin's own tests point the database at a tmp dir with
    an environment override, and the override is undone when the test ends -
    so a report thread still running after that point resolved the LIVE
    database and wrote a row into it.

    So: the caller captures the path ONCE, while its environment is still
    what it meant, and the background thread is handed that path.

    The connection is NOT cached in thread-local storage and NOT registered
    for ``reset()``: it belongs to one caller, is closed by that caller, and
    must not be closed by anybody else (closing another thread's connection
    is exactly what segfaulted this process once).
    """
    return _open_connection(str(path))


@contextlib.contextmanager
def transaction_at(path: str | Path, commit: bool = True) -> Iterator[sqlite3.Connection]:
    """One write transaction against a SPECIFIC database file.

    The same contract as :func:`transaction`, but on a connection this
    caller owns. Use it from a background thread that must not re-resolve
    the database path.
    """
    conn = connect_to(path)
    try:
        with _WRITE_LOCK:
            try:
                yield conn
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    logger.debug("rollback failed", exc_info=True)
                raise
            else:
                if commit:
                    conn.commit()
                else:
                    conn.rollback()
    finally:
        _close_quietly(conn)


def connect() -> sqlite3.Connection:
    """This thread's connection to the plugin database.

    WHY one connection per thread: python's sqlite3 caches one prepared
    statement per (connection, sql) pair, so two threads sharing a
    connection clobber each other's statement state. That produced
    "bad parameter or other API misuse", reads that returned the wrong
    number of rows, and - because ``bind_session`` keys its INSERT on the
    record it just read - a session bound to the WRONG workspace. The gate
    swallows that exception and fails open, so it was a security hole.

    The connection is cached in thread-local storage and is therefore used
    by exactly one thread. WAL already allows many readers beside one
    writer, and ``_WRITE_LOCK`` keeps the writers serialised.
    """
    path = str(db_path())
    owner = threading.current_thread()
    with _REGISTRY_LOCK:
        generation = _GENERATION
        entry = _REGISTRY.get(owner)
        _prune_dead_threads()

    cached = getattr(_THREAD_LOCAL, "conn", None)
    if cached is not None:
        fresh = (
            entry is not None
            and entry["generation"] == generation
            and entry["path"] == path
            and entry["id"] == id(cached)
        )
        if fresh:
            return cached
        # Stale: reset() ran (or the path changed) since this connection was
        # opened. Close it HERE - this thread owns it, so nobody else can be
        # inside a statement on it - and open a fresh one.
        _close_quietly(cached)
        _THREAD_LOCAL.conn = None

    conn = _open_connection(path)
    with _REGISTRY_LOCK:
        _REGISTRY[owner] = {
            "id": id(conn),
            "generation": generation,
            "path": path,
            "thread": owner,
        }
    _THREAD_LOCAL.conn = conn
    return conn


def _prune_dead_threads() -> None:
    """Forget the registry entries of threads that have exited.

    WHY: the registry lives for the lifetime of the process, and a dead
    thread's entry would otherwise be inherited by an unrelated thread
    that reuses the same identifier.
    """
    for key in [
        k
        for k, v in _REGISTRY.items()
        if not v.get("thread") or not v["thread"].is_alive()
    ]:
        _REGISTRY.pop(key, None)


def _close_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        logger.debug("could not close the plugin db", exc_info=True)


def reset() -> None:
    """Invalidate every connection in the process.

    WHY this cannot close other threads' connections: the old
    implementation called ``conn.close()`` on the ONE shared connection
    while another thread was mid-statement on it, and CPython segfaulted
    the process (5/5 runs). Now every thread owns its connection, so
    ``reset()`` bumps the generation counter; each thread notices the
    change the next time it asks for a connection and reopens its own.
    Only the CALLING thread's connection is closed here - and it is closed
    by the thread that owns it, which is the only safe way to close it.
    """
    global _GENERATION
    with _REGISTRY_LOCK:
        _GENERATION += 1
    owner = threading.current_thread()
    cached = getattr(_THREAD_LOCAL, "conn", None)
    _THREAD_LOCAL.conn = None
    _close_quietly(cached)
    with _REGISTRY_LOCK:
        _REGISTRY.pop(owner, None)


@contextlib.contextmanager
def transaction(commit: bool = True) -> Iterator[sqlite3.Connection]:
    """One write transaction: commits on success, rolls back on any error.

    WHY a context manager: every mutating function used to do its writes
    and then ``conn.commit()`` with no rollback on the failure path. A
    function that raised half-way through left a DIRTY transaction on the
    connection, and the NEXT unrelated commit published the half-write (a
    changed ``purpose`` and the session rows gone). A transaction that
    always ends in commit-or-rollback removes that class of bug, and
    guarantees no function leaves the connection in a transaction.

    ``commit=False`` rolls back on success too - that is what a dry run
    needs: it must SEE what it would do without publishing any of it.
    """
    conn = connect()
    with _WRITE_LOCK:
        try:
            yield conn
        except BaseException:
            # Roll back on ANY failure, including a KeyboardInterrupt: a
            # half-written transaction must never survive this block.
            try:
                conn.rollback()
            except Exception:
                logger.debug("rollback failed", exc_info=True)
            raise
        else:
            if commit:
                conn.commit()
            else:
                conn.rollback()


# ── kv helpers (tokens, caches, markers) ─────────────────────────────────────


def record_repo(ident: str, *, name: str, root: str, path: str, vcs: str, origin_url: str) -> None:
    """Upsert one registry row. Never raises - a registry write is not load-bearing."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with transaction() as conn:
            conn.execute(
                "INSERT INTO repos(id, name, root, path, vcs, origin_url, first_seen, last_seen)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET name=excluded.name, root=excluded.root,"
                " path=excluded.path, vcs=excluded.vcs, origin_url=excluded.origin_url,"
                " last_seen=excluded.last_seen",
                (ident, name, root, path, vcs, origin_url, now, now),
            )
    except Exception:
        logger.debug("repo registry: could not record %s", ident, exc_info=True)


def _repo_dict(row) -> dict[str, Any]:
    return {k: row[k] for k in ("id", "name", "root", "path", "vcs", "origin_url",
                                "first_seen", "last_seen")}


def repo_by_id(ident: str) -> dict[str, Any] | None:
    with connect() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM repos WHERE id=?", (ident,)).fetchone()
    return _repo_dict(row) if row else None


def repo_by_path(path: str) -> dict[str, Any] | None:
    """The identity currently living at ``path``, newest registration first.

    WHY ORDER BY: after a swap the path has TWO rows (the old id keeps its
    history, the new one is added). The newest is what is on disk now.
    """
    with connect() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM repos WHERE path=? ORDER BY last_seen DESC LIMIT 1", (str(path),)
        ).fetchone()
    return _repo_dict(row) if row else None


def repo_rows() -> list[dict[str, Any]]:
    with connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM repos ORDER BY name, root").fetchall()
    return [_repo_dict(r) for r in rows]


def kv_keys(prefix: str = "") -> list[str]:
    """Every kv key, or those starting with ``prefix``. Read-only."""
    with connect() as conn:
        rows = conn.execute("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall()
    return [r[0] for r in rows]


def get_kv(key: str, default: str | None = None) -> str | None:
    conn = connect()
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    return str(row[0])


def set_kv(key: str, value: str) -> None:
    with transaction() as conn:
        _write_kv(conn, key, value)


def get_kv_in(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    """The kv value, read on an EXISTING connection.

    WHY this exists: a read-then-write pair must be atomic, and the
    read has to happen on the SAME connection (and inside the same
    transaction) as the write. Reading through :func:`get_kv` opens its
    own connection, so the value it returned could already be stale by
    the time the write landed.
    """
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    return str(row[0])


def _write_kv(conn: sqlite3.Connection, key: str, value: str) -> None:
    """The kv upsert, on a given connection.

    WHY it is separate: schema creation has to record the schema version
    on the SAME connection it created the schema on, and it must not call
    ``set_kv()`` while holding ``_INIT_LOCK`` - that would take the locks
    in the opposite order to ``transaction()`` (``_WRITE_LOCK`` then
    ``_INIT_LOCK``) and deadlock two threads against each other.
    """
    conn.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
    )


def get_kv_json(key: str, default: Any = None) -> Any:
    raw = get_kv(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except Exception:
        logger.warning("kv %s is not valid JSON; ignoring", key)
        return default


def set_kv_json(key: str, value: Any) -> None:
    set_kv(key, json.dumps(value, sort_keys=True))


# ── membership ledger (append-only history, distinct from the pointer) ──────
#
# ``bindings`` is currentlyBound: one row per session, overwritten on rebind.
# ``memberships`` is belongsTo: one row per (session, repo, slug) ever bound,
# never deleted. Its end_reason records why the membership stopped being live:
# bound / detached / ended-delete / ended-prune / ended-archive / retired.

MEMBERSHIP_END_REASONS = (
    "bound", "detached", "ended-delete", "ended-prune", "ended-archive", "retired",
)


def membership_end_reason(reason: Any, *, default: str = "ended-delete") -> str:
    """Map a session-end/retire reason onto the membership end-reason vocabulary."""
    r = str(reason or "").strip().lower()
    if r in MEMBERSHIP_END_REASONS:
        return r
    if r in ("retire", "retired"):
        return "retired"
    if r in ("detach", "detached"):
        return "detached"
    if r in ("delete", "prune", "archive"):
        return f"ended-{r}"
    return default


def _now_membership_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _backfill_memberships(conn: sqlite3.Connection) -> None:
    """Seed one membership row per existing binding row. Idempotent.

    Only data already present in ``bindings`` is used: first_bound/last_bound
    come from that row's updated_at (or ended_at), never a fabricated date,
    and an existing membership row is never rewritten.
    """
    rows = conn.execute(
        "SELECT session_id, repo, slug, updated_at, session_ended_at, extra, payload FROM bindings"
    ).fetchall()
    for r in rows:
        sid = str(r["session_id"] or "")
        repo = str(r["repo"] or "")
        slug = str(r["slug"] or "")
        if not sid or not repo or not slug:
            continue
        if conn.execute(
            "SELECT 1 FROM memberships WHERE session_id=? AND repo=? AND slug=?",
            (sid, repo, slug),
        ).fetchone():
            continue
        when = str(r["updated_at"] or "")
        ended = str(r["session_ended_at"] or "")
        end_reason = "bound"
        ended_at = ""
        if ended:
            reason_txt = ""
            for col in ("payload", "extra"):
                try:
                    data = json.loads(r[col] or "{}")
                except Exception:
                    data = {}
                if isinstance(data, dict) and data.get("session_end_reason"):
                    reason_txt = str(data["session_end_reason"])
                    break
            end_reason = membership_end_reason(reason_txt)
            ended_at = ended
            if not when:
                when = ended
        conn.execute(
            "INSERT OR IGNORE INTO memberships"
            "(session_id, repo, slug, first_bound, last_bound, end_reason, ended_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (sid, repo, slug, when, when, end_reason, ended_at),
        )


def _record_membership_conn(
    conn: sqlite3.Connection, session_id: str, repo: str, slug: str, when: str
) -> None:
    conn.execute(
        "INSERT INTO memberships"
        "(session_id, repo, slug, first_bound, last_bound, end_reason, ended_at)"
        " VALUES(?,?,?,?,?,?,?)"
        " ON CONFLICT(session_id, repo, slug) DO UPDATE SET"
        " last_bound=CASE WHEN excluded.last_bound <> '' THEN excluded.last_bound ELSE memberships.last_bound END,"
        " end_reason='bound', ended_at=''",
        (session_id, repo, slug, when, when, "bound", ""),
    )


def record_membership(session_id: str, repo: str, slug: str, *, when: str = "") -> None:
    """Append (or re-open) a membership row with end_reason='bound'."""
    sid, repo, slug = str(session_id or ""), str(repo or ""), str(slug or "")
    if not sid or not repo or not slug:
        return
    stamp = when or _now_membership_stamp()
    with transaction() as conn:
        _record_membership_conn(conn, sid, repo, slug, stamp)


def detach_membership(repo: str, slug: str, session_id: str, *, when: str = "") -> None:
    """Move a creator link to the ledger: stamp 'detached', never delete the row."""
    repo, slug, sid = str(repo or ""), str(slug or ""), str(session_id or "")
    if not repo or not slug or not sid:
        return
    stamp = when or _now_membership_stamp()
    with transaction() as conn:
        row = conn.execute(
            "SELECT 1 FROM memberships WHERE session_id=? AND repo=? AND slug=?",
            (sid, repo, slug),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO memberships"
                "(session_id, repo, slug, first_bound, last_bound, end_reason, ended_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (sid, repo, slug, stamp, stamp, "detached", stamp),
            )
        else:
            conn.execute(
                "UPDATE memberships SET end_reason='detached', ended_at=?"
                " WHERE session_id=? AND repo=? AND slug=? AND end_reason='bound'",
                (stamp, sid, repo, slug),
            )


def end_memberships_for_session(session_id: str, reason: Any = "", *, when: str = "") -> None:
    """Stamp the session's still-active membership rows with ended-<why>."""
    sid = str(session_id or "")
    if not sid:
        return
    stamp = when or _now_membership_stamp()
    er = membership_end_reason(reason)
    with transaction() as conn:
        conn.execute(
            "UPDATE memberships SET end_reason=?, ended_at=?"
            " WHERE session_id=? AND end_reason='bound'",
            (er, stamp, sid),
        )


def end_memberships_for_workspace(repo: str, slug: str, reason: Any = "retired", *, when: str = "") -> None:
    """Stamp every membership row of a workspace when the tree is retired."""
    repo, slug = str(repo or ""), str(slug or "")
    if not repo or not slug:
        return
    stamp = when or _now_membership_stamp()
    er = membership_end_reason(reason, default="retired")
    with transaction() as conn:
        conn.execute(
            "UPDATE memberships SET end_reason=?, ended_at=?"
            " WHERE repo=? AND slug=? AND end_reason <> ?",
            (er, stamp, repo, slug, er),
        )


def list_memberships(
    *, session_id: str | None = None, repo: str | None = None, slug: str | None = None
) -> list[dict[str, Any]]:
    """The append-only membership ledger, optionally filtered."""
    clauses: list[str] = []
    args: list[Any] = []
    if session_id is not None:
        clauses.append("session_id=?")
        args.append(str(session_id))
    if repo is not None:
        clauses.append("repo=?")
        args.append(str(repo))
    if slug is not None:
        clauses.append("slug=?")
        args.append(str(slug))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = connect()
    rows = conn.execute(
        "SELECT session_id, repo, slug, first_bound, last_bound, end_reason, ended_at"
        f" FROM memberships{where} ORDER BY first_bound, repo, slug, session_id",
        args,
    ).fetchall()
    return [
        {
            "session_id": str(r["session_id"]),
            "repo": str(r["repo"]),
            "slug": str(r["slug"]),
            "first_bound": str(r["first_bound"] or ""),
            "last_bound": str(r["last_bound"] or ""),
            "end_reason": str(r["end_reason"] or ""),
            "ended_at": str(r["ended_at"] or ""),
        }
        for r in rows
    ]


def read_membership(session_id: str, repo: str, slug: str) -> dict[str, Any] | None:
    rows = list_memberships(session_id=session_id, repo=repo, slug=slug)
    return rows[0] if rows else None


# ── session records (the old state/<sid>.json) ───────────────────────────────


def read_binding(session_id: str) -> dict[str, Any] | None:
    """The session record, or None when the session has none."""
    conn = connect()
    row = conn.execute("SELECT * FROM bindings WHERE session_id=?", (session_id,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"] or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    extra = {}
    try:
        extra = json.loads(row["extra"] or "{}")
    except Exception:
        extra = {}
    if isinstance(extra, dict):
        for k, v in extra.items():
            payload.setdefault(k, v)
    # repo_id lives ONLY in a column (it is derived, never part of the payload
    # callers write), so surface it for readers. Other columns stay out of the
    # record on purpose: inherited_from present-but-empty was a real bug once.
    payload.setdefault("repo_id", row["repo_id"])
    payload["session_id"] = row["session_id"]
    payload["updated_at"] = row["updated_at"]
    return payload


def write_binding(session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Replace a session record. One transaction, one write.

    Rebind/rewrite safety (TODO 12): a fresh state dict has no
    ``session_ended_at``, so the old upsert silently cleared an existing end
    stamp and its reason. The stamp survives unless the new write explicitly
    supplies its own non-empty ``session_ended_at`` (which supersedes both the
    stamp and, unless also supplied, the old reason).
    """
    payload = dict(payload)
    payload.setdefault("session_id", session_id)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload["updated_at"] = now
    with transaction() as conn:
        row = conn.execute("SELECT * FROM bindings WHERE session_id=?", (session_id,)).fetchone()
        old: dict[str, Any] = {}
        if row is not None:
            for col in ("payload", "extra"):
                try:
                    data = json.loads(row[col] or "{}")
                except Exception:
                    data = {}
                if isinstance(data, dict):
                    for k, v in data.items():
                        old.setdefault(k, v)
        old_end = str(old.get("session_ended_at") or (row["session_ended_at"] if row is not None else "") or "").strip()
        old_reason = str(old.get("session_end_reason") or "").strip()
        if "session_ended_at" in payload and not str(payload.get("session_ended_at") or "").strip():
            # Explicit supersede-with-empty: the caller is clearing the stamp.
            payload["session_ended_at"] = None
            if "session_end_reason" not in payload:
                payload["session_end_reason"] = None
        explicit_end = bool(str(payload.get("session_ended_at") or "").strip())
        explicit_reason = bool(str(payload.get("session_end_reason") or "").strip())
        if not explicit_end and old_end and "session_ended_at" not in payload:
            payload["session_ended_at"] = old_end
            if not explicit_reason and old_reason:
                payload["session_end_reason"] = old_reason
        extra = {k: v for k, v in payload.items() if k not in BINDING_COLUMNS and k not in ("session_id", "updated_at")}
        conn.execute(
            "INSERT INTO bindings(session_id, mode, repo, slug, path, title, inherited_from,"
            " inherited_at, session_ended_at, updated_at, repo_id, extra, payload)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(session_id) DO UPDATE SET mode=excluded.mode,"
            " repo_id=excluded.repo_id, repo=excluded.repo,"
            " slug=excluded.slug, path=excluded.path, title=excluded.title,"
            " inherited_from=excluded.inherited_from, inherited_at=excluded.inherited_at,"
            " session_ended_at=excluded.session_ended_at, updated_at=excluded.updated_at,"
            " extra=excluded.extra, payload=excluded.payload",
            (
                session_id,
                payload.get("mode"),
                payload.get("repo"),
                payload.get("slug"),
                payload.get("path"),
                payload.get("title"),
                payload.get("inherited_from"),
                payload.get("inherited_at"),
                payload.get("session_ended_at"),
                payload["updated_at"],
                str(payload.get("repo_id") or ""),
                json.dumps(extra, sort_keys=True),
                json.dumps(payload, sort_keys=True),
            ),
        )
        # ── ledger: history of every (session, repo, slug) ever bound ──────
        new_repo = str(payload.get("repo") or "")
        new_slug = str(payload.get("slug") or "")
        new_mode = str(payload.get("mode") or "")
        old_repo = str(row["repo"] or "") if row is not None else ""
        old_slug = str(row["slug"] or "") if row is not None else ""
        old_mode = str(row["mode"] or "") if row is not None else ""
        if (
            old_mode in ("repo", "external")
            and old_repo and old_slug
            and (old_repo, old_slug) != (new_repo, new_slug)
        ):
            conn.execute(
                "UPDATE memberships SET end_reason='detached', ended_at=?"
                " WHERE session_id=? AND repo=? AND slug=? AND end_reason='bound'",
                (now, session_id, old_repo, old_slug),
            )
        if new_mode in ("repo", "external") and new_repo and new_slug:
            _record_membership_conn(conn, session_id, new_repo, new_slug, now)
        ended = str(payload.get("session_ended_at") or "").strip()
        if ended:
            er = membership_end_reason(payload.get("session_end_reason"))
            conn.execute(
                "UPDATE memberships SET end_reason=?, ended_at=?"
                " WHERE session_id=? AND end_reason='bound'",
                (er, ended, session_id),
            )
    return payload


def delete_binding(session_id: str) -> bool:
    """Drop a session record and its claim on any workspace. True when one existed.

    WHY the join row goes too: `forget()` used to delete only the binding, so
    the workspace kept listing the session in `sessions` and `retire()` refused
    it forever with "bound session(s) still live" - a ghost with no binding,
    no record and no way to clear it from the workspace.
    """
    with transaction() as conn:
        cur = conn.execute("DELETE FROM bindings WHERE session_id=?", (session_id,))
        conn.execute("DELETE FROM workspace_sessions WHERE session_id=?", (session_id,))
        return cur.rowcount > 0


# ── lineage: one edge ────────────────────────────────────────────────────────
#
# WHY one column and not three markers: child-ness used to be recorded by three
# different writers in three different places - a payload purpose label on the
# workspace, an inherited_from field on the session, and a child_runs row from
# the delegation hook. They disagreed (186 / 190 / 230 on live data), so every
# reader had to guess. The edge below is written once, at subagent_start, and
# everything else derives from it.
#
# The fallbacks in parent_of() are TRANSITIONAL: they keep old rows answerable
# until db.fill_parent_edges() has run. Remove them once the fill is done.

def set_parent_edge(child_session_id: str, parent_session_id: str) -> bool:
    """Record that ``child_session_id`` was spawned by ``parent_session_id``.

    Set-once: the first writer wins, so a re-dispatch or a second hook firing
    cannot rewrite history. Returns True only when this call created the edge.

    Works with no binding and no workspace record: subagent_start fires before
    the child has either, which is exactly why the edge lives in its own table
    instead of a column on bindings.
    """
    if not child_session_id or not parent_session_id or child_session_id == parent_session_id:
        return False
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO session_edges(child_session_id, parent_session_id, created_at)"
            " VALUES(?,?,?) ON CONFLICT(child_session_id) DO NOTHING",
            (child_session_id, parent_session_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        )
        return (cur.rowcount or 0) > 0


# ONE precedence, used by every reader below. It used to differ between
# parent_of() and child_session_map(), which meant the fill could bake in a
# different answer than the one a reader computed. Keep this order only.
#   1. session_edges          - the edge, written at subagent_start
#   2. bindings.parent_session_id - rows filled before the table existed
#   3. child_runs             - the delegation ledger
#   4. bindings.inherited_from - handover
#   5. payload purpose "child:<parent>" - the workspace label

def _parent_lookup(conn: sqlite3.Connection) -> dict[str, str]:
    """Every known child -> parent, resolved in the documented order."""
    out: dict[str, str] = {}

    def put(child: str, parent: str, *, overwrite: bool) -> None:
        child, parent = str(child or ""), str(parent or "")
        if not child or not parent:
            return
        if overwrite or child not in out:
            out[child] = parent

    # 5 first, then 4, 3, 2, 1 - so the strongest source lands last and wins.
    for sid, payload in conn.execute("SELECT session_id, payload FROM bindings").fetchall():
        try:
            raw = str((json.loads(payload or "{}") or {}).get("purpose") or "")
        except Exception:
            raw = ""
        if raw.startswith("child:"):
            put(sid, raw.split(":", 1)[1], overwrite=True)
    for sid, inherited in conn.execute(
        "SELECT session_id, inherited_from FROM bindings WHERE COALESCE(inherited_from,'') <> ''"
    ).fetchall():
        put(sid, inherited, overwrite=True)
    for child, parent in conn.execute("SELECT child_session_id, parent_session_id FROM child_runs").fetchall():
        put(child, parent, overwrite=True)
    for sid, parent in conn.execute(
        "SELECT session_id, parent_session_id FROM bindings WHERE COALESCE(parent_session_id,'') <> ''"
    ).fetchall():
        put(sid, parent, overwrite=True)
    for child, parent in conn.execute("SELECT child_session_id, parent_session_id FROM session_edges").fetchall():
        put(child, parent, overwrite=True)
    return out


def parent_of(session_id: str) -> str:
    """The session that spawned ``session_id``, or '' when nothing did.

    Reads the edge table first (see _parent_lookup for the full order). It
    answers a relationship question only - never "is this tree reclaimable".
    """
    if not session_id:
        return ""
    with transaction() as conn:
        row = conn.execute(
            "SELECT parent_session_id FROM session_edges WHERE child_session_id = ?", (session_id,)
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        return _parent_lookup(conn).get(session_id, "")


def is_child_session(session_id: str) -> bool:
    """True when another session spawned this one. Never says "reclaimable"."""
    return bool(parent_of(session_id))


def child_session_map() -> dict[str, str]:
    """Every child session this install knows, mapped to its parent."""
    with transaction() as conn:
        return _parent_lookup(conn)


def fill_parent_edges(apply: bool = False) -> dict[str, int]:
    """Copy the legacy markers into the edge table, once.

    Idempotent: rows that already have an edge are not candidates, and the
    insert is ON CONFLICT DO NOTHING, so a second run reports 0.
    """
    with transaction() as conn:
        known = _parent_lookup(conn)
        have = {r[0] for r in conn.execute("SELECT child_session_id FROM session_edges").fetchall()}
        todo = [(c, p) for c, p in known.items() if c not in have]
        if apply:
            for child, parent in todo:
                conn.execute(
                    "INSERT INTO session_edges(child_session_id, parent_session_id, created_at)"
                    " VALUES(?,?,?) ON CONFLICT(child_session_id) DO NOTHING",
                    (child, parent, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                )
    return {"candidates": len(todo), "applied": len(todo) if apply else 0}


def prune_child_history(older_than_days: int = 14) -> dict[str, int]:
    """Drop old child bookkeeping. Returns what was removed.

    WHAT is pruned: ``child_runs`` rows and ``child_reclaims`` rows **without a
    snapshot commit**.

    WHY ``child_reclaims`` is not prunable as a class: this table IS the index
    to the snapshot commits of reclaimed children - ``record_child_reclaim``
    says so outright ("this row IS that index"), and nothing else maps a
    reclaimed child to the commit that holds its work. jj never auto-gcs, so
    the commit survives - but with the row gone nothing can find it any more,
    and a later jj gc is free to evict it. A row that names a commit therefore
    stays forever, or until someone verifies the commit is pushed.

    Live 2026-12-01: 193 reclaim rows, 6 with a commit id.
    """
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - older_than_days * 86400))
    counts = {"child_runs": 0, "child_reclaims": 0}
    with transaction() as conn:
        counts["child_runs"] = int(
            conn.execute(
                "DELETE FROM child_runs WHERE COALESCE(started_at, '') <> '' AND started_at < ?",
                (cutoff,),
            ).rowcount
            or 0
        )
        counts["child_reclaims"] = int(
            conn.execute(
                "DELETE FROM child_reclaims"
                " WHERE COALESCE(snapshot_commit_id, '') = ''"
                "   AND COALESCE(reclaimed_at, '') <> '' AND reclaimed_at < ?",
                (cutoff,),
            ).rowcount
            or 0
        )
    return counts


def prune_workspaceless_bindings(older_than_days: int = 1) -> int:
    """Drop session rows that never claimed a workspace. Returns rows deleted.

    WHY: a cron or chat-only session hits the gate, gets a binding row so the
    session has somewhere to record its mode, and then never fires
    ``on_session_finalize``. Those rows claim no path, so they pin no tree and
    every liveness check ignores them - but one per cron run accumulates
    forever, and a table full of sessions that will never end is how "live"
    stops meaning anything. Deleting them cannot lose state: a row with no
    path has nothing to point at.
    """
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - older_than_days * 86400))
    with transaction() as conn:
        cur = conn.execute(
            "DELETE FROM bindings WHERE COALESCE(slug, '') = '' AND COALESCE(updated_at, '') < ?",
            (cutoff,),
        )
        return cur.rowcount


def workspace_key(record: dict[str, Any]) -> tuple[str, str]:
    repo = str(record.get("repo") or "")
    slug = str(record.get("slug") or "")
    return repo, slug


# ── child lifecycle rows (v3) ───────────────────────────────────────────────
#
# WHY a dedicated row per child rather than a kv blob: the stop side has to
# look the child up by its session id, and a kv blob would mean reading and
# rewriting one JSON document per child - the exact read-modify-write race
# this module's own docstring says cost four of eight concurrent binds.


def write_child_run(
    child_session_id: str,
    parent_session_id: str,
    *,
    child_subagent_id: str = "",
    parent_turn_id: str = "",
    parent_subagent_id: str = "",
    child_role: str = "",
    child_goal: str = "",
) -> None:
    """Record a child run: which child, which parent.

    Idempotent on ``child_session_id``: a re-dispatched child overwrites its
    own row instead of accumulating duplicates.
    """
    with transaction() as conn:
        conn.execute(
            "INSERT INTO child_runs(child_session_id, child_subagent_id, parent_session_id,"
            " parent_turn_id, parent_subagent_id, child_role, child_goal, started_at)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(child_session_id) DO UPDATE SET child_subagent_id=excluded.child_subagent_id,"
            " parent_session_id=excluded.parent_session_id, parent_turn_id=excluded.parent_turn_id,"
            " parent_subagent_id=excluded.parent_subagent_id, child_role=excluded.child_role,"
            " child_goal=excluded.child_goal, started_at=excluded.started_at",
            (
                child_session_id,
                child_subagent_id,
                parent_session_id,
                parent_turn_id,
                parent_subagent_id,
                child_role,
                child_goal,
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )


def read_child_run(child_session_id: str) -> dict[str, Any] | None:
    """The child's run row, or None when the start side never ran."""
    if not child_session_id:
        return None
    conn = connect()
    row = conn.execute(
        "SELECT * FROM child_runs WHERE child_session_id=?", (child_session_id,)
    ).fetchone()
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def write_child_report(
    child_session_id: str,
    parent_session_id: str,
    *,
    child_role: str = "",
    child_status: str = "",
    workspace_path: str = "",
    workspace_slug: str = "",
    workspace_repo: str = "",
    dirty: str = "unknown",
    unpushed: int | None = None,
) -> None:
    """Record the child's end state, keyed by the child.

    LAST STATE WINS: the row is keyed by ``child_session_id``, so a child that
    stops twice (or is re-dispatched under the same session id) overwrites
    its own earlier report instead of showing the parent two lines about the
    same child.

    WHY ``report_seq`` is bumped on every write: the row is overwritten IN
    PLACE, so a delivery that read the old version cannot tell it apart from
    the new one by id alone. Bumping the sequence on each write lets the
    delivery name the exact version it read - so a report rewritten between
    the read and the delete is NOT deleted, and the parent still gets it.
    """
    with transaction() as conn:
        conn.execute(
            "INSERT INTO child_reports(child_session_id, parent_session_id, child_role,"
            " child_status, workspace_path, workspace_slug, workspace_repo, dirty, unpushed,"
            " created_at, report_seq) VALUES(?,?,?,?,?,?,?,?,?,?,1)"
            " ON CONFLICT(child_session_id) DO UPDATE SET parent_session_id=excluded.parent_session_id,"
            " child_role=excluded.child_role, child_status=excluded.child_status,"
            " workspace_path=excluded.workspace_path, workspace_slug=excluded.workspace_slug,"
            " workspace_repo=excluded.workspace_repo, dirty=excluded.dirty,"
            " unpushed=excluded.unpushed, created_at=excluded.created_at,"
            " report_seq=child_reports.report_seq+1",
            (
                child_session_id,
                parent_session_id,
                child_role,
                child_status,
                workspace_path,
                workspace_slug,
                workspace_repo,
                dirty,
                unpushed,
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )


def write_child_report_at(
    path: str | Path,
    child_session_id: str,
    parent_session_id: str,
    *,
    child_role: str = "",
    child_status: str = "",
    workspace_path: str = "",
    workspace_slug: str = "",
    workspace_repo: str = "",
    dirty: str = "unknown",
    unpushed: int | None = None,
) -> None:
    """Record the child's end state in a SPECIFIC database file.

    The pinned-path twin of :func:`write_child_report`, for the report
    thread. See :func:`connect_to` for why the path must be captured by the
    caller instead of resolved here: a background thread that resolves the
    path itself can end up in the LIVE database.
    """
    with transaction_at(path) as conn:
        conn.execute(
            "INSERT INTO child_reports(child_session_id, parent_session_id, child_role,"
            " child_status, workspace_path, workspace_slug, workspace_repo, dirty, unpushed,"
            " created_at, report_seq) VALUES(?,?,?,?,?,?,?,?,?,?,1)"
            " ON CONFLICT(child_session_id) DO UPDATE SET parent_session_id=excluded.parent_session_id,"
            " child_role=excluded.child_role, child_status=excluded.child_status,"
            " workspace_path=excluded.workspace_path, workspace_slug=excluded.workspace_slug,"
            " workspace_repo=excluded.workspace_repo, dirty=excluded.dirty,"
            " unpushed=excluded.unpushed, created_at=excluded.created_at,"
            " report_seq=child_reports.report_seq+1",
            (
                child_session_id,
                parent_session_id,
                child_role,
                child_status,
                workspace_path,
                workspace_slug,
                workspace_repo,
                dirty,
                unpushed,
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )


def read_child_reports(parent_session_id: str) -> list[dict[str, Any]]:
    """Every pending report for a parent session, oldest first.

    Reading does NOT delete: the caller deletes what it delivered, so a
    failed render leaves the report pending rather than losing it.
    """
    if not parent_session_id:
        return []
    conn = connect()
    rows = conn.execute(
        "SELECT * FROM child_reports WHERE parent_session_id=? ORDER BY created_at ASC, rowid ASC",
        (parent_session_id,),
    ).fetchall()
    return [{k: row[k] for k in row.keys()} for row in rows]


def delete_child_reports(child_session_ids: list[str]) -> int:
    """Delete the reports that were delivered. Returns the row count.

    WHY this is ID-ONLY and why that is a trap: the caller passes the child
    ids it read. The row is rewritten IN PLACE when the child is
    re-dispatched, so a report that arrived between the read and this
    delete shares the id and is destroyed WITHOUT EVER BEING DELIVERED. Use
    :func:`delete_delivered_reports` - it names the exact version.
    """
    ids = [str(x) for x in child_session_ids if x]
    if not ids:
        return 0
    with transaction() as conn:
        marks = ",".join("?" for _ in ids)
        cur = conn.execute(
            f"DELETE FROM child_reports WHERE child_session_id IN ({marks})", tuple(ids)
        )
        return int(cur.rowcount or 0)


def delete_delivered_reports(delivered: list[dict[str, Any]]) -> int:
    """Delete EXACTLY the report versions that were delivered.

    WHY this exists (P1-2): the delivery reads the pending rows, renders
    them, and then deletes them. Between the read and the delete the child
    can be re-dispatched, and its report thread REWRITES the same row (the
    primary key is the child session id). Deleting by child id then
    destroyed the NEW report - one the parent never saw. The parent silently
    lost the child's end state, which is the whole point of the report.

    The fix names the version: every write bumps ``report_seq``, the read
    captures it, and this delete matches on ``(child_session_id, report_seq)``.
    A rewrite between the read and the delete changes the sequence, so the
    delete matches nothing and the newer report survives to the parent's next
    turn.

    Rows with NO sequence (an old database written before the column
    existed) are deleted by id alone - there is nothing else to match on,
    and leaving them pending forever would be worse.
    """
    clauses: list[str] = []
    params: list[Any] = []
    for row in delivered:
        child_id = str(row.get("child_session_id") or "")
        if not child_id:
            continue
        seq = row.get("report_seq")
        if seq is None:
            clauses.append("(child_session_id=? AND report_seq=0)")
            params.append(child_id)
        else:
            clauses.append("(child_session_id=? AND report_seq=?)")
            params.extend([child_id, int(seq)])
    if not clauses:
        return 0
    with transaction() as conn:
        cur = conn.execute(
            "DELETE FROM child_reports WHERE " + " OR ".join(clauses), tuple(params)
        )
        return int(cur.rowcount or 0)


def read_workspace(path: str | Path) -> dict[str, Any] | None:
    """The workspace record for a path, or None."""
    conn = connect()
    rows = conn.execute(
        "SELECT * FROM workspaces WHERE path=? ORDER BY created_at DESC", (str(path),)
    ).fetchall()
    if not rows:
        return None
    row = rows[0]
    record = _workspace_row_to_dict(conn, row)
    return record


def _workspace_row_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    record = {
        "repo": row["repo"],
        "slug": row["slug"],
        "path": row["path"],
        "vcs": row["vcs"],
        "purpose": row["purpose"],
        "creator": row["creator"],
        "created_at": row["created_at"],
        "last_synced": row["last_synced"],
    }
    try:
        extra = json.loads(row["extra"] or "{}")
    except Exception:
        extra = {}
    if isinstance(extra, dict):
        for k, v in extra.items():
            record.setdefault(k, v)
    record["sessions"] = [
        str(r[0])
        for r in conn.execute(
            "SELECT ws.session_id FROM workspace_sessions ws"
            " LEFT JOIN memberships m ON m.session_id=ws.session_id"
            "  AND m.repo=ws.repo AND m.slug=ws.slug"
            " WHERE ws.repo=? AND ws.slug=?"
            "  AND (m.session_id IS NULL OR m.end_reason <> 'detached')"
            " ORDER BY ws.session_id",
            (row["repo"], row["slug"]),
        )
    ]
    return record


def write_workspace(record: dict[str, Any], path: str | Path | None = None) -> None:
    """Replace a workspace record (and its session list). One transaction."""
    repo, slug = workspace_key(record)
    if not repo or not slug:
        raise ValueError(f"a workspace record needs repo and slug, got {record!r}")
    where = str(path if path is not None else record.get("path") or "")
    extra = {
        k: v for k, v in record.items()
        if k not in WORKSPACE_COLUMNS and k != "sessions"
    }
    sessions = [str(s) for s in (record.get("sessions") or [])]
    with transaction() as conn:
        conn.execute(
            "INSERT INTO workspaces(repo, slug, path, vcs, purpose, creator, created_at, last_synced, extra)"
            " VALUES(?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(repo, slug) DO UPDATE SET path=excluded.path, vcs=excluded.vcs,"
            " purpose=excluded.purpose, created_at=excluded.created_at,"
            " last_synced=excluded.last_synced, extra=excluded.extra",
            (
                repo,
                slug,
                where,
                str(record.get("vcs") or "jj"),
                str(record.get("purpose") or ""),
                str(record.get("creator") or ""),
                str(record.get("created_at") or ""),
                record.get("last_synced"),
                json.dumps(extra, sort_keys=True),
            ),
        )
        conn.execute("DELETE FROM workspace_sessions WHERE repo=? AND slug=?", (repo, slug))
        for sid in sessions:
            conn.execute(
                "INSERT OR IGNORE INTO workspace_sessions(repo, slug, session_id) VALUES(?,?,?)",
                (repo, slug, sid),
            )


def add_workspace_session(repo: str, slug: str, session_id: str) -> None:
    """Bind one session to a workspace. Idempotent, one transaction.

    This is the operation the old JSON read-modify-write lost: eight
    concurrent calls each appended to a list they had read, and the last
    writer wrote back a list missing the other seven.
    """
    with transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO workspace_sessions(repo, slug, session_id) VALUES(?,?,?)",
            (repo, slug, str(session_id)),
        )


def remove_workspace_session(repo: str, slug: str, session_id: str) -> None:
    with transaction() as conn:
        conn.execute(
            "DELETE FROM workspace_sessions WHERE repo=? AND slug=? AND session_id=?",
            (repo, slug, str(session_id)),
        )


def workspace_sessions(repo: str, slug: str) -> list[str]:
    conn = connect()
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT session_id FROM workspace_sessions WHERE repo=? AND slug=? ORDER BY session_id",
            (repo, slug),
        )
    ]


def workspace_paths_for_slug(slug: str) -> list[str]:
    """Every recorded path for a slug (there can be more than one: ambiguous)."""
    conn = connect()
    return [
        str(r[0])
        for r in conn.execute("SELECT path FROM workspaces WHERE slug=? ORDER BY created_at", (slug,))
    ]


def all_workspaces() -> list[dict[str, Any]]:
    """Every workspace record, oldest first.

    WHY the migration needs the whole table and not a per-slug lookup: the
    move is driven by the recorded PATH (is it under the old root?), and a
    workspace whose record no longer matches its slug would be invisible to
    a slug-keyed query.
    """
    conn = connect()
    rows = conn.execute(
        "SELECT * FROM workspaces ORDER BY created_at, repo, slug"
    ).fetchall()
    return [_workspace_row_to_dict(conn, row) for row in rows]


def all_bindings() -> list[dict[str, Any]]:
    """Every session binding row, as plain dicts.

    WHY the raw rows and not ``read_binding``: the migration needs to know
    which sessions are still LIVE, and that is the ``session_ended_at``
    column - a per-session query would be one round trip per row.
    """
    conn = connect()
    rows = conn.execute(
        "SELECT session_id, mode, repo, slug, path, session_ended_at FROM bindings"
    ).fetchall()
    return [
        {
            "session_id": str(r["session_id"]),
            "mode": str(r["mode"] or ""),
            "repo": str(r["repo"] or ""),
            "slug": str(r["slug"] or ""),
            "path": str(r["path"] or ""),
            "session_ended_at": str(r["session_ended_at"] or ""),
        }
        for r in rows
    ]


def rebind_workspace_path(repo: str, slug: str, new_path: str) -> None:
    """Point a workspace (and every session bound to it) at a new path.

    WHY the session rows move with the workspace row: a binding that still
    names the old path is a session whose tree "is gone" - resolve_detail
    calls that state stale, and the session is broken until somebody repairs
    it by hand.

    WHY this goes through ``write_binding`` and not a bare UPDATE: the
    binding's path lives in TWO places - the ``path`` column AND the
    ``payload`` JSON - and ``read_binding`` returns the payload. A bare
    UPDATE of the column would leave the payload naming the old path, so the
    session would still resolve to a tree that is gone.
    """
    with transaction() as conn:
        conn.execute(
            "UPDATE workspaces SET path=? WHERE repo=? AND slug=?",
            (new_path, repo, slug),
        )
    rows = connect().execute(
        "SELECT session_id FROM bindings WHERE repo=? AND slug=?",
        (repo, slug),
    ).fetchall()
    for row in rows:
        sid = str(row["session_id"])
        payload = read_binding(sid)
        if not payload:
            continue
        payload["path"] = new_path
        write_binding(sid, payload)


def delete_workspace(repo: str, slug: str, *, include_bindings: bool = False) -> dict[str, int]:
    """Delete a workspace row and its session links. Returns what was removed.

    WHY ``include_bindings`` is opt-in, and not a blanket cascade:
    ``delete_workspace`` has two callers with opposite needs.

    * ``retire`` / ``forget`` - the workspace is gone for good, and its
      bindings are debris that would otherwise outlive it forever (measured:
      195 rows with a real slug and no workspace).
    * ``_forget_child_records`` (the child reclaim path) - the binding is
      EVIDENCE: ``capacity.ended_open_rows()`` reads its ``session_ended_at``
      to close a ghost capacity row. Deleting it there re-opens the capacity
      leak that #68 closed, the same week it was closed.

    The default is therefore the safe one: rows that carry no evidence.
    """
    counts = {"workspaces": 0, "sessions": 0, "bindings": 0}
    with transaction() as conn:
        counts["sessions"] = int(
            conn.execute("DELETE FROM workspace_sessions WHERE repo=? AND slug=?", (repo, slug)).rowcount or 0
        )
        counts["workspaces"] = int(
            conn.execute("DELETE FROM workspaces WHERE repo=? AND slug=?", (repo, slug)).rowcount or 0
        )
        if include_bindings:
            counts["bindings"] = int(
                conn.execute(
                    "DELETE FROM bindings WHERE repo=? AND slug=?", (repo, slug)
                ).rowcount or 0
            )
    return counts


# ── child reclamation index ───────────────────────────────────────────────────


def record_child_reclaim(
    repo: str,
    slug: str,
    *,
    session_id: str = "",
    workspace_path: str = "",
    snapshot_commit_id: str = "",
    was_dirty: bool = False,
    reclaimed_at: str = "",
) -> None:
    """Record that a child workspace was reclaimed, and what its work became.

    WHY this table is the index: jj NEVER auto-gcs. A snapshot commit created
    by ``jj workspace remove`` stays in the shared store until a manual
    ``jj gc --expire`` evicts it, so the commit id is enough to find the work
    later - but only if something records it. This row IS that index.

    WHY the row is written and NOT upserted over an existing one: a second
    reclamation of the same slug is an idempotent no-op, and overwriting the
    first snapshot id would lose the pointer to the FIRST snapshot - which
    is the one holding the child's work.
    """
    with transaction() as conn:
        conn.execute(
            "INSERT INTO child_reclaims"
            " (repo, slug, session_id, workspace_path, snapshot_commit_id, was_dirty, reclaimed_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(repo, slug) DO NOTHING",
            (
                repo,
                slug,
                str(session_id or ""),
                str(workspace_path or ""),
                str(snapshot_commit_id or ""),
                1 if was_dirty else 0,
                str(reclaimed_at or ""),
            ),
        )


def read_child_reclaim(repo: str, slug: str) -> dict[str, Any] | None:
    """The reclamation row for a child workspace, or None."""
    conn = connect()
    row = conn.execute(
        "SELECT * FROM child_reclaims WHERE repo=? AND slug=?", (repo, slug)
    ).fetchone()
    if row is None:
        return None
    return {
        "repo": row["repo"],
        "slug": row["slug"],
        "session_id": row["session_id"],
        "workspace_path": row["workspace_path"],
        "snapshot_commit_id": row["snapshot_commit_id"],
        "was_dirty": bool(row["was_dirty"]),
        "reclaimed_at": row["reclaimed_at"],
    }


def read_child_reclaim_by_slug(slug: str) -> dict[str, Any] | None:
    """The reclamation row for a slug in ANY repo, or None.

    WHY the repo is not required: the idempotent second call happens after
    the workspace row was deleted, and that row was the only thing that
    said which repo the workspace belonged to. Slugs name a workspace tree
    and are unique within a root, so the slug alone identifies the row.

    WHY the newest row wins: two repos can hold the same slug (a repo
    named "app" in two roots). The reclamation that happened LAST is the
    one a caller asking "what happened to this slug?" wants.
    """
    conn = connect()
    row = conn.execute(
        "SELECT * FROM child_reclaims WHERE slug=? ORDER BY reclaimed_at DESC LIMIT 1",
        (slug,),
    ).fetchone()
    if row is None:
        return None
    return {
        "repo": row["repo"],
        "slug": row["slug"],
        "session_id": row["session_id"],
        "workspace_path": row["workspace_path"],
        "snapshot_commit_id": row["snapshot_commit_id"],
        "was_dirty": bool(row["was_dirty"]),
        "reclaimed_at": row["reclaimed_at"],
    }


def read_child_reclaim_for_report(report: dict[str, Any]) -> dict[str, Any] | None:
    """The reclamation row that belongs to a CHILD REPORT row, or None.

    WHY this exists: a report says "this child left a dirty tree here", and
    the reclamation says "that tree became THIS commit". Linking the two is
    what lets a caller answer "where did the child's work go?" with one
    lookup instead of guessing a slug.

    WHY no schema change: the report row already carries ``workspace_slug``
    and ``workspace_repo``, which are exactly the primary key of
    ``child_reclaims``. So the join needs no new column and no migration -
    the linkage is a QUERY, not a second copy of the commit id that could
    drift away from the reclamation that produced it.

    WHY the repo is tried first and the slug alone second: the workspace
    row (which held the repo) is deleted by the reclamation, and a report
    row written before the plugin knew the repo name can carry an empty
    one. The slug alone is unique within a root, so it is a safe fallback.
    """
    slug = str(report.get("workspace_slug") or "")
    if not slug:
        return None
    repo = str(report.get("workspace_repo") or "")
    conn = connect()
    row = None
    if repo:
        row = conn.execute(
            "SELECT * FROM child_reclaims WHERE repo=? AND slug=?",
            (repo, slug),
        ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM child_reclaims WHERE slug=? ORDER BY reclaimed_at DESC LIMIT 1",
            (slug,),
        ).fetchone()
    if row is None:
        return None
    return {
        "repo": row["repo"],
        "slug": row["slug"],
        "session_id": row["session_id"],
        "workspace_path": row["workspace_path"],
        "snapshot_commit_id": row["snapshot_commit_id"],
        "was_dirty": bool(row["was_dirty"]),
        "reclaimed_at": row["reclaimed_at"],
    }


def archive_legacy_state(*, apply: bool = False) -> dict[str, Any]:
    """Retire the per-session JSON files of the pre-DB era.

    WHY nothing reads them any more: ``read_state``/``write_state`` are thin
    wrappers over ``read_binding``/``write_binding``, so every session record
    lives in sqlite. The JSON files are debris - but debris is still data, so
    this is a RENAME, never a delete. Any file whose session has no binding row
    is reported as ``unmigrated`` and the whole archive is refused until a
    human looks at it; a silent loss here would be unrecoverable.
    """
    import time as _time

    out: dict[str, Any] = {"dir": "", "files": 0, "unmigrated": [], "archived_to": None, "applied": False}
    try:
        directory = legacy_state_dir()
    except Exception as exc:  # no hermes home resolvable
        out["error"] = str(exc)
        return out
    out["dir"] = str(directory)
    if not directory.is_dir():
        return out
    files = sorted(directory.glob("*.json"))
    out["files"] = len(files)
    for path in files:
        try:
            if read_binding(path.stem) is None:
                out["unmigrated"].append(path.name)
        except Exception:
            out["unmigrated"].append(path.name)
    if out["unmigrated"] or not apply:
        return out
    target = directory.with_name(f"state.retired-{_time.strftime('%Y%m%dT%H%M%S')}")
    directory.rename(target)
    out["archived_to"] = str(target)
    out["applied"] = True
    return out


def legacy_state_dir() -> Path:
    """Where the old per-session JSON files live (the plugin install dir).

    ``HERMES_TREEPS_LEGACY_STATE_DIR`` overrides it, which is how the tests
    stay out of the live install directory.
    """
    override = os.environ.get("HERMES_TREEPS_LEGACY_STATE_DIR")
    if override:
        return Path(override)
    return hermes_home() / "plugins" / PLUGIN_NAME / "state"
