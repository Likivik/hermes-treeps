"""A small VCS adapter: jj and git behind one interface.

The plugin used to hard-wire jj in some places and git in others, and the
choice was implicit (whatever the repo happened to contain). The adapter
makes it explicit and configurable:

* ``auto`` (default) - jj when the repo has a ``.jj`` directory, git otherwise.
* ``jj`` / ``git``    - forced. A forced choice that contradicts the repo on
  disk is REFUSED with a clear message rather than half-applied.

Every jj behaviour here is the one the plugin had before: ``jj workspace add``
for a new workspace, ``jj -R <repo> workspace forget`` for cleanup,
``remote_bookmarks()..@`` for "not pushed", and a colocated ``jj git init``.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

from .errors import WorkspaceError

logger = logging.getLogger(__name__)

JJS = "jj"
GIT = "git"
VCS_CHOICES = ("auto", JJS, GIT)


def detect(repo: Path) -> str:
    """Which VCS a repo uses: jj when it has a ``.jj`` directory, else git."""
    return JJS if (repo / ".jj").exists() else GIT


def resolve(repo: Path, configured: str = "auto") -> str:
    """The VCS to use for ``repo`` under the configured policy.

    ``auto`` follows the repo. An explicit ``jj``/``git`` that contradicts the
    repo on disk is refused: silently doing something else is how a workspace
    ends up registered in one VCS and cleaned up in another.
    """
    configured = (configured or "auto").lower()
    if configured not in VCS_CHOICES:
        raise WorkspaceError(
            f"invalid vcs {configured!r}: expected one of {', '.join(VCS_CHOICES)}"
        )
    actual = detect(repo)
    if configured == "auto":
        return actual
    if configured == JJS and actual != JJS:
        raise WorkspaceError(
            f"vcs=jj was requested but {repo} is a git repo (no .jj directory)"
        )
    if configured == GIT and actual == JJS:
        raise WorkspaceError(
            f"vcs=git was requested but {repo} is a jj repo (.jj present) - "
            f"a git worktree cannot be added to it"
        )
    return configured


# ── running commands ─────────────────────────────────────────────────────────


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 180) -> str:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise WorkspaceError(f"{' '.join(cmd)} failed: {(proc.stderr or proc.stdout).strip()[:400]}")
    return proc.stdout.strip()


def _run_raw(cmd: list[str], cwd: Path | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout
        )
    except Exception:
        return subprocess.CompletedProcess(cmd, 1, "", "command failed")


# ── workspace lifecycle ──────────────────────────────────────────────────────


# ── the base revision ────────────────────────────────────────────────────────
#
# WHY this is explicit: ``jj workspace add`` with no ``--revision`` bases the
# new working copy on the shared checkout's ``@-`` - whatever a human happened
# to be standing on, possibly weeks old, possibly carrying a commit that breaks
# creation. A new workspace must start from a named point or refuse.

TRUNK_FALLBACK = "main"


def trunk_bookmark() -> str:
    """The branch a new workspace forks from, unless the caller says otherwise."""
    try:
        from . import settings as _settings

        return str(_settings.settings().get("trunk_bookmark") or TRUNK_FALLBACK)
    except Exception:
        # Not silent: a repo whose trunk is master would otherwise fail later
        # with "revision main@origin doesn't exist" instead of "settings broke".
        logger.warning("could not read trunk_bookmark from settings; using %r", TRUNK_FALLBACK, exc_info=True)
        return TRUNK_FALLBACK


def default_revision(repo: Path, kind: str) -> str:
    """``main@origin`` for jj, ``origin/main`` for git."""
    name = trunk_bookmark()
    return f"{name}@origin" if kind == JJS else f"origin/{name}"


def _fetch(repo: Path, kind: str) -> str | None:
    """Best-effort fetch. Returns a warning string on failure, None on success.

    WHY best-effort: an offline machine must still be able to open a workspace
    from a commit it already has. WHY the warning is returned and not swallowed:
    a stale base is exactly the bug this function exists to prevent, so the
    caller has to be able to say "fetched nothing" out loud.
    """
    cmd = ["jj", "git", "fetch"] if kind == JJS else ["git", "-C", str(repo), "fetch", "--prune"]
    proc = _run_raw(cmd if kind == JJS else cmd, cwd=repo if kind == JJS else None, timeout=120)
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "fetch failed").strip()[:200]
    return None


def working_copy_commit(ws: Path) -> str | None:
    """The commit a checkout is standing on, or None when it cannot be read.

    Used to give a CHILD workspace its parent's base: a child exists to diverge
    from what the parent has, not from upstream trunk.
    """
    try:
        if detect(ws) == JJS:
            proc = _run_raw(["jj", "log", "-r", "@", "--no-graph", "-T", "commit_id"], cwd=ws, timeout=60)
        else:
            proc = _run_raw(["git", "-C", str(ws), "rev-parse", "HEAD"], timeout=60)
        out = (proc.stdout or "").strip().splitlines()
        return out[0].strip() if proc.returncode == 0 and out else None
    except Exception:
        return None


def _jj_workspaces(repo: Path) -> dict[str, str]:
    """name -> path, as jj sees them right now."""
    out: dict[str, str] = {}
    proc = _run_raw(["jj", "-R", str(repo), "workspace", "list"], timeout=60)
    for line in (proc.stdout or "").splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.split(" ")[0].strip()
        path = rest.strip().split(" ")[0]
        if name:
            out[name] = path
    return out


def _git_branches(repo: Path) -> set[str]:
    proc = _run_raw(["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads"], timeout=60)
    return {ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()}


def _remove_path(dest: Path) -> str:
    """Remove whatever is at ``dest`` - a directory, a file, or nothing."""
    import shutil

    if not dest.exists() and not dest.is_symlink():
        return "nothing to remove"
    try:
        if dest.is_dir() and not dest.is_symlink():
            shutil.rmtree(dest)
        else:
            dest.unlink()
        return "dest removed"
    except Exception as exc:
        logger.warning("could not remove %s: %s", dest, exc)
        return f"dest removal FAILED ({exc})"


def _rollback_add(
    repo: Path,
    dest: Path,
    slug: str,
    kind: str,
    *,
    workspaces_before: dict[str, str] | None = None,
    branches_before: set[str] | None = None,
    dest_existed_before: bool = False,
) -> list[str]:
    """Undo a half-finished add - and ONLY the parts this call created.

    WHY every step is attempted even after one fails: the machine must end up
    able to create the SAME slug again.

    WHY the "before" snapshots exist: ``jj workspace forget <slug>`` matches an
    EXACT name, so a failed add whose slug happens to equal a live workspace
    name (``default`` is the obvious one) would unregister that workspace and
    jj would re-create its working copy under a new commit id. The add must
    only be able to remove what the add itself added. A slug that collided with
    an existing workspace therefore rolls back to "nothing to undo", which is
    the truth.

    Order matters: the directory goes first, THEN ``git worktree prune`` -
    prune only drops registrations whose directory is already gone.
    """
    undone: list[str] = []

    if kind == JJS:
        before = workspaces_before or {}
        now = _jj_workspaces(repo)
        created = slug in now and slug not in before
        if created:
            proc = _run_raw(["jj", "-R", str(repo), "workspace", "forget", slug], timeout=60)
            undone.append("jj workspace forget" if proc.returncode == 0 else "jj workspace forget FAILED")
        else:
            undone.append("no jj workspace to forget")

    # The directory is ours to remove only if it was not there before: a failed
    # add can otherwise delete a file or tree the user put at that path.
    undone.append(
        "destination existed before the add - left alone" if dest_existed_before else _remove_path(dest)
    )

    if kind == GIT or (repo / ".git").exists():
        proc = _run_raw(["git", "-C", str(repo), "worktree", "prune"], timeout=60)
        undone.append("git worktree prune" if proc.returncode == 0 else "git worktree prune FAILED")
        # A failed `git worktree add -b <slug>` creates the branch BEFORE it
        # discovers it cannot make the directory, and prune does not touch
        # branches - so without this the slug stays unusable forever.
        if branches_before is not None and slug not in branches_before and slug in _git_branches(repo):
            proc = _run_raw(["git", "-C", str(repo), "branch", "-D", slug], timeout=60)
            undone.append("branch deleted" if proc.returncode == 0 else "branch delete FAILED")

    return undone


def create_workspace(
    repo: Path,
    dest: Path,
    slug: str,
    vcs: str = "auto",
    runner: Any = None,
    revision: str | None = None,
    fetch: bool = True,
) -> str:
    """Create a workspace of ``dest`` for ``repo``. Returns the VCS used.

    ``revision`` is the commit the new working copy starts from. ``None`` means
    "the trunk bookmark, freshly fetched" - never the shared checkout's ``@-``.

    ``runner`` is the command runner to use (default: this module's). The caller
    passes its own so the plugin's own ``store.run`` stays the single subprocess
    seam - that is what the tests patch.

    On any failure the add is rolled back: no directory, no git worktree entry,
    no jj workspace record. The exception is raised after the rollback, with
    what was undone in the message.
    """
    kind = resolve(repo, vcs)
    do = runner or run

    warning = _fetch(repo, kind) if fetch else None
    if warning:
        logger.warning("workspace create: fetch failed in %s (%s); using local refs", repo, warning)

    base = revision or default_revision(repo, kind)

    # What exists BEFORE the add is the only evidence of what the add created.
    workspaces_before = _jj_workspaces(repo) if kind == JJS else {}
    branches_before = None if kind == JJS else _git_branches(repo)
    dest_existed_before = dest.exists() or dest.is_symlink()

    try:
        if kind == JJS:
            do(["jj", "workspace", "add", str(dest), "--name", slug, "--revision", base], cwd=repo)
        else:
            do(["git", "worktree", "add", str(dest), "-b", slug, base], cwd=repo)
    except Exception as exc:
        undone = _rollback_add(
            repo, dest, slug, kind,
            workspaces_before=workspaces_before, branches_before=branches_before,
            dest_existed_before=dest_existed_before,
        )
        raise WorkspaceError(
            f"workspace add from {base} failed in {repo}: {exc} "
            f"[rolled back: {', '.join(undone) or 'nothing to undo'}]"
        ) from exc

    return kind


def forget_workspace(repo: Path, slug: str, path: Path, vcs: str = "auto") -> None:
    """Unregister the workspace from its repo.

    Raises on failure: a stale registration in the repo is worse than a
    refusal, because the directory is gone but the repo still points at it.
    """
    kind = vcs if vcs in (JJS, GIT) else detect(repo)
    if kind == JJS:
        proc = _run_raw(["jj", "-R", str(repo), "workspace", "forget", slug])
        if proc.returncode != 0:
            raise WorkspaceError(
                f"jj workspace forget failed in {repo}: " + ((proc.stderr or proc.stdout or "").strip()[:300])
            )
    else:
        proc = _run_raw(["git", "-C", str(repo), "worktree", "remove", str(path)])
        if proc.returncode != 0:
            raise WorkspaceError(
                f"git worktree remove failed in {repo}: " + ((proc.stderr or proc.stdout or "").strip()[:300])
            )


def init_colocated(path: Path) -> Path:
    """Create a new colocated jj repo at ``path`` (the plugin's clone style)."""
    run(["jj", "git", "init", "--colocate", str(path)], cwd=path.parent)
    return path


# ── inspection ───────────────────────────────────────────────────────────────


def dirty(ws: Path) -> bool:
    """True when the workspace has changes that retiring would lose.

    FAIL-CLOSED: anything unknown counts as dirty. A non-zero exit, any
    stderr, a missing tree, a directory that is neither a jj workspace nor a
    real git checkout, or an exception all mean "held", never "clean" - the
    old code parsed git's empty stdout on a broken checkout as clean, so
    retirement deleted a tree the check could not inspect.

    The plugin's own bookkeeping is ignored: it is not work, and counting it
    would make every workspace permanently unretireable.
    """
    try:
        if not ws.exists():
            return True
        if detect(ws) == JJS:
            out = _run_raw(["jj", "diff", "--summary"], cwd=ws, timeout=60)
            if out.returncode != 0 or (out.stderr or "").strip():
                return True
            lines = [ln for ln in (out.stdout or "").splitlines() if ".hermes/" not in ln]
            return bool(lines)
        if not (ws / ".git").exists():
            # Not a git checkout (and detect saw no .jj): no clean concept,
            # so held. `git status` in a plain directory may even discover an
            # enclosing repo and report that repo's state.
            return True
        out = _run_raw(["git", "status", "--porcelain"], cwd=ws, timeout=60)
        if out.returncode != 0 or (out.stderr or "").strip():
            return True
        lines = [ln for ln in (out.stdout or "").splitlines() if ".hermes/" not in ln]
        return bool(lines)
    except Exception:
        return True  # assume dirty: refuse rather than lose work


def dirty_state(ws: Path) -> str | None:
    """``"dirty"`` / ``"clean"`` / None (cannot tell).

    WHY this exists beside :func:`dirty`: ``dirty`` answers a yes/no for the
    RETIRE guard, and a workspace that is not a checkout at all (retired
    mid-run, deleted, never a repo) makes it answer "no" - because
    ``git status --porcelain`` exits non-zero with empty stdout there, and
    the empty output reads as "no changes".

    That is the right answer for retiring (nothing to lose) and the WRONG
    answer for reporting. A child-end report that says "clean" about a
    directory nobody could inspect is a lie, and this feature exists to stop
    lies. So the reporting path asks this function, which returns None when
    the workspace is not usable.

    WHY the check is explicit and not "the command failed": a jj workspace
    whose repo was forgotten also fails its diff, and a git worktree whose
    parent repo is gone fails its status. Both mean "nobody can say what is
    in this tree".
    """
    try:
        if not ws.exists():
            return None
        if detect(ws) == JJS:
            out = _run_raw(["jj", "diff", "--summary"], cwd=ws, timeout=60)
            if out.returncode != 0 or (out.stderr or "").strip():
                return None
            lines = [ln for ln in (out.stdout or "").splitlines() if ".hermes/" not in ln]
            return "dirty" if lines else "clean"
        if not (ws / ".git").exists():
            return None
        out = _run_raw(["git", "status", "--porcelain"], cwd=ws, timeout=60)
        if out.returncode != 0 or (out.stderr or "").strip():
            return None
        lines = [ln for ln in (out.stdout or "").splitlines() if ".hermes/" not in ln]
        return "dirty" if lines else "clean"
    except Exception:
        return None


def unpushed(ws: Path) -> bool | None:
    """True = commits not on the remote. None = cannot tell.

    The jj revset is ``remote_bookmarks()..@`` - not ``..bookmarks()``: the
    old revset only saw BOOKMARKED commits, so an agent's own ``jj commit``
    (no bookmark) looked "pushed" and retire() deleted a tree whose work
    existed only in the op log. ``@`` is the working-copy commit.
    """
    try:
        if detect(ws) == JJS:
            out = _run_raw(
                ["jj", "log", "--no-graph", "-r", "remote_bookmarks()..@",
                 "-T", 'if(empty, "", commit_id ++ "\\n")'],
                cwd=ws, timeout=30,
            )
            if out.returncode == 0:
                return bool(out.stdout.strip())
            # Fallback for a jj too old for the `empty` template keyword.
            diff = _run_raw(["jj", "diff", "--summary", "-r", "remote_bookmarks()..@"], cwd=ws, timeout=30)
            if diff.returncode != 0:
                return None
            return bool(diff.stdout.strip())
        up = _run_raw(["git", "rev-parse", "--abbrev-ref", "@{u}"], cwd=ws, timeout=10)
        if up.returncode != 0:
            return None  # no upstream configured
        out = _run_raw(["git", "log", "--oneline", "@{u}.."], cwd=ws, timeout=30)
        return bool(out.stdout.strip())
    except Exception:
        return None


def unpushed_count(ws: Path) -> int | None:
    """How many commits are not on the remote. None = cannot tell.

    WHY a separate function and not a change to ``unpushed()``: ``unpushed()``
    answers a boolean for the retire guard, and short-circuits as soon as it
    knows the answer is "yes". The child-end report needs the NUMBER, and
    only asks for it when the boolean says there is something to count - so
    the common clean case still costs one cheap call.

    Same revset as ``unpushed()`` (``remote_bookmarks()..@``), because a
    different revset would make the two disagree: the report must not say
    "2 unpushed" where the guard would say "clean".
    """
    try:
        if detect(ws) == JJS:
            out = _run_raw(
                ["jj", "log", "--no-graph", "-r", "remote_bookmarks()..@",
                 "-T", 'if(empty, "", commit_id ++ "\\n")'],
                cwd=ws, timeout=30,
            )
            if out.returncode == 0:
                return len([ln for ln in (out.stdout or "").splitlines() if ln.strip()])
            diff = _run_raw(["jj", "diff", "--summary", "-r", "remote_bookmarks()..@"], cwd=ws, timeout=30)
            if diff.returncode != 0:
                return None
            # The fallback only knows WHETHER there is work, not how much:
            # report "cannot count" rather than a made-up number.
            return None
        up = _run_raw(["git", "rev-parse", "--abbrev-ref", "@{u}"], cwd=ws, timeout=10)
        if up.returncode != 0:
            return None  # no upstream configured
        out = _run_raw(["git", "rev-list", "--count", "@{u}.."], cwd=ws, timeout=30)
        if out.returncode != 0:
            return None
        try:
            return int((out.stdout or "").strip() or "0")
        except ValueError:
            return None
    except Exception:
        return None


def branches(ws: Path) -> set[str]:
    """Branch/bookmark names owned by THIS workspace.

    A repo-wide list would block retiring a fresh workspace over PRs it never
    made.
    """
    names: set[str] = set()
    try:
        if detect(ws) == JJS:
            out = _run_raw(["jj", "bookmark", "list"], cwd=ws, timeout=30)
            for line in (out.stdout or "").splitlines():
                name = line.strip().split(":")[0].strip()
                if name and not name.startswith("git"):
                    names.add(name.split()[-1] if "@" in name else name)
        else:
            out = _run_raw(
                ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"], cwd=ws, timeout=10
            )
            names |= {ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()}
    except Exception:
        return set()
    return names


def local_branches(ws: Path) -> set[str]:
    """Branch/bookmark names that belong to THIS working copy.

    Unlike :func:`branches` (which lists what the repo holds), this asks what
    the working-copy commit itself carries - the session-local branch that
    teardown may delete once the tree is clean.
    """
    try:
        if detect(ws) == JJS:
            out = _run_raw(
                ["jj", "log", "-r", "@", "--no-graph", "-T",
                 'bookmarks.map(|b| b.name()).join("\\n")'],
                cwd=ws, timeout=30,
            )
            if out.returncode != 0 or (out.stderr or "").strip():
                return set()
            return {ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()}
        out = _run_raw(["git", "-C", str(ws), "branch", "--show-current"], timeout=30)
        if out.returncode != 0 or (out.stderr or "").strip():
            return set()
        name = (out.stdout or "").strip()
        return {name} if name else set()
    except Exception:
        return set()


def delete_branch(repo: Path, name: str, kind: str = "auto") -> None:
    """Delete a session-local branch/bookmark, idempotently.

    Raises when the VCS refuses for a reason other than "already gone": a
    teardown that leaves metadata behind is a partial failure, not success.
    """
    if not name:
        return
    kind = kind if kind in (JJS, GIT) else detect(repo)
    if kind == JJS:
        proc = _run_raw(["jj", "-R", str(repo), "bookmark", "delete", name], timeout=60)
    else:
        proc = _run_raw(["git", "-C", str(repo), "branch", "-D", name], timeout=60)
    if proc.returncode != 0:
        noise = ((proc.stderr or "") + (proc.stdout or "")).strip()
        low = noise.lower()
        if "not found" in low or "does not exist" in low or "no such bookmark" in low:
            return
        raise WorkspaceError(f"branch deletion failed for {name}: {noise[:300]}")


def remote_url(ws: Path) -> str:
    """The origin URL without relying on git (jj workspaces have no .git dir,
    which makes plain ``gh pr list`` fail with 'not a git repository')."""
    try:
        if detect(ws) == JJS:
            out = _run_raw(["jj", "git", "remote", "list"], cwd=ws, timeout=30)
            for line in (out.stdout or "").splitlines():
                if line.startswith("origin "):
                    return line.split()[1]
        else:
            out = _run_raw(["git", "remote", "get-url", "origin"], cwd=ws, timeout=10)
            return (out.stdout or "").strip()
    except Exception:
        return ""
    return ""


def open_prs(ws: Path) -> tuple[list[dict[str, Any]], bool]:
    """(open PRs, gh_worked).

    ``gh_ok`` is False when the lookup itself failed: "gh says zero" is a
    clean bill, "gh could not run" is UNKNOWN and must not silently pass the
    retire guard.
    """
    import json

    try:
        repo_ref = remote_url(ws)
        cmd = ["gh", "pr", "list", "--json", "number,title,url,state,headRefName", "--limit", "50"]
        if repo_ref:
            cmd += ["-R", repo_ref]  # gh cannot self-locate a jj workspace
        raw = _run_raw(cmd, cwd=ws, timeout=60)
        if raw.returncode != 0:
            return [], False
        return json.loads(raw.stdout or "[]"), True
    except Exception:
        return [], False
