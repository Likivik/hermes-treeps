"""vcs.py: one adapter for jj and git, and an explicit choice between them.

The plugin used to hard-wire jj in some places and git in others, and the
choice was implicit (whatever the repo happened to contain). The adapter makes
it explicit and configurable - and a forced choice that contradicts the repo
on disk is REFUSED rather than half-applied.
"""

from __future__ import annotations

import subprocess

import pytest
from plugin_loader import VCS

WorkspaceError = VCS.WorkspaceError


def _plain_repo(tmp_path, name="plain"):
    """A real git repo (git, not jj) with one commit.

    WHY a commit: create_workspace verifies the base revision exists, so an
    empty directory cannot answer for HEAD.
    """
    d = tmp_path / name
    d.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(d)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(d), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True, capture_output=True)
    return d


def _jj_repo(tmp_path, name="jjrepo"):
    """A REAL jj repo.

    WHY real and not just a .jj directory: create_workspace now verifies the
    base revision exists before adding a workspace, and a fake .jj cannot
    answer that question.
    """
    d = tmp_path / name
    d.mkdir(parents=True)
    subprocess.run(["jj", "git", "init", "--colocate", str(d)], check=True, capture_output=True)
    return d


# ── detection ────────────────────────────────────────────────────────────────


def test_detect_follows_the_repo(tmp_path):
    """A repo with .jj is jj; anything else is git."""
    assert VCS.detect(_jj_repo(tmp_path)) == VCS.JJS
    assert VCS.detect(_plain_repo(tmp_path)) == VCS.GIT


# ── the policy ───────────────────────────────────────────────────────────────


def test_auto_picks_git_for_a_plain_repo(tmp_path):
    """``auto`` follows the repo: no .jj means git."""
    assert VCS.resolve(_plain_repo(tmp_path), "auto") == VCS.GIT


def test_auto_picks_jj_for_a_jj_repo(tmp_path):
    """``auto`` follows the repo: a .jj directory means jj."""
    assert VCS.resolve(_jj_repo(tmp_path), "auto") == VCS.JJS


def test_auto_defaults_to_auto(tmp_path):
    """The default policy is ``auto``."""
    assert VCS.resolve(_plain_repo(tmp_path)) == VCS.GIT


def test_vcs_git_on_a_jj_repo_is_refused_with_a_clear_message(tmp_path):
    """A forced choice that contradicts the repo is REFUSED, not half-applied.

    WHY: a git worktree cannot be added to a jj repo. Silently using jj (or
    silently using git and failing halfway) is how a workspace ends up
    registered in one VCS and cleaned up in another.
    """
    repo = _jj_repo(tmp_path)
    with pytest.raises(WorkspaceError) as exc:
        VCS.resolve(repo, "git")
    msg = str(exc.value)
    assert "git" in msg and "jj" in msg, msg
    assert str(repo) in msg, msg


def test_vcs_jj_on_a_git_repo_is_refused_with_a_clear_message(tmp_path):
    """The mirror image: jj cannot be forced onto a plain git repo."""
    repo = _plain_repo(tmp_path)
    with pytest.raises(WorkspaceError) as exc:
        VCS.resolve(repo, "jj")
    msg = str(exc.value)
    assert "jj" in msg and "git" in msg, msg


def test_a_matching_forced_choice_is_accepted(tmp_path):
    """Forcing the VCS the repo actually uses is fine."""
    assert VCS.resolve(_jj_repo(tmp_path), "jj") == VCS.JJS
    assert VCS.resolve(_plain_repo(tmp_path), "git") == VCS.GIT


def test_an_unknown_vcs_is_refused_and_names_the_choices(tmp_path):
    """A typo in the configuration fails loudly."""
    with pytest.raises(WorkspaceError) as exc:
        VCS.resolve(_plain_repo(tmp_path), "hg")
    msg = str(exc.value)
    assert "hg" in msg, msg
    assert "auto" in msg and "jj" in msg and "git" in msg, msg


# ── the workspace lifecycle goes through the adapter ─────────────────────────


def test_create_workspace_uses_jj_for_a_jj_repo(tmp_path):
    """A jj repo gets a jj workspace - and the runner is the one we passed."""
    repo = _jj_repo(tmp_path)
    calls = []
    kind = VCS.create_workspace(
        repo, tmp_path / "ws", "ws", vcs="auto", revision="@", fetch=False,
        runner=lambda cmd, cwd=None: calls.append((list(cmd), cwd)),
    )
    assert kind == VCS.JJS
    assert calls, "no command was run"
    assert calls[0][0][:2] == ["jj", "workspace"], calls
    assert calls[0][1] == repo, calls


def test_create_workspace_uses_git_for_a_plain_repo(tmp_path):
    """A plain repo gets a git worktree."""
    repo = _plain_repo(tmp_path)
    calls = []
    kind = VCS.create_workspace(
        repo, tmp_path / "ws", "ws", vcs="auto", revision="HEAD", fetch=False,
        runner=lambda cmd, cwd=None: calls.append((list(cmd), cwd)),
    )
    assert kind == VCS.GIT
    assert calls[0][0][:2] == ["git", "worktree"], calls
    assert calls[0][1] == repo, calls


def test_create_workspace_refuses_a_contradicting_policy(tmp_path):
    """The policy is checked before any command is run."""
    repo = _jj_repo(tmp_path)
    calls = []
    with pytest.raises(WorkspaceError):
        VCS.create_workspace(
            repo, tmp_path / "ws", "ws", vcs="git",
            runner=lambda cmd, cwd=None: calls.append((list(cmd), cwd)),
        )
    assert not calls, f"a command was run despite the refusal: {calls}"


# ── the base revision, and undoing a failed add ─────────────────────────────

def test_the_add_names_the_revision_explicitly(tmp_path):
    """A jj add must never inherit the shared checkout's @-."""
    repo = _jj_repo(tmp_path)
    calls = []
    VCS.create_workspace(
        repo, tmp_path / "ws", "ws", vcs="auto", revision="@", fetch=False,
        runner=lambda cmd, cwd=None: calls.append(list(cmd)),
    )
    assert "--revision" in calls[0], calls
    assert calls[0][calls[0].index("--revision") + 1] == "@", calls


def test_a_missing_revision_fails_loudly_and_cleans_up(tmp_path):
    """The add itself refuses - and the failure is named, rolled back, not silent."""
    repo = _jj_repo(tmp_path)
    with pytest.raises(WorkspaceError) as exc:
        VCS.create_workspace(
            repo, tmp_path / "ws", "ws", vcs="auto", revision="no-such-branch@origin", fetch=False
        )
    msg = str(exc.value)
    assert "no-such-branch@origin" in msg, msg
    assert "rolled back" in msg, msg
    assert not (tmp_path / "ws").exists()


def test_a_failed_add_leaves_nothing_behind(tmp_path):
    """No directory, no worktree entry, no jj workspace record."""
    repo = _jj_repo(tmp_path)
    dest = tmp_path / "ws"

    def explode(cmd, cwd=None):
        dest.mkdir(parents=True, exist_ok=True)  # the half-populated dir
        (dest / "junk").write_text("half done")
        raise WorkspaceError("simulated add failure")

    with pytest.raises(WorkspaceError) as exc:
        VCS.create_workspace(
            repo, dest, "ws", vcs="auto", revision="@", fetch=False, runner=explode
        )
    assert "rolled back" in str(exc.value), exc.value
    assert not dest.exists(), "the half-populated directory survived"
    listing = subprocess.run(["jj", "--repository", str(repo), "workspace", "list"],
                             capture_output=True, text=True).stdout
    assert "ws:" not in listing, listing


def test_the_git_path_forks_from_the_named_base(tmp_path):
    repo = _plain_repo(tmp_path)
    calls = []
    VCS.create_workspace(
        repo, tmp_path / "ws", "ws", vcs="auto", revision="HEAD", fetch=False,
        runner=lambda cmd, cwd=None: calls.append(list(cmd)),
    )
    assert calls[0][-1] == "HEAD", calls


def test_default_revision_is_the_trunk_bookmark(tmp_path):
    assert VCS.default_revision(tmp_path, VCS.JJS) == "main@origin"
    assert VCS.default_revision(tmp_path, VCS.GIT) == "origin/main"


# ── the rollback may only remove what the add created ───────────────────────

def test_a_failed_add_never_forgets_an_existing_workspace(tmp_path):
    """The slug can collide with a live workspace name - `default` is the fatal one.

    Reproduced before the fix: a failed add of slug `default` ran
    `jj workspace forget default`, unregistering the shared checkout, and jj
    re-created its working copy under a NEW commit id.
    """
    repo = _jj_repo(tmp_path)
    before = subprocess.run(["jj", "--repository", str(repo), "workspace", "list"],
                            capture_output=True, text=True).stdout
    with pytest.raises(WorkspaceError):
        VCS.create_workspace(repo, tmp_path / "ws", "default", vcs="auto",
                             revision="no-such@origin", fetch=False)
    after = subprocess.run(["jj", "--repository", str(repo), "workspace", "list"],
                           capture_output=True, text=True).stdout
    assert "default" in after, after
    assert before.splitlines()[0].split(" ")[2] == after.splitlines()[0].split(" ")[2], (
        "the shared workspace's working-copy commit changed"
    )


def test_the_slug_stays_usable_after_a_failed_add(tmp_path):
    repo = _jj_repo(tmp_path)
    dest = tmp_path / "ws"
    with pytest.raises(WorkspaceError):
        VCS.create_workspace(repo, dest, "reusable", vcs="auto",
                             revision="no-such@origin", fetch=False)
    calls = []
    VCS.create_workspace(repo, dest, "reusable", vcs="auto", revision="@", fetch=False,
                         runner=lambda cmd, cwd=None: calls.append(list(cmd)))
    assert calls, "the slug could not be created again"


def test_the_git_branch_is_deleted_when_the_add_failed(tmp_path):
    """`git worktree add -b` creates the branch BEFORE it fails on a bad dest."""
    repo = _plain_repo(tmp_path)
    dest = tmp_path / "blocked"
    dest.write_text("a file where the directory should go")  # makes the add fail

    with pytest.raises(WorkspaceError):
        VCS.create_workspace(repo, dest, "leaky", vcs="auto", revision="HEAD", fetch=False)

    branches = subprocess.run(["git", "-C", str(repo), "branch", "--list"],
                              capture_output=True, text=True).stdout
    assert "leaky" not in branches, branches
    assert dest.exists() and dest.is_file(), "rollback must not delete something it did not create"


def test_a_file_at_the_destination_survives_the_rollback(tmp_path):
    repo = _jj_repo(tmp_path)
    dest = tmp_path / "file-not-dir"
    dest.write_text("precious")
    with pytest.raises(WorkspaceError):
        VCS.create_workspace(repo, dest, "x", vcs="auto", revision="@", fetch=False)
    assert dest.read_text() == "precious"
