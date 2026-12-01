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
