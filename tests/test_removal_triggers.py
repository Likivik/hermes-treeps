"""Authoritative removal triggers (DES/architecture.md, TODO 7 + 15).

`on_session_delete` is the one hook the gateway fires when it disposes of a
session (delete / prune / deliberate archive). The hook stamps the binding
ended with the reason and retires the creator's clean tree — never an
external bind, never another session's tree, never a dirty/hold tree.
Auto-archive fires no hook, so reconcile gains a read-only state.db check as
the safety net. gc stops retiring main-session workspaces entirely.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
STORE = plugin_loader.STORE


def _workspace(tmp_path, slug="demo-abc123", sessions=("sid-1",), purpose=""):
    ws = tmp_path / "repos" / ".workspaces" / "demo" / slug
    ws.mkdir(parents=True)
    STORE.write_record(
        ws,
        {
            "repo": "demo",
            "slug": slug,
            "path": str(ws),
            "vcs": "jj",
            "purpose": purpose,
            "sessions": list(sessions),
            "created_at": "2020-01-01T00:00:00",
        },
    )
    return ws


def _bound_state(sid, ws, **extra):
    STORE.write_state(
        sid,
        {
            "mode": "repo",
            "repo": "demo",
            "slug": ws.name,
            "path": str(ws),
            **extra,
        },
    )


# ── on_session_delete: registration ─────────────────────────────────────────


def test_plugin_declares_and_registers_on_session_delete():
    registered = []

    class Ctx:
        def register_tool(self, **kw):
            pass

        def register_cli_command(self, **kw):
            pass

        def register_command(self, *a, **kw):
            pass

        def register_hook(self, name, *a, **kw):
            registered.append(name)

        def register_system_prompt_section(self, name, text, **kw):
            pass

    PLUGIN.register(Ctx())
    assert "on_session_delete" in registered
    manifest = (Path(PLUGIN.__file__).parent / "plugin.yaml").read_text()
    assert "- on_session_delete" in manifest


# ── on_session_delete: stamp + guarded retire ───────────────────────────────


def test_delete_stamps_reason_and_retires_the_creators_clean_tree(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    _bound_state("sid-1", ws)
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append((slug, kw)) or "retired")

    PLUGIN._on_session_delete(session_id="sid-1", reason="delete")

    assert retired == [("demo-abc123", {"allow_unpushed": False})], retired
    state = STORE.read_state("sid-1")
    assert state.get("session_ended_at"), state
    assert state.get("session_end_reason") == "delete", state


def test_prune_retires_and_stamps_prune_reason(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    _bound_state("sid-1", ws)
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append(slug) or "ok")

    PLUGIN._on_session_delete(session_id="sid-1", reason="prune")

    assert retired == ["demo-abc123"]
    assert STORE.read_state("sid-1").get("session_end_reason") == "prune"


def test_archive_keeps_the_binding_row_as_history(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    _bound_state("sid-1", ws)

    def fake_retire(slug, **kw):
        # Simulate the real retire's ledger cleanup: the workspace row AND
        # its bindings are deleted.
        STORE.db.delete_workspace("demo", slug, include_bindings=True)
        ws.rmdir()
        return "retired"

    monkeypatch.setattr(STORE, "retire", fake_retire)

    PLUGIN._on_session_delete(session_id="sid-1", reason="archive")

    state = STORE.read_state("sid-1")
    assert state is not None, "archive must keep the binding row as history"
    assert state.get("session_end_reason") == "archive"
    assert state.get("workspace_retired") is True


def test_delete_does_not_resurrect_a_deleted_binding_after_retire(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    _bound_state("sid-1", ws)

    def fake_retire(slug, **kw):
        STORE.db.delete_workspace("demo", slug, include_bindings=True)
        return "retired"

    monkeypatch.setattr(STORE, "retire", fake_retire)

    PLUGIN._on_session_delete(session_id="sid-1", reason="delete")

    assert STORE.read_state("sid-1") is None


def test_an_already_ended_binding_is_not_restamped_but_still_retires(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    _bound_state(
        "sid-1", ws, session_ended_at="2020-01-02T00:00:00", session_end_reason="delete"
    )
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append(slug) or "ok")

    PLUGIN._on_session_delete(session_id="sid-1", reason="prune")

    assert retired == ["demo-abc123"]
    state = STORE.read_state("sid-1")
    assert state["session_ended_at"] == "2020-01-02T00:00:00"
    assert state["session_end_reason"] == "delete", "the first end wins"


def test_unknown_session_is_not_created(tmp_path):
    PLUGIN._on_session_delete(session_id="nobody", reason="delete")
    assert STORE.read_state("nobody") is None


def test_only_the_creating_session_may_trigger_the_retire(tmp_path, monkeypatch):
    """A tree created by another session is never retired by this session's delete."""
    ws = _workspace(tmp_path, sessions=("creator-other",))
    _bound_state("sid-1", ws)
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append(slug) or "ok")

    PLUGIN._on_session_delete(session_id="sid-1", reason="delete")

    assert retired == [], "a non-creator session must not retire the tree"


def test_a_dirty_tree_is_held_not_removed(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    _bound_state("sid-1", ws)
    monkeypatch.setattr(STORE, "find_workspace", lambda slug: ws)
    monkeypatch.setattr(STORE, "find_repo", lambda name: tmp_path / "repo")
    monkeypatch.setattr(STORE, "open_prs", lambda path: ([], True))
    monkeypatch.setattr(STORE, "dirty", lambda path: True)
    monkeypatch.setattr(STORE, "unpushed_commits", lambda path: False)
    monkeypatch.setattr(STORE, "_workspace_branches", lambda path: [])

    PLUGIN._on_session_delete(session_id="sid-1", reason="delete")

    assert ws.exists(), "a dirty tree must never be removed by the trigger"
    record = STORE.read_record(ws)
    assert record.get("dirty_hold"), record
    assert STORE.read_state("sid-1").get("session_ended_at")


def test_a_non_authoritative_reason_does_not_retire(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    _bound_state("sid-1", ws)
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append(slug) or "ok")

    PLUGIN._on_session_delete(session_id="sid-1", reason="finalize")

    assert retired == []


def test_an_external_binding_is_never_removed(tmp_path, monkeypatch):
    ext = tmp_path / "pylon-main"
    ext.mkdir()
    STORE.write_state("sid-1", {"mode": "external", "repo": "pylon-main", "slug": "pylon-main", "path": str(ext)})
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append(slug) or "ok")

    PLUGIN._on_session_delete(session_id="sid-1", reason="delete")

    assert retired == []


def test_child_workspaces_are_not_retired_by_the_main_trigger(tmp_path, monkeypatch):
    ws = _workspace(tmp_path, purpose=STORE.CHILD_PURPOSE_TAG)
    _bound_state("sid-1", ws)
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append(slug) or "ok")

    PLUGIN._on_session_delete(session_id="sid-1", reason="delete")

    assert retired == []


def test_bulk_deleted_ids_are_all_handled(tmp_path, monkeypatch):
    ws1 = _workspace(tmp_path, slug="demo-aaa111", sessions=("sid-1",))
    ws2 = _workspace(tmp_path, slug="demo-bbb222", sessions=("sid-2",))
    _bound_state("sid-1", ws1)
    _bound_state("sid-2", ws2)
    retired = []
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: retired.append(slug) or "ok")

    PLUGIN._on_session_delete(
        session_id="sid-1", reason="prune", deleted_ids=["sid-1", "sid-2"]
    )

    assert sorted(retired) == ["demo-aaa111", "demo-bbb222"], retired


# ── reconcile: read-only gateway state check ────────────────────────────────


def _state_db(tmp_path, sessions):
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0)")
    for sid, archived in sessions:
        conn.execute("INSERT INTO sessions(id, archived) VALUES(?,?)", (sid, archived))
    conn.commit()
    conn.close()
    return db


@pytest.fixture
def rec(monkeypatch):
    import importlib

    module = importlib.import_module("hermes_treeps.reconcile")
    monkeypatch.setattr(module.store, "list_workspaces", lambda: [])
    monkeypatch.setattr(module.hostapi, "is_pinned_child", lambda path: False)
    monkeypatch.setattr(module.capacity, "count_live_detail", lambda **_kw: (0, 0))
    for name in ("retire", "forget", "reclaim_child_workspace"):
        monkeypatch.setattr(
            module.store,
            name,
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("reconcile deleted something")),
        )
    return module


def test_reconcile_reports_a_binding_whose_session_no_longer_exists(tmp_path, monkeypatch, rec):
    _state_db(tmp_path, [("sid-paused", 0)])
    monkeypatch.setattr(rec.db, "hermes_home", lambda: tmp_path)
    rec.db.write_binding("sid-gone", {"mode": "repo", "repo": "demo", "slug": "s-gone", "path": str(tmp_path / "s-gone")})
    rec.db.write_binding("sid-paused", {"mode": "repo", "repo": "demo", "slug": "s-paused", "path": str(tmp_path / "s-paused")})

    found = rec.drift()

    gone = {f["session_id"] for f in found.get("binding_session_gone", [])}
    assert gone == {"sid-gone"}, found
    assert "sid-paused" not in gone, "a paused/resumable session (row still present) is not dead"


def test_reconcile_reports_an_archived_session_binding(rec, tmp_path, monkeypatch):
    _state_db(tmp_path, [("sid-arch", 1)])
    monkeypatch.setattr(rec.db, "hermes_home", lambda: tmp_path)
    rec.db.write_binding("sid-arch", {"mode": "repo", "repo": "demo", "slug": "s-arch", "path": str(tmp_path / "s-arch")})

    found = rec.drift()

    assert [f["session_id"] for f in found.get("binding_session_archived", [])] == ["sid-arch"]


def test_reconcile_skips_archive_retired_history_rows(rec, tmp_path, monkeypatch):
    _state_db(tmp_path, [])
    monkeypatch.setattr(rec.db, "hermes_home", lambda: tmp_path)
    rec.db.write_binding(
        "sid-arch",
        {
            "mode": "repo",
            "repo": "demo",
            "slug": "s-arch",
            "path": str(tmp_path / "s-arch"),
            "session_ended_at": "2020-01-02T00:00:00",
            "workspace_retired": True,
        },
    )

    found = rec.drift()

    assert "binding_session_gone" not in found
    assert "binding_session_archived" not in found


def test_reconcile_without_a_gateway_state_db_reports_nothing(rec, tmp_path, monkeypatch):
    monkeypatch.setattr(rec.db, "hermes_home", lambda: tmp_path)
    rec.db.write_binding("sid-gone", {"mode": "repo", "repo": "demo", "slug": "s-gone", "path": str(tmp_path / "s-gone")})

    found = rec.drift()

    assert "binding_session_gone" not in found


# ── gc: main-session workspaces are never gc's ──────────────────────────────


def _gc_root(tmp_path, monkeypatch):
    root = tmp_path / "repos" / ".workspaces"
    root.mkdir(parents=True)
    monkeypatch.setattr(STORE, "repo_dir", lambda: tmp_path / "repos")
    monkeypatch.setattr(
        STORE,
        "settings",
        lambda: {
            "repo_dir": str(tmp_path / "repos"),
            "workspace_root": str(root),
            "repo_roots": [str(tmp_path)],
        },
    )
    monkeypatch.setattr(STORE, "open_prs", lambda path: ([], True))
    monkeypatch.setattr(STORE, "dirty", lambda path: False)
    monkeypatch.setattr(STORE, "unpushed_commits", lambda path: False)
    monkeypatch.setattr(STORE, "_workspace_branches", lambda path: [])
    return root


def test_gc_tiers_never_put_a_main_workspace_in_tier1(tmp_path, monkeypatch):
    root = _gc_root(tmp_path, monkeypatch)
    ws = root / "demo" / "main-slug"
    ws.mkdir(parents=True)
    STORE.write_record(
        ws,
        {
            "repo": "demo", "slug": "main-slug", "path": str(ws), "vcs": "jj",
            "purpose": "", "sessions": ["sid-1"], "created_at": "2020-01-01T00:00:00",
        },
    )
    STORE.write_state("sid-1", {"mode": "repo", "repo": "demo", "slug": "main-slug", "path": str(ws), "session_ended_at": "2020-01-02T00:00:00"})

    tiers = STORE.gc_tiers()

    assert "main-slug" not in [i["slug"] for i in tiers["tier1"]], tiers
    assert "main-slug" in [i["slug"] for i in tiers["tier2"]], tiers
    why = next(i["why"] for i in tiers["tier2"] if i["slug"] == "main-slug")
    assert "session delete" in why, why


def test_gc_apply_never_retires_a_main_workspace(tmp_path, monkeypatch):
    root = _gc_root(tmp_path, monkeypatch)
    ws = root / "demo" / "main-slug"
    ws.mkdir(parents=True)
    STORE.write_record(
        ws,
        {
            "repo": "demo", "slug": "main-slug", "path": str(ws), "vcs": "jj",
            "purpose": "", "sessions": ["sid-1"], "created_at": "2020-01-01T00:00:00",
        },
    )
    STORE.write_state("sid-1", {"mode": "repo", "repo": "demo", "slug": "main-slug", "path": str(ws), "session_ended_at": "2020-01-02T00:00:00"})
    monkeypatch.setattr(STORE, "retire", lambda slug, **kw: (_ for _ in ()).throw(AssertionError("gc retired a main workspace")))

    assert STORE.gc_apply() == []
    assert ws.exists()


def test_gc_apply_reclaims_a_clean_old_child(tmp_path, monkeypatch):
    root = _gc_root(tmp_path, monkeypatch)
    ws = root / "demo" / "parent-child-abc123"
    ws.mkdir(parents=True)
    STORE.write_record(
        ws,
        {
            "repo": "demo", "slug": ws.name, "path": str(ws), "vcs": "jj",
            "purpose": STORE.CHILD_PURPOSE_TAG, "sessions": ["kid-1"],
            "created_at": "2020-01-01T00:00:00",
        },
    )
    STORE.write_state("kid-1", {"mode": "repo", "repo": "demo", "slug": ws.name, "path": str(ws), "session_ended_at": "2020-01-02T00:00:00"})
    reclaimed = []
    monkeypatch.setattr(
        STORE, "reclaim_child_workspace",
        lambda path: reclaimed.append(str(path)) or {"ok": True, "detail": "reclaimed"},
    )

    tiers = STORE.gc_tiers()
    assert ws.name in [i["slug"] for i in tiers["tier1"]], tiers
    done = STORE.gc_apply()
    assert reclaimed == [str(ws)], reclaimed
    assert done
