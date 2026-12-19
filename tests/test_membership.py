"""Append-only membership ledger with end-reasons, and rebind end-stamp safety.

TODO 5 + 12 (DES/architecture.md, Membership vs current binding).
"""

from __future__ import annotations

import sqlite3

from plugin_loader import STORE

DB = STORE.db


def _memberships(session_id="sid-1"):
    return DB.list_memberships(session_id=session_id)


def _bind(sid="sid-1", slug="ws-1", **extra):
    STORE.write_state(
        sid,
        {
            "mode": "repo",
            "repo": "demo",
            "slug": slug,
            "path": f"/tmp/{slug}",
            **extra,
        },
    )


def test_bind_appends_a_membership_row_and_keeps_bindings_as_the_pointer():
    _bind()
    rows = _memberships()
    assert len(rows) == 1, rows
    assert rows[0]["repo"] == "demo" and rows[0]["slug"] == "ws-1", rows
    assert rows[0]["end_reason"] == "bound", rows
    assert rows[0]["first_bound"], rows
    assert rows[0]["last_bound"], rows
    assert STORE.read_state("sid-1")["slug"] == "ws-1"


def test_rebind_keeps_the_old_membership_row_with_detached_reason():
    _bind(slug="ws-1")
    _bind(slug="ws-2")
    rows = {r["slug"]: r for r in _memberships()}
    assert set(rows) == {"ws-1", "ws-2"}, rows
    assert rows["ws-1"]["end_reason"] == "detached", rows
    assert rows["ws-2"]["end_reason"] == "bound", rows
    assert STORE.read_state("sid-1")["slug"] == "ws-2"


def test_detach_moves_the_creator_link_to_the_ledger_not_row_deletion(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repos"
    ws = repo_dir / ".workspaces" / "demo" / "ws-1"
    ws.mkdir(parents=True)
    monkeypatch.setattr(STORE, "repo_dir", lambda: repo_dir)
    STORE.write_record(
        ws,
        {"repo": "demo", "slug": "ws-1", "path": str(ws), "vcs": "jj", "sessions": ["sid-a"]},
    )
    _bind("sid-a", "ws-1")

    STORE.detach(ws, "sid-a")

    # The live pointer link stops claiming the session ...
    assert STORE.read_record(ws)["sessions"] == []
    # ... but the link row and the ledger history are not deleted.
    assert DB.workspace_sessions("demo", "ws-1") == ["sid-a"]
    rows = _memberships("sid-a")
    assert len(rows) == 1 and rows[0]["end_reason"] == "detached", rows


def test_session_end_reason_maps_onto_the_membership_row():
    for why, expected in (
        ("delete", "ended-delete"),
        ("prune", "ended-prune"),
        ("archive", "ended-archive"),
    ):
        sid = f"sid-{why}"
        _bind(sid, f"ws-{why}")
        _bind(
            sid,
            f"ws-{why}",
            session_ended_at="2026-12-01T00:00:00",
            session_end_reason=why,
        )
        rows = _memberships(sid)
        assert rows[0]["end_reason"] == expected, rows


def test_retire_stamps_memberships_for_the_workspace(tmp_path, monkeypatch):
    _bind("sid-1", "ws-1")
    DB.end_memberships_for_workspace("demo", "ws-1", "retired")
    rows = _memberships("sid-1")
    assert rows[0]["end_reason"] == "retired", rows


def test_rebind_preserves_the_end_stamp_and_reason():
    _bind(
        "sid-1",
        "ws-1",
        session_ended_at="2020-01-02T00:00:00",
        session_end_reason="delete",
    )
    _bind("sid-1", "ws-2")
    state = STORE.read_state("sid-1")
    assert state["session_ended_at"] == "2020-01-02T00:00:00", state
    assert state["session_end_reason"] == "delete", state
    rows = {r["slug"]: r for r in _memberships("sid-1")}
    assert rows["ws-1"]["end_reason"] == "ended-delete", rows


def test_an_explicit_new_end_stamp_supersedes_the_old_one():
    _bind(
        "sid-1",
        "ws-1",
        session_ended_at="2020-01-02T00:00:00",
        session_end_reason="delete",
    )
    _bind(
        "sid-1",
        "ws-1",
        session_ended_at="2020-02-03T00:00:00",
        session_end_reason="prune",
    )
    state = STORE.read_state("sid-1")
    assert state["session_ended_at"] == "2020-02-03T00:00:00", state
    assert state["session_end_reason"] == "prune", state


def test_existing_bindings_are_backfilled_once_without_invented_history(tmp_path, monkeypatch):
    path = tmp_path / "plugin-data" / "data.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE bindings (
            session_id TEXT PRIMARY KEY, mode TEXT, repo TEXT, slug TEXT, path TEXT,
            title TEXT, inherited_from TEXT, inherited_at TEXT,
            session_ended_at TEXT, updated_at TEXT,
            extra TEXT NOT NULL DEFAULT '{}', payload TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE workspace_sessions (
            repo TEXT NOT NULL, slug TEXT NOT NULL, session_id TEXT NOT NULL,
            PRIMARY KEY (repo, slug, session_id)
        );
        CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '', updated_at TEXT);
        INSERT INTO bindings(session_id, mode, repo, slug, path, updated_at, session_ended_at, payload)
        VALUES ('live', 'repo', 'demo', 'live-tree', '/tmp/live', '2026-01-01T00:00:00Z', NULL,
                '{"mode":"repo","repo":"demo","slug":"live-tree"}');
        INSERT INTO bindings(session_id, mode, repo, slug, path, updated_at, session_ended_at, payload)
        VALUES ('dead', 'repo', 'demo', 'dead-tree', '/tmp/dead', '2026-01-01T00:00:00Z',
                '2026-01-02T00:00:00', '{"mode":"repo","repo":"demo","slug":"dead-tree","session_end_reason":"delete"}');
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("HERMES_TREEPS_PLUGIN_DATA_DIR", str(path.parent))
    monkeypatch.setenv("HERMES_TREEPS_DB_PATH", str(path))
    DB.reset()

    rows = DB.list_memberships()
    by_sid = {r["session_id"]: r for r in rows}
    assert set(by_sid) == {"live", "dead"}, rows
    assert by_sid["live"]["end_reason"] == "bound", by_sid
    assert by_sid["dead"]["end_reason"] == "ended-delete", by_sid
    assert by_sid["live"]["first_bound"] == "2026-01-01T00:00:00Z", by_sid
    assert by_sid["dead"]["first_bound"] == "2026-01-01T00:00:00Z", by_sid

    # Re-opening must not duplicate or invent rows.
    DB.reset()
    assert len(DB.list_memberships()) == 2
