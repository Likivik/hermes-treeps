"""Bring the shared checkout up to trunk - on demand, never on a timer.

WHY not a timer: one `git ls-remote` over SSH costs ~2.3 s, so a 2-minute poll is
720 handshakes a day per repo, and GitHub's own guidance is to avoid polling.
WHY not on every turn: the same 2.3 s would land on the hot path. It runs once
per session, for the repo that session is bound to, and only when the checkout
is actually behind.

WHY "behind" is measured on the checkout's own commit and not on
``<trunk>@origin``: the tracking bookmark moves on every ``jj git fetch`` - and
``ws_new`` fetches constantly - while the working copy stays where it is.
Comparing the bookmark to the remote reports "up to date" forever.

WHY every probe fails CLOSED: an unknown trunk ref, an unreachable remote or a
revset that errors must never look like "nothing to do" or "safe to advance".
A false "up to date" lets the checkout rot silently; a false "safe" moves
somebody's work out from under them.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from . import db, settings, vcs

logger = logging.getLogger(__name__)

# The read-only probe sits on the session-start path, so it gets the short
# leash: a blackholed remote costs this, not 20 s (measured 20.1 s at 20 s).
PROBE_TIMEOUT_S = 5
TIMEOUT_S = 20
CHECK_KEY = "checkout_check:{}"
SESSION_KEY = "checkout_sync:{}"
NULL_COMMIT = "0000000000000000000000000000000000000000"


def _run(args: list[str]) -> tuple[bool, str]:
    """Run a jj/git command; return (ok, stdout). Never raises."""
    try:
        proc = vcs._run_raw(args, timeout=TIMEOUT_S)
    except Exception:
        return False, ""
    return proc.returncode == 0, (proc.stdout or "")


def _rev(repo: Path, rev: str) -> tuple[bool, str]:
    """(resolved, commit id) for one revision."""
    ok, out = _run(["jj", "-R", str(repo), "log", "-r", rev, "--no-graph", "-T", "commit_id"])
    if not ok:
        return False, ""
    lines = out.strip().splitlines()
    if not lines:
        return False, ""
    return True, lines[0].strip()


def _remote_url(repo: Path) -> str:
    """The git URL of the ``origin`` remote, as jj knows it."""
    ok, out = _run(["jj", "-R", str(repo), "git", "remote", "list"])
    if not ok:
        return ""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "origin":
            return parts[1]
    return ""


def _remote_sha(url: str, trunk: str) -> tuple[bool, str]:
    """(known, sha). Known is False when the remote could not be asked at all."""
    if not url:
        return False, ""
    try:
        proc = vcs._run_raw(["git", "ls-remote", url, f"refs/heads/{trunk}"], timeout=PROBE_TIMEOUT_S)
    except Exception:
        return False, ""
    if proc.returncode != 0:
        return False, ""
    out = (proc.stdout or "").strip()
    return (True, out.split("\t")[0]) if "\t" in out else (False, "")


def _parent(repo: Path) -> str:
    """``@-``, or '' when it is the null commit (a fresh clone sits ON trunk)."""
    ok, sha = _rev(repo, "@-")
    if not ok or sha == NULL_COMMIT:
        return ""
    return sha


def _own_work(repo: Path, trunk: str, rev: str) -> list[str] | None:
    """Commits under `rev` that are NOT in the trunk, as "<id> <empty>".

    None is the fail-closed answer. A revset that errors (no ``<trunk>@origin``)
    used to come back as [], i.e. "nothing of anybody's here" - the worst
    possible reading of an error, and the one that lets the advance run.

    An EMPTY commit counts as harmless: a clone of a repo whose default branch is
    unborn lands on one, and refusing there would leave such a repo never able to
    advance. A commit with content is somebody's work and always refuses.

    WHY ``A..B`` rather than a revset difference: both forms name the same
    commits in a healthy repo, but ``A..B`` is the primitive this code was
    verified with, and it reads as "reachable from B, not from A".
    """
    ok, out = _run(["jj", "-R", str(repo), "log", "-r", f"{trunk}@origin..{rev}",
                    "--no-graph", "-T", 'commit_id ++ " " ++ empty'])
    if not ok:
        return None
    commits = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return commits


def _at_state(repo: Path) -> dict[str, Any]:
    ok_e, empty = _run(["jj", "-R", str(repo), "log", "-r", "@", "--no-graph", "-T", "empty"])
    ok_b, bm = _run(["jj", "-R", str(repo), "log", "-r", "@", "--no-graph", "-T", "bookmarks"])
    return {
        "at_empty": ok_e and empty.strip() == "true",
        "at_bookmarks": bm.strip() if ok_b else "",
        "at_known": ok_e and ok_b,
    }


def status(repo: Path) -> dict[str, Any]:
    """Read-only: where the shared checkout stands against its remote trunk.

    ``position`` is the commit whose CONTENT the checkout holds: ``@-`` when the
    working copy is empty, ``@`` itself when it is not (a fresh clone sits on
    trunk with ``@-`` = the null commit, and comparing ``@-`` there reports
    "behind" for a checkout that is exactly current).
    """
    trunk = vcs.trunk_bookmark()
    at = _at_state(repo)
    parent = _parent(repo)
    ok_head, head = _rev(repo, "@")
    position = parent if (at["at_empty"] and parent) else (head if ok_head else "")
    ok_trunk_local, trunk_local = _rev(repo, f"{trunk}@origin")
    remote_known, remote = _remote_sha(_remote_url(repo), trunk)
    own = _own_work(repo, trunk, position) if position else None

    resolved = bool(remote_known and remote and position)
    return {
        "repo": str(repo),
        "trunk": trunk,
        "position": position,
        "parent": parent,
        "trunk_local": trunk_local if ok_trunk_local else "",
        "remote": remote if remote_known else "",
        # Three states, not two: "unknown" must never be printed as up-to-date.
        # A repo whose trunk is called master, or whose remote is unreachable,
        # would otherwise look current forever while the checkout rots.
        "remote_status": "ok" if resolved else "unknown",
        "behind": (position != remote) if resolved else None,
        # Fail closed on every unknown, and require all three safety facts:
        # nothing of anybody's under the checkout, @ empty, @ bookmark-free.
        # The own_work check is the one that matters - a human who COMMITTED
        # has an empty @ with their work at the position, and jj new would
        # remove it from the working copy they are standing in.
        "can_advance": bool(
            resolved
            and own is not None
            and all(c.split()[-1] == "true" for c in own)
            and at["at_empty"]
            and at["at_known"]
            and not at["at_bookmarks"]
        ),
        "own_work": own,
        **at,
    }


def _repo_key(repo: Path) -> str:
    """The identity the gate is keyed by: the remote-derived id, else the path.

    WHY not the path (the old key): a moved or renamed directory left the marker
    behind and started unmarked, and two checkouts of one remote could not share
    a throttle. The id fixes both and needs no migration - the old keys simply
    stop being read.
    """
    try:
        from . import store

        return store.repo_id(repo)
    except Exception:
        return str(repo)


def _recent(repo: Path, now: float) -> bool:
    """Has ANY session checked this repo within the configured interval?"""
    raw = db.get_kv(CHECK_KEY.format(_repo_key(repo)))
    if not raw:
        return False
    try:
        return now - float(raw) < float(settings.settings()["checkout_sync_interval_seconds"])
    except Exception:
        return False


def _done_this_session(session_id: str) -> bool:
    return bool(session_id) and db.get_kv(SESSION_KEY.format(session_id)) is not None


def _mark(repo: Path, session_id: str, now: float) -> None:
    """Record that a check HAPPENED. Only ever called once the probe has run."""
    db.set_kv(CHECK_KEY.format(_repo_key(repo)), str(now))
    if session_id:
        db.set_kv(SESSION_KEY.format(session_id), "1")


def refresh(
    repo: Path,
    *,
    session_id: str = "",
    apply: bool = True,
    now: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Advance the shared checkout when it is safe. Never raises on a VCS problem.

    Two gates, deliberately independent: the session marker stops one session
    from paying twice (a re-fired or resumed hook), the repo timestamp stops ten
    sessions in a minute from paying once each.

    ``force`` is for a human asking NOW (``ws sync --apply``). The gates protect
    background callers from each other; they must not refuse a person.
    """
    now = time.time() if now is None else now
    # Register where this identity lives right now. Cheap, idempotent, and it is
    # what lets reconcile notice a directory that was refilled with a different
    # repository later.
    try:
        from . import store as _store

        _store.register_repo(repo)
    except Exception:
        logger.debug("could not register %s", repo, exc_info=True)
    if force:
        session_id = ""
    elif _done_this_session(session_id):
        return {"action": "skipped", "reason": "session already checked"}
    elif _recent(repo, now):
        return {"action": "skipped", "reason": "checked recently"}

    st = status(repo)
    if st["remote_status"] != "ok":
        # No marker: we learned nothing actionable, so there is nothing to
        # rate-limit, and the next schedule may well find the remote again.
        return {"action": "unknown", "reason": f"cannot resolve refs/heads/{st['trunk']} on origin", **st}
    if not st["behind"]:
        _mark(repo, session_id, now)
        return {"action": "up-to-date", **st}
    if not st["can_advance"]:
        # The probe did happen and it cost us; record it so a repo with work is
        # not re-probed by every session inside the interval.
        _mark(repo, session_id, now)
        return {"action": "skipped", "reason": "checkout has work", **st}
    if not apply:
        # A dry run is a question, not an action. Writing the gate here made a
        # plain `ws sync` swallow the next real session check.
        return {"action": "would-advance", **st}

    fetch = vcs._run_raw(["jj", "-R", str(repo), "git", "fetch", "--branch", st["trunk"]],
                         timeout=TIMEOUT_S)
    if fetch.returncode != 0:
        return {"action": "skipped", "reason": "fetch failed", **st}

    # After the fetch the tracking bookmark has moved; the checkout has not.
    after = status(repo)
    if not after["behind"] or not after["can_advance"]:
        return {"action": "skipped", "reason": "not fast-forwardable", **after}

    move = vcs._run_raw(["jj", "-R", str(repo), "new", f"{st['trunk']}@origin"], timeout=TIMEOUT_S)
    if move.returncode != 0:
        return {"action": "skipped", "reason": "advance failed", **after}

    # Re-read: the move changed the position, and a caller that logs the result
    # must not be told the checkout is still where it was.
    moved = status(repo)
    _mark(repo, session_id, now)
    logger.info("checkout %s advanced to %s", repo, str(moved["position"])[:8])
    return {"action": "advanced", **moved}
