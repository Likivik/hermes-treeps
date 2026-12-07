"""A repo's identity is its remote, not the name of its directory."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
STORE = plugin_loader.STORE


def _jj_repo(path: Path, remote: str = "") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["jj", "git", "init", "--colocate", str(path)], check=True, capture_output=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote],
                       check=True, capture_output=True)
    return path


# ── the reported bug: one name, two roots ───────────────────────────────────

def test_find_repo_refuses_a_name_that_exists_under_two_roots(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    for base in (a, b):
        _jj_repo(base / "proj")
    monkeypatch.setattr(STORE, "repo_roots", lambda: [a, b])

    with pytest.raises(STORE.WorkspaceError) as exc:
        STORE.find_repo("proj")
    assert "more than one" in str(exc.value), exc.value
    assert str(a / "proj") in str(exc.value) and str(b / "proj") in str(exc.value), exc.value


def test_find_repo_still_resolves_a_unique_name(tmp_path, monkeypatch):
    (tmp_path / "only").mkdir()
    repo = _jj_repo(tmp_path / "only" / "proj")
    monkeypatch.setattr(STORE, "repo_roots", lambda: [tmp_path / "only"])
    assert STORE.find_repo("proj") == repo


# ── identity from the remote ────────────────────────────────────────────────

@pytest.mark.parametrize(
    "remote,expected",
    [
        ("git@github.com:Likivik/proj.git", "github.com/likivik/proj"),
        ("https://github.com/Likivik/proj.git", "github.com/likivik/proj"),
        ("https://github.com/Likivik/proj", "github.com/likivik/proj"),
        ("https://serenity.oryx-galaxy.ts.net/likivik/achiyon.git",
         "serenity.oryx-galaxy.ts.net/likivik/achiyon"),
        ("ssh://git@github.com/Likivik/proj.git", "github.com/likivik/proj"),
        ("file:///srv/git/proj.git", "file/local/srv/git/proj"),
    ],
)
def test_the_id_is_derived_from_the_remote(tmp_path, remote, expected):
    repo = _jj_repo(tmp_path / "r", remote=remote)
    assert STORE.repo_id(repo) == expected


def test_two_clones_of_one_remote_share_an_id(tmp_path):
    one = _jj_repo(tmp_path / "a" / "proj", remote="git@github.com:Likivik/proj.git")
    two = _jj_repo(tmp_path / "b" / "proj", remote="git@github.com:Likivik/proj.git")
    assert STORE.repo_id(one) == STORE.repo_id(two)


def test_a_repo_without_a_remote_is_identified_by_its_path(tmp_path):
    repo = _jj_repo(tmp_path / "local")
    assert STORE.repo_id(repo) == f"local:{repo.resolve()}"


def test_the_same_name_from_different_remotes_is_two_repos(tmp_path):
    """The fork case: same directory name, different origin."""
    mine = _jj_repo(tmp_path / "a" / "proj", remote="git@github.com:Likivik/proj.git")
    upstream = _jj_repo(tmp_path / "b" / "proj", remote="git@github.com:someone/proj.git")
    assert STORE.repo_id(mine) != STORE.repo_id(upstream)


# ── the registry ────────────────────────────────────────────────────────────

def test_register_repo_records_the_origin(tmp_path):
    repo = _jj_repo(tmp_path / "proj", remote="git@github.com:Likivik/proj.git")
    ident = STORE.register_repo(repo)
    row = PLUGIN.db.repo_by_id(ident)
    assert row and row["path"] == str(repo.resolve())
    assert row["origin_url"].endswith("Likivik/proj.git")


def test_register_repo_is_idempotent(tmp_path):
    repo = _jj_repo(tmp_path / "proj", remote="git@github.com:Likivik/proj.git")
    first = STORE.register_repo(repo)
    second = STORE.register_repo(repo)
    assert first == second
    assert len([r for r in PLUGIN.db.repo_rows() if r["id"] == first]) == 1


def test_register_repo_notices_a_swap(tmp_path):
    """Same path, different origin: the registry must not pretend it is the same repo."""
    repo = _jj_repo(tmp_path / "proj", remote="git@github.com:Likivik/proj.git")
    first = STORE.register_repo(repo)
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin",
                    "git@github.com:someone/proj.git"], check=True, capture_output=True)
    second = STORE.register_repo(repo)
    assert second != first
    assert PLUGIN.db.repo_by_id(first)["path"] == str(repo.resolve()), "the old id keeps its history"


# ── the marker is keyed by identity, not path ───────────────────────────────

def test_the_checkout_gate_is_keyed_by_identity(tmp_path):
    """A dry run writes nothing, so this uses a real origin that resolves."""
    origin = tmp_path / "o.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "one"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:main"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main"],
                   check=True, capture_output=True)

    repo = tmp_path / "proj"
    subprocess.run(["jj", "git", "clone", "--colocate", str(origin), str(repo)],
                   check=True, capture_output=True)
    PLUGIN.refresh.refresh(repo, session_id="id-keyed", apply=True, now=1000.0, force=True)

    keys = {k for k in PLUGIN.db.kv_keys("checkout_check:")}
    assert keys == {f"checkout_check:{STORE.repo_id(repo)}"}, keys
    assert keys != {f"checkout_check:{repo}"}, "the path must not be the key"


# ── the failures become visible ─────────────────────────────────────────────

def test_reconcile_reports_a_name_with_two_remotes(tmp_path):
    import importlib
    rec = importlib.import_module("hermes_treeps.reconcile")
    _jj_repo(tmp_path / "a" / "proj", remote="git@github.com:Likivik/proj.git")
    _jj_repo(tmp_path / "b" / "proj", remote="git@github.com:someone/proj.git")
    STORE.register_repo(tmp_path / "a" / "proj")
    STORE.register_repo(tmp_path / "b" / "proj")
    out = rec.drift()
    assert [r["repo"] for r in out["repo_name_ambiguous"]] == ["proj"], out["repo_name_ambiguous"]


def test_reconcile_reports_a_swapped_origin(tmp_path):
    import importlib
    rec = importlib.import_module("hermes_treeps.reconcile")
    repo = _jj_repo(tmp_path / "proj", remote="git@github.com:Likivik/proj.git")
    STORE.register_repo(repo)
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin",
                    "git@github.com:someone/proj.git"], check=True, capture_output=True)
    out = rec.drift()
    assert len(out["repo_id_mismatch"]) == 1, out["repo_id_mismatch"]
    assert "someone/proj" in out["repo_id_mismatch"][0]["reason"]


def test_a_refresh_registers_the_repo(tmp_path):
    repo = _jj_repo(tmp_path / "proj", remote="git@github.com:Likivik/proj.git")
    PLUGIN.refresh.refresh(repo, apply=False, now=1.0, force=True)
    row = PLUGIN.db.repo_by_id(STORE.repo_id(repo))
    assert row and row["origin_url"].endswith("Likivik/proj.git")


# ── the binding carries the identity ────────────────────────────────────────

def test_a_binding_carries_the_repo_id(tmp_path):
    repo = _jj_repo(tmp_path / "proj", remote="git@github.com:Likivik/proj.git")
    STORE.write_state("sess-id", {"mode": "repo", "repo": "proj", "slug": "x", "path": str(repo)})
    row = PLUGIN.db.read_binding("sess-id")
    assert row["repo_id"] == "github.com/likivik/proj", row


def test_a_binding_without_a_path_keeps_an_empty_id(tmp_path):
    STORE.write_state("sess-chat", {"mode": "chatting", "path": None})
    assert (PLUGIN.db.read_binding("sess-chat")["repo_id"] or "") == ""


# ── the gate refuses to work on the wrong repository ────────────────────────

def test_the_gate_blocks_a_swapped_repository(tmp_path):
    import importlib

    gate = importlib.import_module("hermes_treeps.gate")
    repo = _jj_repo(tmp_path / "proj", remote="git@github.com:Likivik/proj.git")
    STORE.write_state("swap-sess", {"mode": "repo", "repo": "proj", "slug": "x", "path": str(repo)})
    state = PLUGIN.db.read_binding("swap-sess")
    assert gate._identity_block(state) is None, "nothing changed yet"

    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin",
                    "git@github.com:someone/proj.git"], check=True, capture_output=True)
    STORE.register_repo(repo)          # the session-start refresh would do this

    block = gate._identity_block(PLUGIN.db.read_binding("swap-sess"))
    assert block and block["action"] == "block", block
    assert "someone/proj" in block["message"]
    assert "github.com/likivik/proj" in block["message"]
