"""Dirty-tree guard and vcs-aware teardown (DES/architecture.md).

TODO 13+14: the dirty check is fail-closed, retirement removes through the
VCS (never a bare rmtree) and holds on partial failure, and a dirty or
plain-directory child tree is HELD + reported instead of deleted.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from plugin_loader import STORE, VCS, importlib

REC = importlib.import_module("hermes_treeps.reconcile")
WorkspaceError = VCS.WorkspaceError


def _git_repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True, capture_output=True,
    )
    return repo


def _jj_repo_with_child(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["jj", "git", "init", "--colocate", str(repo)], check=True, capture_output=True)
    subprocess.run(["jj", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    child = tmp_path / "ws" / "repo-child-abc123"
    child.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["jj", "workspace", "add", str(child), "--name", child.name],
        cwd=repo, check=True, capture_output=True,
    )
    return repo, child


# ── dirty(): fail-closed ─────────────────────────────────────────────────────


def test_dirty_treats_a_plain_directory_as_dirty(tmp_path):
    """A directory that is neither jj nor a git checkout is held, not clean."""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert VCS.dirty(plain) is True


def test_dirty_fails_closed_on_a_nonzero_status_exit(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path)
    monkeypatch.setattr(
        VCS, "_run_raw",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""),
    )
    assert VCS.dirty(repo) is True


def test_dirty_fails_closed_on_any_stderr(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path)
    monkeypatch.setattr(
        VCS, "_run_raw",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "warning: corrupt index"),
    )
    assert VCS.dirty(repo) is True


def test_dirty_is_false_only_for_a_clean_git_checkout(tmp_path):
    repo = _git_repo(tmp_path)
    assert VCS.dirty(repo) is False
    (repo / "new.txt").write_text("unsaved work\n")
    assert VCS.dirty(repo) is True


# ── retire(): vcs-aware teardown ─────────────────────────────────────────────


def _wire_retire(monkeypatch, repo: Path, ws: Path):
    monkeypatch.setattr(STORE, "find_workspace", lambda slug: ws)
    monkeypatch.setattr(STORE, "find_repo", lambda name: repo)
    monkeypatch.setattr(STORE, "open_prs", lambda path: ([], True))
    monkeypatch.setattr(STORE, "dirty", lambda path: False)
    monkeypatch.setattr(STORE, "unpushed_commits", lambda path: False)
    monkeypatch.setattr(STORE, "_workspace_branches", lambda path: {"ws"})
    STORE.write_record(
        ws,
        {
            "repo": "repo", "slug": ws.name, "path": str(ws),
            "vcs": "git", "purpose": "", "sessions": [], "created_at": "2020-01-01T00:00:00",
        },
    )


def test_retire_removes_a_git_worktree_through_git_and_deletes_the_branch(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path)
    ws = tmp_path / "ws"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "ws", str(ws), "HEAD"],
        check=True, capture_output=True,
    )
    _wire_retire(monkeypatch, repo, ws)

    STORE.retire("ws", force=True)

    assert not ws.exists(), "the worktree directory should be gone"
    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list"], check=True, capture_output=True, text=True
    ).stdout
    assert "ws" not in branches.split(), branches
    assert STORE.db.read_workspace(str(ws)) is None


def test_retire_holds_the_tree_and_rows_on_teardown_failure(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path)
    ws = tmp_path / "ws"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "ws", str(ws), "HEAD"],
        check=True, capture_output=True,
    )
    _wire_retire(monkeypatch, repo, ws)

    def boom(*a, **k):
        raise WorkspaceError("simulated worktree remove failure")

    monkeypatch.setattr(STORE._vcs, "forget_workspace", boom)
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [])

    with pytest.raises(WorkspaceError):
        STORE.retire("ws", force=True)

    assert ws.exists(), "the tree must be left on a partial failure"
    record = STORE.db.read_workspace(str(ws))
    assert record is not None, "the ledger row must survive a partial teardown"
    assert record.get("teardown_hold"), record

    found = REC.drift()
    holds = found.get("worktree_teardown_hold") or []
    assert [h["slug"] for h in holds] == ["ws"], found


# ── child reclaim: dirty / plain trees are held ──────────────────────────────


def _child_record(ws: Path):
    STORE.write_record(
        ws,
        {
            "repo": "repo", "slug": ws.name, "path": str(ws),
            "vcs": "jj", "purpose": STORE.CHILD_PURPOSE_PREFIX + "parent-1",
            "sessions": ["child-1"], "created_at": "2020-01-01T00:00:00",
        },
    )
    STORE.write_state(
        "child-1",
        {
            "mode": "repo", "repo": "repo", "slug": ws.name, "path": str(ws),
            "session_ended_at": "2020-01-02T00:00:00",
        },
    )


def test_a_dirty_child_is_held_and_reported_not_deleted(tmp_path, monkeypatch):
    repo, child = _jj_repo_with_child(tmp_path)
    (child / "work.txt").write_text("the child's unsaved work\n")
    _child_record(child)
    monkeypatch.setattr(STORE, "find_repo", lambda name: repo)
    monkeypatch.setattr(STORE, "list_workspaces", lambda: [])

    out = STORE.reclaim_child_workspace(child)

    assert not out["ok"], out
    assert out["reason"] == "worktree_dirty_hold", out
    assert out["was_dirty"] is True, out
    assert child.exists(), "a dirty child tree must be held, not deleted"
    assert (child / "work.txt").read_text() == "the child's unsaved work\n"
    assert STORE.db.read_workspace(str(child)) is not None
    record = STORE.db.read_workspace(str(child))
    assert record.get("dirty_hold"), record

    found = REC.drift()
    holds = found.get("worktree_dirty_hold") or []
    assert [h["slug"] for h in holds] == [child.name], found


def test_a_plain_directory_child_is_held_never_rmtreed(tmp_path, monkeypatch):
    ws = tmp_path / "repo" / "repo-child-abcdef"
    ws.mkdir(parents=True)
    (ws / "notes.txt").write_text("keep me\n")
    _child_record(ws)
    monkeypatch.setattr(STORE, "find_repo", lambda name: tmp_path / "repo")

    out = STORE.reclaim_child_workspace(ws)

    assert not out["ok"], out
    assert out["reason"] == "worktree_dirty_hold", out
    assert ws.exists() and (ws / "notes.txt").exists()
    assert STORE.db.read_workspace(str(ws)) is not None
