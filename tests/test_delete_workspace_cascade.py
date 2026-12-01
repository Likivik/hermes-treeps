"""Deleting a workspace: who else points at it, and what must survive.

Two callers, two contracts:
  * retire/forget  -> the workspace is gone for good; its bindings go too.
  * child reclaim  -> the workspace row goes, but its binding is EVIDENCE:
    capacity.ended_open_rows() reads binding.session_ended_at to close a ghost
    capacity row (the #68 fix). Cascading here would re-open that leak.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

DB = plugin_loader.STORE.db
CAP = plugin_loader.PLUGIN.capacity


def _workspace(repo: str, slug: str, path: str = "") -> None:
    DB.write_workspace({"repo": repo, "slug": slug, "path": path or f"/tmp/{repo}-{slug}"})


def test_default_keeps_bindings_and_removes_the_rest():
    _workspace("repo-a", "ws1")
    DB.write_binding("s1", {"repo": "repo-a", "slug": "ws1", "path": "/tmp/repo-a-ws1"})
    counts = DB.delete_workspace("repo-a", "ws1")
    assert counts["workspaces"] == 1
    assert counts["bindings"] == 0, "default must not touch bindings"
    assert DB.read_binding("s1") is not None


def test_include_bindings_removes_them():
    _workspace("repo-a", "ws2")
    DB.write_binding("s2", {"repo": "repo-a", "slug": "ws2", "path": "/tmp/a-ws2"})
    DB.write_binding("s3", {"repo": "repo-a", "slug": "ws2", "path": "/tmp/a-ws2"})
    counts = DB.delete_workspace("repo-a", "ws2", include_bindings=True)
    assert counts == {"workspaces": 1, "sessions": 0, "bindings": 2}
    assert DB.read_binding("s2") is None and DB.read_binding("s3") is None


def test_a_same_named_slug_in_another_repo_survives():
    _workspace("repo-a", "shared")
    _workspace("repo-b", "shared")
    DB.write_binding("sa", {"repo": "repo-a", "slug": "shared", "path": "/tmp/a"})
    DB.write_binding("sb", {"repo": "repo-b", "slug": "shared", "path": "/tmp/b"})
    DB.delete_workspace("repo-a", "shared", include_bindings=True)
    assert DB.read_binding("sb") is not None, "the other repo's binding is not ours to delete"


def test_reclaim_keeps_the_capacity_evidence():
    """The #68 regression guard: a reclaimed child's binding still closes its row."""
    _workspace("repo-a", "child-1")
    DB.write_binding("20261127_000000_kid", {"repo": "repo-a", "slug": "child-1", "path": "/tmp/kid"})
    CAP.record_start("sa-0-kid", child_session_id="20261127_000000_kid")
    DB.write_binding(
        "20261127_000000_kid",
        {"repo": "repo-a", "slug": "child-1", "path": "/tmp/kid", "session_ended_at": "2026-11-27T01:00:00"},
    )
    DB.delete_workspace("repo-a", "child-1")  # the reclaim path's call
    ghosts = [r for r in CAP.ended_open_rows() if r.get("subagent_id") == "sa-0-kid"]
    assert len(ghosts) == 1, "deleting the workspace row must not blind the ghost closer"
