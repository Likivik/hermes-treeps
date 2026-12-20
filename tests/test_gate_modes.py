"""The gate's two mode seals: chatting capability block (TODO 19) and
repo-mode path confinement (TODO 20).

Spec: DES/architecture.md, "## Gate modes (decided 2026-12-20)".
"""

from __future__ import annotations

import pytest
from plugin_loader import GATE, PLUGIN, STORE

CHAT_MUTATING = (
    "terminal",
    "execute_code",
    "write_file",
    "patch",
    "browser_exec",
    "computer_use",
    "cronjob_manage",
    "process_manage",
)


def _gate(tool: str, sid: str, **kw):
    return PLUGIN._on_pre_tool_call(tool_name=tool, session_id=sid, **kw)


def _repo_mode(tmp_path, monkeypatch, sid: str = "sid-repo-mode"):
    """A session bound to a workspace in repo-a, with repo-b as a sibling repo."""
    repo_dir = tmp_path / "repos"
    repo_a = repo_dir / "repo-a"
    repo_b = repo_dir / "repo-b"
    for r in (repo_a, repo_b):
        (r / ".git").mkdir(parents=True)
    ws = repo_dir / ".workspaces" / "repo-a" / "slug-a"
    ws.mkdir(parents=True)
    monkeypatch.setenv("HERMES_TREEPS_REPO_DIR", str(repo_dir))
    STORE.db.reset()
    STORE.write_state(sid, {"mode": "repo", "repo": "repo-a", "slug": "slug-a", "path": str(ws)})
    return sid, repo_a, repo_b, ws


# ── TODO 19: chatting-mode capability block ──────────────────────────────────


@pytest.mark.parametrize("tool", CHAT_MUTATING)
def test_chatting_blocks_the_mutating_tool_set(state_home, tool):
    """chatting is talk-only: every mutating capability is refused, with ws_new.

    Prevents: a talk-only session running shell commands or writing files in
    whatever cwd it inherited (the gateway dir / hermes home).
    """
    STORE.mark_chatting("sid-chat-block")
    res = _gate(tool, "sid-chat-block")
    assert res is not None, f"chatting must block {tool}"
    assert res["action"] == "block"
    assert "ws_new" in res["message"], res["message"]


@pytest.mark.parametrize("tool", ("read_file", "search_files"))
def test_chatting_keeps_reads_open(state_home, tool):
    """Read-only diagnosis is never gated, including in chatting mode."""
    STORE.mark_chatting("sid-chat-read")
    assert _gate(tool, "sid-chat-read") is None


def test_chatting_does_not_block_delegate_task(state_home):
    """delegate_task is not in the capability set: a chatting parent may delegate."""
    STORE.mark_chatting("sid-chat-delegate")
    assert _gate("delegate_task", "sid-chat-delegate") is None


def test_chatting_block_message_routes_to_ws_new(state_home):
    """The chatting block tells the agent the sanctioned route out."""
    STORE.mark_chatting("sid-chat-msg")
    res = _gate("terminal", "sid-chat-msg")
    assert res is not None
    msg = res["message"]
    assert "chatting" in msg.lower(), msg
    assert "ws_new" in msg, msg
    assert "read_file" in msg, msg


def test_chatting_mode_block_fails_closed_on_a_broken_binding_read(monkeypatch, state_home):
    """If the binding cannot be read the gate must not crash and must block mutators."""
    def boom(*a, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(PLUGIN.store, "read_state", boom)
    res = _gate("terminal", "sid-chat-broken")
    assert res is not None and res["action"] == "block"
    assert _gate("read_file", "sid-chat-broken") is None


# ── TODO 20: repo-mode path confinement ──────────────────────────────────────


def test_repo_mode_blocks_terminal_workdir_in_another_repo(tmp_path, monkeypatch, state_home):
    """A bound repo session may not run its shell's workdir in another repo."""
    sid, _repo_a, repo_b, ws = _repo_mode(tmp_path, monkeypatch)
    res = _gate("terminal", sid, args={"command": "ls", "workdir": str(repo_b)})
    assert res is not None, "terminal workdir in another repo must be blocked"
    assert res["action"] == "block"
    assert str(ws) in res["message"], res["message"]
    assert "ws_new" in res["message"], res["message"]


def test_repo_mode_blocks_write_file_in_another_repo(tmp_path, monkeypatch, state_home):
    """write_file targeting another repo root is refused."""
    sid, _repo_a, repo_b, ws = _repo_mode(tmp_path, monkeypatch)
    res = _gate("write_file", sid, args={"path": str(repo_b / "x.py"), "content": ""})
    assert res is not None
    assert res["action"] == "block"
    assert str(ws) in res["message"], res["message"]
    assert "ws_new" in res["message"], res["message"]


def test_repo_mode_blocks_patch_in_another_repo(tmp_path, monkeypatch, state_home):
    """patch targeting another repo root is refused."""
    sid, _repo_a, repo_b, ws = _repo_mode(tmp_path, monkeypatch)
    res = _gate("patch", sid, args={"path": str(repo_b / "x.py"), "old": "a", "new": "b"})
    assert res is not None
    assert res["action"] == "block"
    assert str(ws) in res["message"], res["message"]


def test_repo_mode_allows_targets_inside_the_bound_workspace(tmp_path, monkeypatch, state_home):
    """The bound workspace itself is always writable/run-able."""
    sid, _repo_a, _repo_b, ws = _repo_mode(tmp_path, monkeypatch)
    assert _gate("terminal", sid, args={"command": "ls", "workdir": str(ws)}) is None
    assert _gate("write_file", sid, args={"path": str(ws / "x.py")}) is None
    assert _gate("patch", sid, args={"path": str(ws / "x.py")}) is None


def test_repo_mode_allows_tmp_and_hermes_home_and_scratch(tmp_path, monkeypatch, state_home):
    """scratch, /tmp and hermes home stay allowed."""
    sid, _repo_a, _repo_b, _ws = _repo_mode(tmp_path, monkeypatch)
    assert _gate("write_file", sid, args={"path": str(tmp_path / "scratch.txt")}) is None
    home = STORE.hermes_home()
    assert _gate("write_file", sid, args={"path": str(home / "cache" / "scratch" / "s.txt")}) is None
    assert _gate("terminal", sid, args={"command": "ls", "workdir": "/tmp"}) is None


@pytest.mark.parametrize("tool", ("read_file", "search_files"))
def test_repo_mode_reads_are_never_confined(tmp_path, monkeypatch, state_home, tool):
    """Read-only diagnosis stays available across repo boundaries."""
    sid, _repo_a, repo_b, _ws = _repo_mode(tmp_path, monkeypatch)
    assert _gate(tool, sid, args={"path": str(repo_b)}) is None


@pytest.mark.parametrize("tool", ("ws_new", "ws_doctor", "ws_status", "ws_chatting", "ws_prepare"))
def test_treeps_tools_are_exempt_from_confinement(tmp_path, monkeypatch, state_home, tool):
    """The treeps tools are the sanctioned rebind route - never confined."""
    sid, _repo_a, repo_b, _ws = _repo_mode(tmp_path, monkeypatch)
    assert _gate(tool, sid, args={"path": str(repo_b)}) is None


def test_repo_mode_confinement_fails_open_on_scan_error(tmp_path, monkeypatch, state_home):
    """The confinement scan fails open on a scan error without crashing the gate."""
    sid, _repo_a, repo_b, _ws = _repo_mode(tmp_path, monkeypatch)

    def boom(*a, **kw):
        raise OSError("scan failed")

    monkeypatch.setattr(GATE.discovery, "local_repos", boom)
    res = _gate("write_file", sid, args={"path": str(repo_b / "x.py")})
    assert res is None, "a broken repo scan must not crash the gate or block writes"


def test_repo_mode_non_path_tools_are_not_confined(tmp_path, monkeypatch, state_home):
    """Tools with no path/workdir parameter carry nothing parameter-level to check."""
    sid, _repo_a, _repo_b, _ws = _repo_mode(tmp_path, monkeypatch)
    assert _gate("execute_code", sid, args={"code": "print(1)"}) is None
    assert _gate("browser_exec", sid, args={"code": "print(1)"}) is None
    assert _gate("process_manage", sid, args={"action": "list"}) is None
