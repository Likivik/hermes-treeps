"""Reconcile what treeps believes against what is on disk and in the host.

WHY: nothing ever compared the three ledgers. The result accumulated quietly -
record-less trees (67 of them, once), capacity rows whose gateway pid was long
gone, and children the host still considered resumable. Every one of those was
found by hand, weeks late.

This module REPORTS. It never retires, deletes or forgets anything: a
reconciler that quietly fixes drift is a reconciler that quietly deletes a
workspace somebody was standing in. Removal stays in ``gc`` behind a human.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from . import capacity, db, hostapi, store

logger = logging.getLogger(__name__)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def drift() -> dict[str, list[dict[str, Any]]]:
    """Every disagreement between the DB, the disk and the host, in one dict.

    Keys are the finding names; each value is a list of small dicts naming the
    workspace or row. Empty lists are the healthy answer.
    """
    out: dict[str, list[dict[str, Any]]] = {
        "missing_tree": [],
        "unrecorded_tree": [],
        "dead_capacity_row": [],
        "pinned_child": [],
        "orphan_binding": [],
        "dead_binding_path": [],
        # External directories have no workspaces row by design, so they get
        # their own classes instead of being mislabelled orphan bindings.
        "external_dir_abandoned": [],
        "external_dir_missing": [],
        # Identity drift. A name that resolves to two remotes (a project and its
        # fork) and a path whose origin changed under a recorded identity (the
        # directory was deleted and refilled with a different repository).
        "repo_name_ambiguous": [],
        "repo_id_mismatch": [],
        # Teardown / dirty holds persisted on the workspace row.
        "worktree_dirty_hold": [],
        "worktree_teardown_hold": [],
        # Gateway-state drift (read-only state.db read): a binding whose
        # session row is gone upstream (delete/prune missed its trigger), and
        # an archived session whose workspace binding is still open (the
        # auto-archive safety net - auto-archive fires no hook).
        "binding_session_gone": [],
        "binding_session_archived": [],
    }

    seen_paths: set[str] = set()

    def _add_holds(name: dict[str, Any], record: dict[str, Any]) -> None:
        for key, finding in (
            ("dirty_hold", "worktree_dirty_hold"),
            ("teardown_hold", "worktree_teardown_hold"),
        ):
            marker = record.get(key)
            if not marker:
                continue
            reason = marker.get("reason") if isinstance(marker, dict) else str(marker)
            out[finding].append({**name, "reason": reason or key})

    for item in store.list_workspaces():
        record = item.get("record") or {}
        path = Path(str(item.get("path") or ""))
        seen_paths.add(str(path))
        name = {"repo": item.get("repo"), "slug": item.get("slug"), "path": str(path)}
        if record and not path.exists():
            out["missing_tree"].append({**name, "reason": "record without a tree"})
        if not record and path.exists():
            out["unrecorded_tree"].append({**name, "reason": "tree without a record"})
        _add_holds(name, record)
        # A child the host still holds a live resume pin for must never be
        # reclaimed on age alone - the host intends to continue it.
        if store.is_child_purpose(record.get("purpose")) and hostapi.is_pinned_child(str(path)):
            out["pinned_child"].append({**name, "reason": "host resume pin is active"})

    # A hold whose tree is already gone is invisible to the disk walk above;
    # the database row still carries the marker and must be reported.
    try:
        db_records = db.all_workspaces()
    except Exception:
        db_records = []
    for record in db_records:
        path = str(record.get("path") or "")
        if path in seen_paths:
            continue
        name = {"repo": record.get("repo"), "slug": record.get("slug"), "path": path}
        _add_holds(name, record)

    for row in _dead_capacity_rows():
        out["dead_capacity_row"].append(row)

    # ── identity drift ──────────────────────────────────────────────────────
    # Both checks read the registry, and both answer a question no other
    # finding can: "is this name still the repository we think it is?"
    try:
        rows = db.repo_rows()
    except Exception:
        rows = []
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_name.setdefault(str(row.get("name") or ""), []).append(row)
    for name, group in by_name.items():
        if len({r.get("id") for r in group}) > 1:
            out["repo_name_ambiguous"].append(
                {
                    "repo": name,
                    "reason": "one name, different remotes",
                    "paths": [r.get("path") for r in group],
                }
            )
    for row in rows:
        path = Path(str(row.get("path") or ""))
        if not row.get("path") or not path.exists():
            continue
        try:
            current = store.repo_id(path)
        except Exception:
            continue
        if current and current != row.get("id"):
            out["repo_id_mismatch"].append(
                {
                    "repo": row.get("name"),
                    "path": str(path),
                    "reason": f"{row.get('id')} -> {current}",
                }
            )

    orphan, dead = _binding_drift()
    out["orphan_binding"].extend(orphan)
    out["dead_binding_path"].extend(dead)
    abandoned, missing = _external_drift()
    out["external_dir_abandoned"].extend(abandoned)
    out["external_dir_missing"].extend(missing)
    gone_sessions, archived_sessions = _gateway_session_drift()
    out["binding_session_gone"].extend(gone_sessions)
    out["binding_session_archived"].extend(archived_sessions)

    return {k: v for k, v in out.items() if v}


def _binding_drift() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Bindings whose workspace is gone, split into dead-path and still-alive.

    WHY the ``slug <> ''`` filter: a chat-only or cron session gets a binding
    with no slug so it has somewhere to record its mode. Those never claimed a
    workspace, are healthy, and ``prune_workspaceless_bindings`` owns them.
    Counting them here would report 89 phantom orphans and bury the real ones
    (measured 2026-12-01: raw 284, minus 89 chat rows = 195 real orphans).

    One SQL pass, no per-row Python loop: this runs on the reconciler, but the
    binding table is the largest one in the database.
    """
    orphan: list[dict[str, Any]] = []
    dead: list[dict[str, Any]] = []
    try:
        conn = db.connect()
        rows = conn.execute(
            "SELECT b.session_id, b.repo, b.slug, b.path, b.payload FROM bindings b"
            " WHERE COALESCE(b.slug, '') <> ''"
            "   AND COALESCE(b.mode, '') <> 'external'"
            "   AND NOT EXISTS (SELECT 1 FROM workspaces w"
            "                    WHERE w.repo = b.repo AND w.slug = b.slug)"
        ).fetchall()
    except Exception:
        logger.debug("reconcile: could not read bindings", exc_info=True)
        return orphan, dead
    for row in rows:
        if _binding_retired_history(row["payload"]):
            continue
        item = {
            "session_id": row["session_id"],
            "repo": row["repo"],
            "slug": row["slug"],
            "path": row["path"],
            "reason": "binding without a workspace row",
        }
        orphan.append(item)
        path = str(row["path"] or "")
        if not path or not Path(path).exists():
            dead.append({**item, "reason": "binding path is gone"})
    return orphan, dead


def _external_drift() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """External-directory drift, split from managed bindings on mode='external'.

    External bindings carry ``slug=dirname`` and never have a workspaces row,
    so the orphan query would have reported every one of them. Per the policy:
    a live external binding is healthy, an existing directory whose binding
    sessions are all ended is abandoned, and a directory that is gone is
    missing. Grouping by path matters because several sessions may have bound
    the same external directory.
    """
    abandoned: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    try:
        conn = db.connect()
        rows = conn.execute(
            "SELECT b.session_id, b.repo, b.slug, b.path, b.session_ended_at"
            " FROM bindings b WHERE b.mode = 'external'"
        ).fetchall()
    except Exception:
        logger.debug("reconcile: could not read external bindings", exc_info=True)
        return abandoned, missing
    by_path: dict[str, list[Any]] = {}
    for row in rows:
        by_path.setdefault(str(row["path"] or ""), []).append(row)
    for path, group in by_path.items():
        gone = not path or not Path(path).exists()
        all_ended = all(str(row["session_ended_at"] or "") for row in group)
        if not gone and not all_ended:
            continue
        for row in group:
            item = {
                "session_id": row["session_id"],
                "repo": row["repo"],
                "slug": row["slug"],
                "path": row["path"],
            }
            if gone:
                missing.append({**item, "reason": "external directory is gone"})
            else:
                abandoned.append({**item, "reason": "all binding sessions ended"})
    return abandoned, missing


def _binding_retired_history(payload: Any) -> bool:
    """True when a binding row is kept only as retired history (archive)."""
    if not payload:
        return False
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except Exception:
        return False
    return isinstance(data, dict) and bool(data.get("workspace_retired"))


def _gateway_session_drift() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Bindings the gateway's own state.db contradicts, read-only.

    A binding whose session row no longer exists upstream is a session that
    was deleted or pruned without its trigger reaching us (the safety net).
    A binding whose session is merely paused/resumable still HAS a row and is
    not reported. A session flagged ``archived`` upstream while its binding
    is still open is the auto-archive case: auto-archive fires no hook, so
    this read is its only detector. Report-only, like every other finding.
    """
    gone: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []
    try:
        states = hostapi.gateway_session_states()
    except Exception:
        logger.debug("reconcile: gateway state unreadable", exc_info=True)
        return gone, archived
    if states is None:
        # Could not read state.db: report nothing rather than everything.
        return gone, archived
    try:
        conn = db.connect()
        rows = conn.execute(
            "SELECT b.session_id, b.repo, b.slug, b.path, b.session_ended_at, b.payload"
            " FROM bindings b"
            " WHERE COALESCE(b.slug, '') <> ''"
            "   AND COALESCE(b.mode, '') <> 'external'"
        ).fetchall()
    except Exception:
        logger.debug("reconcile: could not read bindings for gateway state", exc_info=True)
        return gone, archived
    for row in rows:
        if _binding_retired_history(row["payload"]):
            continue
        sid = str(row["session_id"])
        item = {
            "session_id": sid,
            "repo": row["repo"],
            "slug": row["slug"],
            "path": row["path"],
        }
        info = states.get(sid)
        if info is None:
            gone.append({**item, "reason": "session no longer exists in state.db"})
        elif info.get("archived") and not str(row["session_ended_at"] or ""):
            archived.append({**item, "reason": "session is archived upstream"})
    return gone, archived


def _dead_capacity_rows() -> list[dict[str, Any]]:
    """Open capacity rows whose writing gateway is gone (the stale-counter class)."""
    try:
        alive, total = capacity.count_live_detail()
    except Exception:
        logger.debug("reconcile: capacity ledger unreadable", exc_info=True)
        return []
    if total <= alive:
        return []
    return [
        {
            "reason": f"{total - alive} open row(s) with no live pid",
            "alive": alive,
            "open_rows": total,
        }
    ]


def report(*, write: bool = True) -> dict[str, Any]:
    """The drift report, optionally written next to the plugin's data."""
    found = drift()
    payload = {
        "at": _now(),
        "findings": found,
        "total": sum(len(v) for v in found.values()),
    }
    if payload["total"]:
        logger.info(
            "reconcile: %s finding(s) - %s",
            payload["total"],
            ", ".join(f"{k}={len(v)}" for k, v in found.items()),
        )
    if write:
        try:
            path = db.hermes_home() / "plugin-data" / db.PLUGIN_NAME / "reconcile.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=2, default=str))
        except Exception:
            logger.debug("reconcile: could not write the report", exc_info=True)
    return payload


def register(ctx: Any) -> bool:
    """Ask the host to run the reconciler when idle (hermes >= 0.23.2)."""
    return hostapi.register_idle_task(
        ctx,
        "reconcile",
        interval_hours=6,
        min_idle_hours=1,
        fn=lambda: report(write=True),
    )
