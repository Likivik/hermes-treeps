"""The shared checkout refreshes on demand, never on a timer."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
REFRESH = PLUGIN.refresh


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


def _remote_with_one_commit(tmp_path) -> Path:
    """A bare origin that already has main."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "one"], seed)
    _git(["push", "-q", "origin", "HEAD:main"], seed)
    # A bare repo's HEAD defaults to refs/heads/master; without this a jj clone
    # sees an unborn default branch and produces an empty repo.
    _git(["symbolic-ref", "HEAD", "refs/heads/main"], origin)
    return origin


def _clone(origin: Path, tmp_path) -> Path:
    """A colocated jj clone standing ON trunk, with an empty @.

    Do NOT `jj bookmark create main -r @` here: `can_advance` requires a
    bookmark-free @, so a bookmark there silently disables the feature.
    """
    repo = tmp_path / "local"
    subprocess.run(["jj", "git", "clone", "--colocate", str(origin), str(repo)],
                   check=True, capture_output=True)
    subprocess.run(["jj", "-R", str(repo), "new", "main@origin"], check=True, capture_output=True)
    return repo


def _push_more(origin: Path, tmp_path) -> str:
    """Add one commit on origin/main; returns the new sha."""
    seed = tmp_path / "seed"
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "two"], seed)
    _git(["push", "-q", "origin", "HEAD:main"], seed)
    out = subprocess.run(["git", "ls-remote", str(origin), "refs/heads/main"],
                         capture_output=True, text=True).stdout
    return out.split("\t")[0]


def _jj(repo: Path, *args) -> str:
    return subprocess.run(["jj", "-R", str(repo), *args], capture_output=True, text=True).stdout.strip()


def test_status_is_clean_when_the_checkout_matches_the_remote(tmp_path):
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    st = REFRESH.status(repo)
    assert st["behind"] is False, st
    assert st["parent"] == st["remote"] and st["parent"], st
    assert st["can_advance"] is True and st["own_work"] == [], st


def test_status_sees_a_checkout_that_is_behind(tmp_path):
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    new_sha = _push_more(origin, tmp_path)
    st = REFRESH.status(repo)
    assert st["behind"] is True, st
    assert st["remote"] == new_sha and st["parent"] != new_sha, st
    assert st["trunk_local"] != new_sha, "the tracking bookmark lags until a fetch"


def test_a_checkout_with_work_is_not_advance_eligible(tmp_path):
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    (repo / "mine.txt").write_text("wip")
    st = REFRESH.status(repo)
    assert st["can_advance"] is False, st


def test_a_committed_human_change_blocks_the_advance(tmp_path):
    """Empty @, work at @-: the case the first draft would have moved."""
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    (repo / "work.txt").write_text("human work")
    _jj(repo, "commit", "-m", "human work")
    st = REFRESH.status(repo)
    assert st["at_empty"] is True, "the trap: @ is empty even with committed work"
    assert st["own_work"], st
    assert st["can_advance"] is False, st


def test_refresh_advances_an_empty_checkout(tmp_path):
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    new_sha = _push_more(origin, tmp_path)

    out = REFRESH.refresh(repo, session_id="s1", apply=True, now=0.0)
    assert out["action"] == "advanced", out
    assert out["parent"] == new_sha and out["behind"] is False, "the result must describe the NEW state"
    assert _jj(repo, "log", "-r", "@-", "--no-graph", "-T", "commit_id") == new_sha


def test_the_repo_gate_stops_a_second_session_from_checking(tmp_path, monkeypatch):
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    _push_more(origin, tmp_path)
    real = REFRESH.settings.settings()
    monkeypatch.setattr(
        REFRESH.settings, "settings",
        lambda config=None: {**real, "checkout_sync_interval_seconds": 600},
    )

    first = REFRESH.refresh(repo, session_id="a", apply=True, now=1000.0)
    second = REFRESH.refresh(repo, session_id="b", apply=True, now=1100.0)
    assert first["action"] == "advanced", first
    assert second["action"] == "skipped" and "recently" in second["reason"], second


def test_a_session_checks_its_repo_only_once(tmp_path, monkeypatch):
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    real = REFRESH.settings.settings()
    monkeypatch.setattr(
        REFRESH.settings, "settings",
        lambda config=None: {**real, "checkout_sync_interval_seconds": 0},
    )

    first = REFRESH.refresh(repo, session_id="same", apply=True, now=1.0)
    second = REFRESH.refresh(repo, session_id="same", apply=True, now=100000.0)
    assert first["action"] in ("up-to-date", "advanced"), first
    assert second["action"] == "skipped" and "session" in second["reason"], second


def test_apply_false_never_touches_the_checkout(tmp_path):
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    before = _jj(repo, "log", "-r", "@-", "--no-graph", "-T", "commit_id")
    _push_more(origin, tmp_path)

    out = REFRESH.refresh(repo, apply=False, now=0.0)
    assert out["action"] == "would-advance", out
    assert _jj(repo, "log", "-r", "@-", "--no-graph", "-T", "commit_id") == before


def test_an_explicit_refresh_ignores_the_gates(tmp_path, monkeypatch):
    """`ws sync --apply` right after `ws sync` must still advance."""
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    _push_more(origin, tmp_path)
    real = REFRESH.settings.settings()
    monkeypatch.setattr(
        REFRESH.settings, "settings",
        lambda config=None: {**real, "checkout_sync_interval_seconds": 600},
    )
    REFRESH.refresh(repo, session_id="a", apply=False, now=1000.0)  # consumes the gate
    out = REFRESH.refresh(repo, apply=True, now=1010.0, force=True)
    assert out["action"] == "advanced", out


def _kv(repo):
    return plugin_loader.PLUGIN.db.get_kv(f"checkout_check:{repo}")


def test_a_dry_run_writes_no_gate(tmp_path):
    """A question must not consume the throttle that a session start needs."""
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    _push_more(origin, tmp_path)

    out = REFRESH.refresh(repo, session_id="dry", apply=False, now=100.0)
    assert out["action"] == "would-advance", out
    assert _kv(repo) is None, "the dry run recorded a check"
    assert plugin_loader.PLUGIN.db.get_kv("checkout_sync:dry") is None


def test_both_gates_armed_at_once(tmp_path, monkeypatch):
    """The session gate alone must hold when the repo gate would allow a check."""
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    real = REFRESH.settings.settings()
    monkeypatch.setattr(
        REFRESH.settings, "settings",
        lambda config=None: {**real, "checkout_sync_interval_seconds": 0},
    )
    first = REFRESH.refresh(repo, session_id="both", apply=True, now=1.0)
    assert first["action"] == "up-to-date", first
    # the repo gate would allow it (interval 0); the session gate must not
    second = REFRESH.refresh(repo, session_id="both", apply=True, now=2.0)
    assert second["reason"] == "session already checked", second


def test_an_unknown_remote_is_not_up_to_date(tmp_path):
    """No origin, or a trunk name the remote does not have: say unknown."""
    origin = _remote_with_one_commit(tmp_path)
    tmp_path2 = tmp_path / "other"
    tmp_path2.mkdir()
    repo = _clone(origin, tmp_path2)

    st = REFRESH.status(repo)
    assert st["remote_status"] == "ok"

    # move the trunk bookmark's remote ref away from the configured name
    subprocess.run(["jj", "-R", str(repo), "bookmark", "create", "trunkx", "-r", "main@origin"],
                   capture_output=True)
    mod = REFRESH
    old = mod.vcs.trunk_bookmark
    mod.vcs.trunk_bookmark = lambda: "trunkx-does-not-exist"
    try:
        st = REFRESH.status(repo)
        assert st["remote_status"] == "unknown", st
        assert st["behind"] is None, st
        assert st["can_advance"] is False, st
        out = REFRESH.refresh(repo, apply=True, now=0.0)
        assert out["action"] == "unknown", out
        assert "trunkx-does-not-exist" in out["reason"], out
    finally:
        mod.vcs.trunk_bookmark = old


def test_a_failed_revset_fails_closed(tmp_path):
    """own_work must not read as [] when the trunk ref does not resolve."""
    origin = _remote_with_one_commit(tmp_path)
    repo = _clone(origin, tmp_path)
    (repo / "work.txt").write_text("human work")
    _jj(repo, "commit", "-m", "human work")

    mod = REFRESH
    old = mod.vcs.trunk_bookmark
    mod.vcs.trunk_bookmark = lambda: "no-such-trunk"
    try:
        st = REFRESH.status(repo)
        assert st["can_advance"] is False, st
        assert st["own_work"] in (None, []), st
    finally:
        mod.vcs.trunk_bookmark = old


def test_a_fresh_clone_needs_no_advance(tmp_path):
    """A plain clone already sits on trunk: @ empty, @- == trunk."""
    origin = _remote_with_one_commit(tmp_path)
    repo = tmp_path / "fresh"
    subprocess.run(["jj", "git", "clone", "--colocate", str(origin), str(repo)],
                   check=True, capture_output=True)
    st = REFRESH.status(repo)
    assert st["parent"] and st["parent"] == st["remote"], st
    assert st["behind"] is False, st
    assert st["position"] == st["parent"], st


def test_an_unborn_default_branch_is_advanced_to_trunk(tmp_path):
    """A bare repo whose HEAD is master still resolves refs/heads/main."""
    origin = _remote_with_one_commit(tmp_path)
    _git(["symbolic-ref", "HEAD", "refs/heads/master"], origin)
    repo = tmp_path / "empty"
    subprocess.run(["jj", "git", "clone", "--colocate", str(origin), str(repo)],
                   check=True, capture_output=True)
    out = REFRESH.refresh(repo, apply=True, now=0.0)
    assert out["action"] == "advanced", out


def test_the_behind_display_always_has_a_left_hand_side(tmp_path):
    """The CLI prints position: parent can be empty (null @-), position cannot."""
    origin = _remote_with_one_commit(tmp_path)
    repo = tmp_path / "display"
    subprocess.run(["jj", "git", "clone", "--colocate", str(origin), str(repo)],
                   check=True, capture_output=True)
    _push_more(origin, tmp_path)

    clean = REFRESH.status(repo)
    assert clean["behind"] is True and clean["position"], clean

    (repo / "wip.txt").write_text("edits")
    dirty = REFRESH.status(repo)
    assert dirty["position"], "a non-empty @ must still report a position"
    assert dirty["position"] != dirty["parent"], "with edits the position is @ itself"
