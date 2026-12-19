"""TODO 6 creation rules.

Minted full-session-id names, creator-forever ownership, fail-closed child
base, and the ignored-files report on child creation.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest
from plugin_loader import STORE, TOOLS

CHILDSPACE = importlib.import_module("hermes_treeps.childspace")
GATE = importlib.import_module("hermes_treeps.gate")


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repos"
    (repo_dir / "repo").mkdir(parents=True)
    source = tmp_path / "source-repo"
    source.mkdir()
    monkeypatch.setattr(STORE, "repo_dir", lambda: repo_dir)
    monkeypatch.setattr(STORE, "find_repo", lambda name: source)
    monkeypatch.setattr(STORE, "is_jj", lambda repo: False)
    monkeypatch.setattr(STORE, "run", lambda cmd, **kw: None)
    return STORE.workspaces_base()


@pytest.fixture
def fake_child_repo(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repos"
    (repo_dir / "repo").mkdir(parents=True)
    source = tmp_path / "source-repo"
    (source / ".jj").mkdir(parents=True)
    monkeypatch.setattr(STORE, "repo_dir", lambda: repo_dir)
    monkeypatch.setattr(STORE, "find_repo", lambda name: source)
    monkeypatch.setattr(STORE, "is_jj", lambda repo: True)
    monkeypatch.setattr(STORE, "run", lambda cmd, **kw: None)
    monkeypatch.setattr(CHILDSPACE.vcs, "working_copy_commit", lambda ws: "cafebabe1234")
    return STORE.workspaces_base()


def _ws_new(args, sid):
    return json.loads(TOOLS._tool_new(args, session_id=sid))


# ── full-session-id naming, minted not supplied ──────────────────────────────


def test_minted_slug_is_repo_plus_full_session_id():
    assert STORE.minted_slug("my-repo", "sess-full-id-123") == "my-repo-sess-full-id-123"


def test_store_create_refuses_a_caller_supplied_slug(fake_repo):
    with pytest.raises(STORE.WorkspaceError) as exc:
        STORE.create("repo", "my-own-slug", session_id="sid-1")
    msg = str(exc.value)
    assert "my-own-slug" in msg, msg
    assert "repo-sid-1" in msg, msg


def test_store_create_requires_a_session_id(fake_repo):
    with pytest.raises(STORE.WorkspaceError) as exc:
        STORE.create("repo", "repo-sid-1")
    assert "session_id" in str(exc.value), str(exc.value)


def test_store_create_records_creator_and_full_id_name(fake_repo):
    rec = STORE.create(
        "repo", "repo-sid-full-123", purpose="p", session_id="sid-full-123"
    )
    assert rec["slug"] == "repo-sid-full-123", rec
    assert rec["creator"] == "sid-full-123", rec
    stored = STORE.read_record(Path(rec["path"]))
    assert stored is not None and stored["creator"] == "sid-full-123", stored


def test_ws_new_refuses_a_caller_supplied_slug(fake_repo, state_home):
    out = _ws_new({"repo": "repo", "slug": "my-own-slug"}, "sid-user-1")
    assert out["ok"] is False, out
    assert "slug" in out["error"], out


def test_ws_new_mints_repo_plus_full_session_id(fake_repo, state_home):
    out = _ws_new({"repo": "repo"}, "sid-user-full-id")
    assert out["ok"] is True, out
    assert Path(out["path"]).name == "repo-sid-user-full-id", out
    rec = STORE.read_record(Path(out["path"]))
    assert rec is not None and rec["creator"] == "sid-user-full-id", rec


# ── creator-forever ──────────────────────────────────────────────────────────


def test_bind_session_refuses_a_non_creator_and_names_both_identities(fake_repo):
    rec = STORE.create(
        "repo", STORE.minted_slug("repo", "creator-sid"), session_id="creator-sid"
    )
    with pytest.raises(STORE.WorkspaceError) as exc:
        STORE.bind_session(Path(rec["path"]), "other-sid")
    msg = str(exc.value)
    assert "creator-sid" in msg and "other-sid" in msg, msg


def test_bind_session_refuses_a_second_session_on_a_legacy_tree(fake_repo):
    path = fake_repo / "repo" / "legacy"
    path.mkdir(parents=True)
    STORE.write_record(
        path,
        {
            "repo": "repo",
            "slug": "legacy",
            "path": str(path),
            "vcs": "jj",
            "sessions": ["first-sid"],
        },
    )
    with pytest.raises(STORE.WorkspaceError) as exc:
        STORE.bind_session(path, "second-sid")
    msg = str(exc.value)
    assert "first-sid" in msg and "second-sid" in msg, msg


def test_bind_session_allows_the_creator_idempotently(fake_repo):
    rec = STORE.create(
        "repo", STORE.minted_slug("repo", "creator-sid"), session_id="creator-sid"
    )
    STORE.bind_session(Path(rec["path"]), "creator-sid")
    STORE.bind_session(Path(rec["path"]), "creator-sid")
    stored = STORE.read_record(Path(rec["path"]))
    assert stored is not None and stored["sessions"] == ["creator-sid"], stored


def test_creator_column_is_added_to_an_existing_database(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE workspaces (
            repo TEXT NOT NULL, slug TEXT NOT NULL, path TEXT NOT NULL DEFAULT '',
            vcs TEXT NOT NULL DEFAULT 'jj', purpose TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '', last_synced TEXT,
            extra TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (repo, slug)
        );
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
        INSERT INTO workspaces(repo, slug, path) VALUES('repo', 'old-tree', '/tmp/old-tree');
        INSERT INTO kv(key, value) VALUES('schema_version', '5');
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("HERMES_TREEPS_PLUGIN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HERMES_TREEPS_DB_PATH", str(path))
    STORE.db.reset()
    STORE.db.connect()
    conn = sqlite3.connect(path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workspaces)")}
        assert "creator" in cols, cols
        row = conn.execute(
            "SELECT slug, creator FROM workspaces WHERE slug='old-tree'"
        ).fetchone()
        assert row == ("old-tree", ""), row
    finally:
        conn.close()


# ── child workspace naming, fail-closed base, ignored files ──────────────────


PARENT_STATE = {
    "mode": "repo",
    "repo": "repo",
    "slug": "parent-tree",
    "path": "/tmp/parent-tree",
    "session_id": "parent-session-1",
}


def test_child_workspace_uses_full_child_session_id(fake_child_repo, tmp_path):
    parent = dict(PARENT_STATE, path=str(tmp_path / "parent-tree"))
    out = CHILDSPACE.ensure_child_workspace("child-session-abcdef", parent)
    assert out["ok"] is True, out
    assert out["slug"] == "repo-child-session-abcdef", out
    rec = STORE.read_record(Path(out["path"]))
    assert rec is not None and rec["creator"] == "child-session-abcdef", rec


def test_children_differing_only_in_suffix_get_distinct_trees(fake_child_repo, tmp_path):
    parent = dict(PARENT_STATE, path=str(tmp_path / "parent-tree"))
    one = CHILDSPACE.ensure_child_workspace("child-a-abc123", parent)
    two = CHILDSPACE.ensure_child_workspace("child-b-abc123", parent)
    assert one["ok"] and two["ok"], (one, two)
    assert one["slug"] == "repo-child-a-abc123", one
    assert two["slug"] == "repo-child-b-abc123", two


def test_child_creation_fails_closed_when_parent_base_is_unreadable(
    fake_child_repo, tmp_path, monkeypatch
):
    monkeypatch.setattr(CHILDSPACE.vcs, "working_copy_commit", lambda ws: None)
    parent = dict(PARENT_STATE, path=str(tmp_path / "parent-tree"))
    out = CHILDSPACE.ensure_child_workspace("child-session-abcdef", parent)
    assert out["ok"] is False, out
    assert "working-copy" in out["reason"], out
    assert STORE.list_workspaces() == [], STORE.list_workspaces()
    assert STORE.read_state("child-session-abcdef") is None


def test_child_result_reports_parent_ignored_files_without_copying(
    fake_child_repo, tmp_path, monkeypatch
):
    parent_path = tmp_path / "parent-tree"
    parent_path.mkdir()
    (parent_path / ".env").write_text("SECRET=1")
    seen = []

    def fake_ignored(p):
        seen.append(p)
        return [".env"]

    monkeypatch.setattr(CHILDSPACE.prepare, "_ignored_files", fake_ignored)
    parent = dict(PARENT_STATE, path=str(parent_path))
    out = CHILDSPACE.ensure_child_workspace("child-session-abcdef", parent)
    assert out["ok"] is True, out
    assert out["ignored_files"] == [".env"], out
    assert seen and Path(seen[0]) == parent_path, seen
    assert not (Path(out["path"]) / ".env").exists()


# ── gate forced child shape uses the minted full id too ──────────────────────


def test_forced_child_shape_mints_full_child_id(monkeypatch, state_home):
    mod = types.ModuleType("agent.delegation_context")
    mod.is_delegated_child_context = lambda: True
    monkeypatch.setitem(sys.modules, "agent.delegation_context", mod)
    STORE.db.write_child_run("child-session-abcdef", "parent-session-1")
    STORE.write_state(
        "parent-session-1",
        {"mode": "repo", "repo": "repo", "slug": "parent-slug", "path": "/tmp/parent"},
    )
    purpose, slug = GATE._forced_child_shape("child-session-abcdef")
    assert purpose == "child:parent-session-1", purpose
    assert slug == "repo-child-session-abcdef", slug
