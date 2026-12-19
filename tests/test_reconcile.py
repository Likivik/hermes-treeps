"""The reconciler reports drift and deletes nothing."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN

REC = importlib.import_module("hermes_treeps.reconcile")
STORE = plugin_loader.STORE


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(REC, "capacity", REC.capacity)
    monkeypatch.setattr(REC.hostapi, "is_pinned_child", lambda path: False)
    monkeypatch.setattr(REC.capacity, "count_live_detail", lambda **_kw: (0, 0))
    # Anything that could remove a workspace fails the test loudly.
    for mod, name in ((REC.store, "retire"), (REC.store, "forget"), (REC.store, "reclaim_child_workspace")):
        monkeypatch.setattr(mod, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("reconcile deleted something")))


def _item(tmp_path, slug, record):
    return {"repo": "repo", "slug": slug, "path": str(tmp_path / slug), "record": record}


def test_healthy_state_has_no_findings(tmp_path, monkeypatch):
    (tmp_path / "ok").mkdir()
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [_item(tmp_path, "ok", {"sessions": ["s"]})])
    assert REC.drift() == {}


def test_record_without_a_tree_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [_item(tmp_path, "gone", {"sessions": ["s"]})])
    found = REC.drift()
    assert [f["slug"] for f in found["missing_tree"]] == ["gone"]


def test_tree_without_a_record_is_reported(tmp_path, monkeypatch):
    (tmp_path / "stray").mkdir()
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [_item(tmp_path, "stray", None)])
    found = REC.drift()
    assert [f["slug"] for f in found["unrecorded_tree"]] == ["stray"]


def test_dead_capacity_rows_are_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [])
    monkeypatch.setattr(REC.capacity, "count_live_detail", lambda **_kw: (0, 3))
    found = REC.drift()
    assert found["dead_capacity_row"][0]["open_rows"] == 3


def test_a_pinned_child_is_flagged(tmp_path, monkeypatch):
    (tmp_path / "kid").mkdir()
    monkeypatch.setattr(
        STORE, "list_workspaces",
        lambda: [_item(tmp_path, "kid", {"sessions": ["s"], "purpose": f"{STORE.CHILD_PURPOSE_PREFIX}p"})],
    )
    monkeypatch.setattr(REC.hostapi, "is_pinned_child", lambda path: True)
    assert [f["slug"] for f in REC.drift()["pinned_child"]] == ["kid"]


def test_report_writes_json_and_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [_item(tmp_path, "gone", {"sessions": ["s"]})])
    monkeypatch.setattr(REC.db, "hermes_home", lambda: tmp_path)
    payload = REC.report(write=True)
    assert payload["total"] == 1
    assert (tmp_path / "plugin-data" / REC.db.PLUGIN_NAME / "reconcile.json").is_file()


def test_binding_drift_excludes_chat_rows_and_splits_dead_paths(tmp_path, monkeypatch):
    (tmp_path / "alive").mkdir()
    REC.db.write_binding("chat-1", {"mode": "chatting", "repo": "", "slug": "", "path": ""})
    REC.db.write_binding("orphan-dead", {"repo": "repo", "slug": "gone", "path": str(tmp_path / "missing")})
    REC.db.write_binding("orphan-live", {"repo": "repo", "slug": "gone2", "path": str(tmp_path / "alive")})
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [])
    found = REC.drift()
    ids = {b["session_id"] for b in found["orphan_binding"]}
    assert "chat-1" not in ids, "a chat row never claimed a workspace"
    assert {"orphan-dead", "orphan-live"} <= ids
    assert [b["session_id"] for b in found["dead_binding_path"]] == ["orphan-dead"]


def test_external_bindings_get_their_own_drift_classes(tmp_path, monkeypatch):
    """External bindings never had a workspaces row; they are not orphans."""
    live = tmp_path / "ext-live"
    live.mkdir()
    abandoned = tmp_path / "ext-abandoned"
    abandoned.mkdir()
    missing = tmp_path / "ext-missing"
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [])
    REC.db.write_binding(
        "ext-live-1",
        {"mode": "external", "repo": "ext-live", "slug": "ext-live", "path": str(live)},
    )
    REC.db.write_binding(
        "ext-abandoned-1",
        {
            "mode": "external", "repo": "ext-abandoned", "slug": "ext-abandoned",
            "path": str(abandoned), "session_ended_at": "2026-12-01T00:00:00",
        },
    )
    REC.db.write_binding(
        "ext-missing-1",
        {"mode": "external", "repo": "ext-missing", "slug": "ext-missing", "path": str(missing)},
    )

    found = REC.drift()

    assert "orphan_binding" not in found
    assert "dead_binding_path" not in found
    assert [f["session_id"] for f in found["external_dir_abandoned"]] == ["ext-abandoned-1"]
    assert [f["session_id"] for f in found["external_dir_missing"]] == ["ext-missing-1"]
    assert all(f["path"] != str(live) for items in found.values() for f in items)


def test_external_dir_with_a_live_binding_is_not_abandoned(tmp_path, monkeypatch):
    """A directory is abandoned only when every session bound to it has ended."""
    ext = tmp_path / "shared-ext"
    ext.mkdir()
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [])
    REC.db.write_binding(
        "ext-ended",
        {
            "mode": "external", "repo": "shared-ext", "slug": "shared-ext",
            "path": str(ext), "session_ended_at": "2026-12-01T00:00:00",
        },
    )
    REC.db.write_binding(
        "ext-live",
        {"mode": "external", "repo": "shared-ext", "slug": "shared-ext", "path": str(ext)},
    )

    assert REC.drift() == {}
