"""One edge, set once, and readable from every direction."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

DB = plugin_loader.STORE.db


def _bind(sid, **payload):
    DB.write_binding(sid, {"session_id": sid, "repo": "r", "slug": sid, "path": "/tmp/" + sid, **payload})


def test_the_edge_is_written_once_and_never_rewritten():
    _bind("child-1")
    assert DB.set_parent_edge("child-1", "parent-A") is True
    assert DB.set_parent_edge("child-1", "parent-B") is False
    assert DB.parent_of("child-1") == "parent-A"


def test_a_session_that_is_its_own_parent_is_refused():
    _bind("selfy")
    assert DB.set_parent_edge("selfy", "selfy") is False
    assert DB.parent_of("selfy") == ""


def test_the_legacy_markers_still_answer_during_the_transition():
    _bind("legacy-run")
    DB.write_child_run("legacy-run", "parent-R")
    assert DB.parent_of("legacy-run") == "parent-R"

    _bind("legacy-purpose", purpose="child:parent-P")
    assert DB.parent_of("legacy-purpose") == "parent-P"

    _bind("legacy-inherit", inherited_from="parent-I")
    assert DB.parent_of("legacy-inherit") == "parent-I"


def test_the_edge_beats_a_stale_marker():
    _bind("both", purpose="child:parent-old")
    DB.set_parent_edge("both", "parent-new")
    assert DB.parent_of("both") == "parent-new", "the edge is the source of truth"


def test_the_fill_moves_markers_into_the_edge_without_touching_written_edges():
    _bind("fill-me", purpose="child:parent-F")
    _bind("already", purpose="child:parent-wrong")
    DB.set_parent_edge("already", "parent-right")

    plan = DB.fill_parent_edges()
    assert plan["candidates"] >= 1
    out = DB.fill_parent_edges(apply=True)
    assert out["applied"] >= 1
    assert DB.parent_of("fill-me") == "parent-F"
    assert DB.parent_of("already") == "parent-right"


def test_a_root_session_is_not_a_child():
    _bind("root")
    assert DB.is_child_session("root") is False
    assert DB.parent_of("root") == ""


def test_the_start_hook_is_the_writer():
    """The host tells us both ids exactly once: at subagent_start."""
    _bind("hooked-child")
    plugin_loader.PLUGIN._on_subagent_start(
        parent_session_id="hooked-parent", child_session_id="hooked-child"
    )
    assert DB.parent_of("hooked-child") == "hooked-parent"
    assert DB.is_child_session("hooked-child") is True


def test_the_edge_survives_the_real_ordering_hook_before_binding():
    """subagent_start fires BEFORE the child has a binding. The edge must not care."""
    DB.set_parent_edge("early-child", "early-parent")
    assert DB.set_parent_edge("early-child", "early-parent") is False, "set-once"
    assert DB.parent_of("early-child") == "early-parent"
    _bind("early-child")  # the binding appears later, with no lineage markers
    assert DB.parent_of("early-child") == "early-parent", "binding write must not erase the edge"


def test_write_binding_cannot_drop_the_edge():
    _bind("kept", parent_session_id="ignored-payload-parent")
    DB.set_parent_edge("kept", "real-parent")
    _bind("kept", parent_session_id="ignored-payload-parent")
    assert DB.parent_of("kept") == "real-parent"


def test_conflicting_markers_resolve_by_the_documented_order():
    """edge > column > child_runs > inherited_from > purpose."""
    _bind("conf", purpose="child:p-purpose", inherited_from="p-inherit")
    DB.write_child_run("conf", "p-run")
    assert DB.parent_of("conf") == "p-run", "the run ledger beats inherited_from and purpose"
    DB.set_parent_edge("conf", "p-edge")
    assert DB.parent_of("conf") == "p-edge", "the edge beats everything"


def test_map_and_parent_of_never_disagree():
    _bind("m1", purpose="child:p1")
    _bind("m2", inherited_from="p2")
    DB.write_child_run("m3", "p3")
    DB.set_parent_edge("m4", "p4")
    m = DB.child_session_map()
    for sid in ("m1", "m2", "m3", "m4"):
        assert m.get(sid) == DB.parent_of(sid), f"{sid}: map and parent_of disagree"


def test_the_fill_writes_the_edge_table_and_is_idempotent():
    _bind("fill2", purpose="child:p-fill")
    first = DB.fill_parent_edges(apply=True)
    assert first["applied"] >= 1
    assert DB.parent_of("fill2") == "p-fill"
    assert DB.fill_parent_edges(apply=True)["candidates"] == 0


def test_the_edge_table_exists_in_an_already_migrated_database(tmp_path, monkeypatch):
    """V5_TABLES only runs when the schema version changes. A table added later
    must reach an install that already migrated - that is LATE_TABLES."""
    import importlib
    import sqlite3

    db = importlib.import_module("hermes_treeps.db")
    path = tmp_path / "old.db"
    # A database that already carries the current version and the old tables.
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
    conn.execute("DROP TABLE IF EXISTS session_edges")
    conn.commit()
    conn.close()

    fresh = db.connect_to(path if isinstance(path, str) else str(path))
    names = {r[0] for r in fresh.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "session_edges" in names, "a migrated database must still gain the edge table"
