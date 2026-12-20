"""The workspace gate: what a session may touch before it resolves a workspace.

Pure code motion out of ``__init__.py``. The gate functions and the cwd
pinning they share live here; ``__init__.py`` keeps the hook wiring.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from . import capacity, childspace, db, discovery, hostapi, store
from . import telegram_picker as picker

logger = logging.getLogger(__name__)

def _session_id(kw: dict[str, Any]) -> str:
    for key in ("session_id", "session", "durable_session_key"):
        if kw.get(key):
            return str(kw[key])
    import os

    return os.environ.get("HERMES_SESSION_ID", "") or "unknown"

# ── session cwd pinning ───────────────────────────────────────────────────────
# The gate blocks tools while the session still sits in the gateway's own
# directory. The host can instead PIN a logical cwd per session
# (agent.runtime_cwd._SESSION_CWD, read by resolve_agent_cwd()), which is what
# Claude Code's --worktree and its jj equivalent do: the tool then physically
# runs in the workspace. The gate stays as the second line of defence.

_PIN_LOGGED = {"at": False}

def _turn_key_for_log() -> str:
    """The gateway turn key the terminal layer would read, for the pin log."""
    return hostapi.session_key() or "<unavailable>"

def _pin_session_cwd(
    path: str | os.PathLike[str] | None, sid: str = "", task_id: str = ""
) -> None:
    """Pin this session's logical cwd to a workspace path. Never raises.

    Two layers on purpose: `agent.runtime_cwd.set_session_cwd` moves what
    context resolvers see, while `tools.terminal_tool.record_session_cwd` moves
    where the terminal tool's shell actually starts (terminal_tool resolves cwd
    from its own per-task record and TERMINAL_CWD, never from the ContextVar).
    The terminal record is keyed by session id and is only written when we know
    it: an empty key collapses to "default", which would re-point EVERY
    session without its own record.
    """
    if not hostapi.set_logical_cwd(str(path or "")):
        logger.debug("agent.runtime_cwd unavailable: the gate stays the only barrier")
        return
    try:
        # One INFO line per pin: the terminal reads its cwd back under one of
        # three keys (agent session id, gateway turn key, child task id) and
        # the live probe showed the child's shell STILL landing in the parent
        # tree - this line is how we find out which key the write missed.
        logger.info(
            "cwd pin: sid=%r task_id=%r turn_key=%r path=%s",
            sid, task_id, _turn_key_for_log(), path,
        )
        # Three keys, deliberately: the sid for the file-tools layer, the turn
        # key for the shell (it resolves cwd from that, not the sid), and a
        # delegated child's task_id, which the host seeds from the PARENT's
        # record at spawn. Verified live: without the task_id write the child's
        # shell runs in the parent's tree even though its binding points
        # elsewhere. An empty key is refused inside hostapi.
        for key in (sid, hostapi.session_key(), task_id):
            hostapi.record_terminal_cwd(key, str(path or ""))
    except Exception:
        logger.debug("could not pin the session cwd", exc_info=True)

def _unpin_session_cwd(sid: str = "") -> None:
    try:
        hostapi.clear_logical_cwd()
        for key in (sid, hostapi.session_key()):
            hostapi.clear_terminal_cwd(key)
    except Exception:
        logger.debug("could not clear the session cwd", exc_info=True)

def _pinned_workspace() -> str:
    """The pinned cwd when it really points inside the workspace root, else "".

    Deliberately narrow: a pinned path only counts as a workspace when it lives
    under the configured workspace_root. Anything else (the gateway dir, /, a
    hand-pinned tmp path) must fall through to the gate.
    """
    try:
        raw = hostapi.scoped_cwd()
        if not raw:
            return ""
        candidate = Path(raw).resolve()
        root = Path(store.settings()["workspace_root"]).resolve()
    except Exception:
        return ""
    if candidate == root or root not in candidate.parents:
        return ""
    return str(candidate) if candidate.is_dir() else ""

def _caller_is_delegated_child() -> bool:
    """Is the CALLING session a delegated child?

    The same resolution the gate uses: ``is_delegated_child_context()`` is a
    task-local ContextVar set by the host's ``_run_single_child`` and
    inherited by the child's tool dispatch. It is False for every fresh
    session.

    WHY there is no module global here: a global can only ever name ONE
    delegation, so two children in flight would read each other's answer.
    Wave A removed ``_LAST_DELEGATION`` for exactly that reason and it must
    not come back in another shape.
    """
    # hostapi fails CLOSED when the context module is absent (a plain session,
    # or a test): an unclassifiable caller must not mint a user workspace.
    return hostapi.is_delegated_child()

def _forced_child_shape(sid: str) -> tuple[str, str]:
    """The (purpose, slug) a delegated child's workspace MUST carry.

    WHY this exists: on 2026-10-25 a builder child called
    ``ws_new(repo='hermes-treeps', purpose='feat: picker UI - flat tagged
    list, two-step clone, background bind')`` - it passed its own goal text
    as the purpose, and the handler stamped that goal text into the record.
    The workspace then classified as a USER workspace: immediate reclaim
    refused it, ``ws gc --children`` skipped it, and ``gc_apply`` never
    retired it while the session binding existed. The tree and its record
    leaked until a human ran ``jj workspace forget`` and ``rm`` by hand.

    WHY the shape is FORCED rather than merely validated: an agent-run child
    cannot be trusted to label its own workspaces, and an unlabelled one is
    unreclaimable BY CONSTRUCTION - every reclaim path keys on the child
    prefix. So the caller's purpose AND slug are both ignored and the
    child shape is derived from the same sources the gate uses.

    Returns ``("", "")`` when the caller is not a delegated child, or when
    the child's parent cannot be resolved (the gate blocks such a child
    anyway; minting a user workspace here would be the leak again).
    """
    if not _caller_is_delegated_child():
        return "", ""
    parent_session_id = _resolve_child_parent(sid)
    if not parent_session_id:
        return "", ""
    purpose = f"{store.CHILD_PURPOSE_PREFIX}{parent_session_id}"
    # The slug shape matches childspace.ensure_child_workspace exactly:
    # "<repo>-<full child session id>" (the doc's strict minted naming).
    parent_state = {}
    try:
        parent_state = store.read_state(parent_session_id) or {}
    except Exception:
        logger.debug("could not read the parent's binding for %s", parent_session_id, exc_info=True)
    repo_name = str(parent_state.get("repo") or "")
    if not repo_name:
        return "", ""
    try:
        slug = store.minted_slug(repo_name, sid)
    except Exception:
        return "", ""
    return purpose, slug

def _readonly_allowed(tool_name: str, kw: dict[str, Any]) -> bool:
    """Read-only diagnosis is never gated: the gate must not block its own repair.

    The invariant is about *editing* and *running commands* in a tree nobody
    chose. Blocking reads is what turned a stale binding into a dead session: the
    agent could not read the plugin's own source to say why resolution failed,
    and neither could it read the state file that held the answer. Logged so the
    relaxation stays visible.
    """
    if tool_name not in {"read_file", "search_files"}:
        return False
    logger.info("gate: allowing read-only %s while unresolved (repair path)", tool_name)
    return True

def _candidate_listing() -> str:
    """One line of candidate repos for the gate's block messages."""
    try:
        repos = store.candidate_repos(limit=6)
        roots = ", ".join(store.settings()["repo_roots"])
        return ", ".join(repos) if repos else f"(none found under {roots})"
    except Exception as scan_exc:
        return f"(could not scan the configured repo roots: {type(scan_exc).__name__})"

def _stale_block(detail: dict, listing: str) -> dict:
    """The stale-binding block: name the dead path and the two recovery routes."""
    return {
        "action": "block",
        "message": (
            "This session's workspace binding is STALE, not missing: "
            f"{detail['reason']}\n"
            "Tell the user the exact path that disappeared, then call ONE of:\n"
            "  ws_new(path=<new path>, rebind=true) - bind where the tree lives now\n"
            "  ws_chatting()                  - talk-only, if the work is no longer in a checkout\n"
            "  ws_doctor(forget=true)         - drop the dead record ONLY, then pick one of the two\n"
            "                                   above: forgetting alone leaves the session unbound\n"
            "                                   and still gated\n"
            f"Candidate repos: {listing}"
        ),
    }

def _identity_block(state: dict) -> dict[str, Any] | None:
    """Block when the bound path now holds a DIFFERENT repository.

    WHY: a directory can be deleted and refilled with another checkout under the
    same name. The session's binding still names the old identity, so every tool
    call would quietly work on code the session never agreed to. The registry is
    the evidence: it is refreshed at session start, and this check is a single
    row read - no subprocess on the hot path.
    """
    bound = str(state.get("repo_id") or "")
    path = str(state.get("path") or "")
    if not bound or not path:
        return None
    try:
        row = db.repo_by_path(path) or {}
    except Exception:
        return None
    current = str(row.get("id") or "")
    if not current or current == bound:
        return None
    return {
        "action": "block",
        "message": (
            "This session's workspace is bound to a DIFFERENT repository than the one "
            f"now on disk at {path}.\n"
            f"  bound:   {bound}\n"
            f"  on disk: {current}\n"
            "The directory was replaced (deleted and refilled, or re-cloned from "
            "another remote). Nothing was changed by this check - the session is "
            "simply not allowed to work here on the old assumption.\n"
            "  ws_new(path=<other path>, rebind=true) - bind where this session's work lives\n"
            "  ws_chatting()                          - talk-only"
        ),
    }


def _resolve_child_parent(child_sid: str) -> str:
    """The parent session id of THIS child, from per-child channels only.

    WHY this exists and WHY there is no global any more: the plugin used to
    keep the sid of "the most recent delegate_task dispatch" in a module
    global and read it back when the child's first gated call arrived. Two
    concurrent delegations overwrote that global, so child A resolved its
    parent as B - and A then built its own workspace inside B's repo, with
    B's parent stamped as ``inherited_from``. A module global can only ever
    name ONE parent, so it is structurally incapable of answering "who is
    MY parent" for more than one live child.

    The channels used here are all keyed by the CHILD's own session id, so
    two children can never see each other's parent:

    1. ``child_runs`` - written by the ``subagent_start`` hook, whose payload
       names BOTH the parent and the child. The host fires it synchronously
       when the child agent is constructed and BEFORE the child runs its
       first tool call, so the row is there when the child asks.
    2. the child's own binding row - ``parent_session_id``, written when the
       child's workspace is created. It survives a restart and a re-dispatch.

    WHY NOT the recency tracker: ``picker.last_session()`` is process-global
    too. It is only consulted as a LAST resort, and only when the tracker
    names a session that is the child's own recorded parent - never as a
    guess about who dispatched this child. A child whose parent cannot be
    resolved is BLOCKED, not pointed at a stranger's workspace.
    """
    if not child_sid:
        return ""
    # 1. the child_runs row (subagent_start) - the authoritative per-child map
    try:
        run = store.db.read_child_run(child_sid)
    except Exception:
        logger.debug("could not read the child run row for %s", child_sid, exc_info=True)
        run = None
    if run:
        parent = str(run.get("parent_session_id") or "")
        if parent:
            return parent
    # 2. the child's own binding row
    try:
        state = store.read_state(child_sid) or {}
    except Exception:
        logger.debug("could not read the child's binding for %s", child_sid, exc_info=True)
        state = {}
    for key in ("parent_session_id", "inherited_from"):
        parent = str(state.get(key) or "")
        if parent and parent != child_sid:
            return parent
    # 3. the recency tracker - ONLY when it names the child's own recorded
    #    parent. Never a guess: a stranger's workspace is worse than a block.
    tracked = picker.last_session(max_age_s=600)
    if tracked and tracked == str(state.get("parent_session_id") or ""):
        return tracked
    return ""

def _self_heal_child_record(sid: str, parent_session_id: str) -> bool:
    """Restamp THIS child's own workspace record to the child marker.

    LAYER 2 of the "a child may not mint a user-class workspace" fix.

    WHY this exists: before layer 1, a delegated child could call ws_new with
    its own goal text as the purpose, and the record was stamped with that
    goal text. The workspace then classified as a USER workspace: immediate
    reclaim refused it, ``ws gc --children`` skipped it, and ``gc_apply``
    never retired it while the session binding existed. The tree and its
    record leaked until a human intervened - which is exactly what we had to
    do on 2026-10-25 (``jj workspace forget`` + ``rm`` by hand).

    This is the SELF-HEAL for records that leaked BEFORE the fix: on the
    child's next gated call the record is restamped, so it rejoins the
    reclaim system instead of leaking forever.

    It is ONE UPDATE and it is IDEMPOTENT: a record that already carries the
    child prefix is left alone, so the hot path does not rewrite the record
    on every gated call.

    A user's workspace is never touched: the restamp only happens when the
    session resolves as a delegated child AND the child's own session id is
    in the workspace record's session list - i.e. this child OWNS the
    workspace. A workspace the child merely INHERITED from its parent (the
    chatting/external fallback) belongs to the parent and keeps the parent's
    classification.
    """
    if not sid or not parent_session_id:
        return False
    wanted = f"{store.CHILD_PURPOSE_PREFIX}{parent_session_id}"
    try:
        state = store.read_state(sid) or {}
        path = str(state.get("path") or "")
        if not path or state.get("mode") != "repo":
            return False
        record = store.read_record(Path(path))
        if record is None:
            return False
        if str(record.get("purpose") or "") == wanted:
            return False  # already correct: idempotent no-op
        if str(record.get("purpose") or "").startswith(store.CHILD_PURPOSE_PREFIX):
            # It is SOME child's workspace. Do not re-stamp it: the prefix
            # names a different parent, and rewriting it would move the
            # workspace into another parent's reclaim bucket.
            return False
        # The child must OWN the workspace. A workspace the child merely
        # inherited from its parent is the parent's, and restamping it would
        # put the parent's workspace into the child reclaim bucket.
        sessions = [str(s) for s in (record.get("sessions") or [])]
        if sid not in sessions:
            return False
        record["purpose"] = wanted
        store.write_record(Path(path), record)
        logger.info(
            "gate: restamped leaked workspace %s to the child marker (%s)", path, wanted
        )
        return True
    except Exception:
        # The self-heal is best-effort: a broken bookkeeping path must never
        # gate-block the child.
        logger.debug("could not self-heal the child record for %s", sid, exc_info=True)
        return False

def _requested_children(kw: dict[str, Any]) -> int | None:
    """How many children this delegate_task asks for, or None when unreadable.

    The host's pre_tool_call payload carries the tool arguments under
    ``args``; delegate_task's schema is a ``tasks`` list (each item at least
    a ``goal``), with a legacy single-``goal`` shape still accepted by the
    host. Anything else - a missing ``args``, a non-mapping, a ``tasks`` that
    is not a list - is unreadable, and unreadable means ALLOW: a capacity
    gate that blocks a call it could not count is a worse failure mode than
    one over-saturated batch.
    """
    args = kw.get("args")
    if not isinstance(args, dict):
        return None
    tasks = args.get("tasks")
    if isinstance(tasks, list) and tasks:
        return len(tasks)
    if isinstance(args.get("goal"), str) and args["goal"].strip():
        return 1
    return None


def _refused_goals(kw: dict[str, Any], limit: int = 5) -> list[str]:
    """The goals of the refused children, for the block message."""
    args = kw.get("args")
    if not isinstance(args, dict):
        return []
    tasks = args.get("tasks")
    if not isinstance(tasks, list):
        goals = [args.get("goal")] if isinstance(args.get("goal"), str) else []
    else:
        goals = [t.get("goal") if isinstance(t, dict) else t for t in tasks]
    out = [g.strip() for g in goals if isinstance(g, str) and g.strip()]
    if len(out) > limit:
        more = len(out) - limit
        out = out[:limit]
        out.append(f"(+{more} more)")
    return out


def _capacity_block(kw: dict[str, Any]) -> dict[str, Any] | None:
    """The over-capacity delegate_task block, or None when the call may run.

    WHY the whole thing is one try/except that allows on failure: this runs
    on the pre_tool_call hot path of EVERY delegate_task. A capacity feature
    that raises there does not just miscount - it fails the tool call, which
    is the one thing the gate must never do by accident.
    """
    try:
        cfg = capacity.config_from_settings(store.settings())
        if not cfg["enabled"]:
            return None
        requested = _requested_children(kw)
        if requested is None:
            return None
        # No subprocesses here: count_live is sqlite reads plus os.kill
        # liveness probes, both bounded and fast, because this is the hot
        # path of every delegate_task the agent makes.
        live, open_rows = capacity.count_live_detail(
            scope=cfg["scope"], profiles=cfg["profiles"], ledger_dir=cfg["ledger_dir"]
        )
        allowed, reason = capacity.verdict(
            requested, live, cfg["max_children"], open_rows=open_rows
        )
        if allowed:
            return None
        goals = _refused_goals(kw)
        lines = [
            f"delegate_task refused: {reason}.",
        ]
        if goals:
            lines.append("Refused goals:")
            for g in goals:
                lines.append(f"- {g}")
            lines.append("")
        lines.append(
            "Do the refused goals INLINE, in your own workspace, now - do not "
            "spawn children for them."
        )
        lines.append(
            f"Or re-dispatch with at most {cfg['max_children'] - live} task(s). "
            "Do not retry this same call."
        )
        return {"action": "block", "message": "\n".join(lines)}
    except Exception as exc:
        from .errors import report as _report

        _report("gate.capacity_block", exc)
        return None


# ── mode seals: chatting capability block (TODO 19), repo confinement (TODO 20) ─


def _chatting_capability_block(tool_name: str) -> dict[str, Any] | None:
    """Refuse the mutating capability set while the binding is ``chatting``.

    Reads stay open (read_file/search_files are not in CHAT_MUTATING_TOOLS);
    the block routes the session to ws_new. terminal is wholesale: parsing
    shell strings is the leaky sieve the design note refuses.
    """
    if tool_name not in store.CHAT_MUTATING_TOOLS:
        return None
    return {
        "action": "block",
        "message": (
            f"This session is in chatting mode (talk-only): {tool_name} is a mutating "
            "tool and is blocked.\n"
            "Reads stay available through the dedicated read-only tools "
            "(read_file, search_files).\n"
            "  ws_new(repo, slug)  - start a workspace in a repo; unlocks mutating tools\n"
            "  ws_new(path=<existing path>, rebind=true) - bind an existing checkout"
        ),
    }


# The tools whose target path is parameter-level. Free-form shell strings
# inside terminal are the design note's honest limit: only the workdir
# parameter is checked. read_file/search_files are read-only and never gated.
_CONFINED_TOOLS = frozenset({"terminal", "write_file", "patch"})
_PATH_PARAM_KEYS = ("path", "file_path", "workdir", "cwd")


def _target_paths(kw: dict[str, Any]) -> list[str]:
    """Every path/workdir parameter on the call, args mapping or top-level."""
    args = kw.get("args")
    sources = [args, kw] if isinstance(args, dict) else [kw]
    out: list[str] = []
    for src in sources:
        for key in _PATH_PARAM_KEYS:
            raw = src.get(key)
            if isinstance(raw, str) and raw.strip():
                out.append(raw.strip())
    return out


def _repo_roots() -> list[Path]:
    """The repo root directories, reusing the existing repo discovery.

    discovery.local_repos is the same scan candidate_repos() reads, so the
    confinement set and the picker can never drift apart. A deprecated
    repo_roots entry only counts when the directory IS a repo.
    """
    roots: list[Path] = []
    seen: set[Path] = set()
    for entry in discovery.local_repos(limit=0):
        raw = str(entry.get("local_path") or "")
        if not raw:
            continue
        try:
            p = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if p not in seen:
            seen.add(p)
            roots.append(p)
    for raw in store.repo_roots():
        try:
            p = Path(str(raw)).expanduser().resolve()
        except OSError:
            continue
        if (p / ".jj").exists() or (p / ".git").exists() or (p / ".git").is_file():
            if p not in seen:
                seen.add(p)
                roots.append(p)
    return roots


def _repo_confinement_block(
    tool_name: str, kw: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any] | None:
    """Block a mutating target that falls under another repo root (TODO 20).

    The bound workspace, scratch, /tmp and hermes home stay allowed. Any
    error resolving the roots is swallowed (the scan must never crash the
    gate); the outer handler still fails closed on a broken binding read.
    """
    if tool_name not in _CONFINED_TOOLS:
        return None
    targets = _target_paths(kw)
    if not targets:
        return None
    bound_raw = str(state.get("path") or "")
    try:
        bound: Path | None = Path(bound_raw).expanduser().resolve() if bound_raw else None
    except OSError:
        bound = None
    try:
        roots = _repo_roots()
    except Exception:
        logger.debug("gate: repo-root scan failed; confinement skipped", exc_info=True)
        return None
    for raw in targets:
        try:
            p = Path(raw).expanduser()
            if not p.is_absolute():
                # A relative path is interpreted in the session cwd (the
                # bound workspace), never in a foreign repo root.
                continue
            p = p.resolve()
        except (OSError, ValueError):
            continue
        if bound is not None and (p == bound or bound in p.parents):
            continue
        for root in roots:
            if p == root or root in p.parents:
                return {
                    "action": "block",
                    "message": (
                        "This session is bound to workspace "
                        f"{bound_raw or '(unknown)'}; mutating calls are confined to it.\n"
                        f"  target: {raw}\n"
                        f"  belongs to another repo root: {root}\n"
                        "scratch, /tmp and hermes home stay allowed.\n"
                        "  ws_new(repo, slug) - work in that repo from its own workspace "
                        "(the sanctioned rebind route)"
                    ),
                }
    return None


def _on_pre_tool_call(tool_name: str = "", session_id: str = "", **kw: Any) -> dict[str, Any] | None:
    """Block repo-touching tools until the session resolves a workspace."""
    # WHY the recency tracker is NOT read here any more: it is process-global,
    # so it can only ever name ONE session, and using it as a parent source
    # is what let two concurrent delegations cross-inherit. A child's parent
    # is resolved per child, in _resolve_child_parent().
    picker.note_session_id(session_id)
    try:
        if tool_name not in store.GATED_TOOLS and tool_name not in store.CHAT_MUTATING_TOOLS:
            return None
        # The capacity half of the delegation gate: BEFORE any workspace
        # resolution, an over-cap delegate_task is refused and the agent is
        # told to do the refused goals inline. It runs first so the message
        # is about the delegation itself, not about the session's binding.
        if tool_name == "delegate_task":
            block = _capacity_block(kw)
            if block:
                return block
        sid = session_id or _session_id(kw)
        bound = store.resolve(sid)
        if bound:
            # A resumed child keeps its workspace and keeps proving life: the
            # heartbeat is written on EVERY gated call, not only on the first
            # one, so a long-running child is never mistaken for an orphan.
            try:
                state = store.read_state(sid) or {}
                identity = _identity_block(state)
                if identity:
                    return identity
                # Gate modes (DES/architecture.md, decided 2026-12-20): a
                # chatting binding refuses the mutating capability set outright
                # (TODO 19); a repo binding confines mutating target paths to
                # the bound workspace (TODO 20). Reads stay open in both.
                mode = str(state.get("mode") or "")
                if mode == "chatting":
                    cap_block = _chatting_capability_block(tool_name)
                    if cap_block:
                        return cap_block
                elif mode == "repo":
                    confine_block = _repo_confinement_block(tool_name, kw, state)
                    if confine_block:
                        return confine_block
                if str(state.get("purpose") or "").startswith(store.CHILD_PURPOSE_PREFIX):
                    store.record_child_heartbeat(sid)
                else:
                    # LAYER 2 (self-heal), bound branch: a record this child
                    # created BEFORE the fix carries goal text instead of the
                    # child marker, so it classifies as a USER workspace -
                    # and a bound USER workspace is exactly what gc_apply
                    # never retires. Restamp it here, on the child's next
                    # gated call, so the already-leaked records rejoin the
                    # reclaim system instead of leaking forever.
                    if _caller_is_delegated_child():
                        _self_heal_child_record(sid, _resolve_child_parent(sid))
            except Exception:
                # Broken heartbeat bookkeeping must not gate-block the child.
                pass
            # Resumed after a gateway restart: the runtime pin is gone and
            # on_session_start does not re-fire for a resumed session, so the
            # shell silently falls back to the gateway directory. Re-arm the
            # pin lazily on the first gated call; the pin-present check makes
            # this a no-op for every later call.
            if not _pinned_workspace():
                if bound.get("mode") == "chatting":
                    _pin_session_cwd(store.hermes_home(), sid=sid)
                else:
                    _pin_session_cwd(str(bound.get("path") or ""), sid=sid)
            return None
        # AIRTIGHT inheritance: only a real delegate_task child may inherit.
        # `is_delegated_child_context()` is a task-local ContextVar set by
        # `_run_single_child` and inherited by the child's tool dispatch - it is
        # False for every fresh session, so a new session can NEVER silently
        # grab another session's workspace. (The recency tracker alone was not
        # airtight: two concurrent delegations could cross-inherit.)
        is_child = hostapi.is_delegated_child()
        # NOTE: there is deliberately NO "recent delegation dispatch" fallback
        # here any more. The old fallback set is_child=True for ANY unresolved
        # session while the delegation pointer was younger than 600 s, so an
        # unrelated pre-existing session inherited another session's workspace
        # (verified live). The upstream bug it worked around (#96483,
        # `_run_single_child` not entering delegated_child_context) is FIXED in
        # the installed Hermes: children run inside delegated_child_context(),
        # so is_delegated_child_context() is authoritative.
        if is_child:
            # WHICH parent: resolved from per-child channels only (the
            # child's own child_runs row, its own binding row). The old
            # module global could name only ONE parent, so two concurrent
            # delegations made the second child inherit the first child's
            # parent - and build its workspace in the WRONG repo.
            parent = _resolve_child_parent(sid) or ""
            if not parent:
                # No per-child record of who dispatched this child. Guessing
                # (the recency tracker) is what let two children cross-
                # inherit, so the child is refused instead: a blocked child
                # is recoverable, a child in a stranger's tree is not.
                return {
                    "action": "block",
                    "message": (
                        "Delegated child, but this session's parent could not be "
                        "identified. The plugin records the child->parent mapping "
                        "at dispatch (subagent_start); that record is missing, so "
                        "the child is not allowed to guess a parent's workspace.\n"
                        "Report this to the user: re-dispatch the task, or run it "
                        "directly in the parent session."
                    ),
                }
            parent_state = store.read_state(parent) or {} if parent else {}
            # LAYER 2 (self-heal): a record this child created BEFORE the
            # fix carries goal text instead of the child marker, so it
            # classifies as a USER workspace and no reclaim path ever
            # touches it. Restamp it here - one idempotent UPDATE - so it
            # rejoins the reclaim system on the child's next gated call.
            _self_heal_child_record(sid, parent)
            if parent_state.get("mode") not in {"repo", "chatting", "external"}:
                return {
                    "action": "block",
                    "message": (
                        "Delegated child, but the parent session has no workspace binding. "
                        "Report this to the user: the parent must run ws_new/ws_chatting first."
                    ),
                }
            # Isolation first: give the child its OWN workspace in the parent's
            # repo. Two children in one tree is the collision that let an agent
            # in this repo edit another agent's uncommitted work. Inheritance is
            # only the fallback, for a parent with no repo to branch from.
            made = childspace.ensure_child_workspace(sid, parent_state)
            if made.get("ok"):
                _pin_session_cwd(
                    str(made.get("path") or ""), sid=sid, task_id=str(kw.get("task_id") or "")
                )
                try:
                    state = store.read_state(sid) or {}
                    purpose = str(state.get("purpose") or "")
                    if not purpose:
                        record = store.read_record(Path(str(made.get("path") or ""))) or {}
                        purpose = str(record.get("purpose") or "")
                    if purpose.startswith(store.CHILD_PURPOSE_PREFIX):
                        store.record_child_heartbeat(sid)
                except Exception:
                    # Broken heartbeat bookkeeping must not gate-block the child.
                    pass
                logger.info(
                    "gate: delegated child %s got its own workspace %s", sid, made.get("slug")
                )
                return None
            logger.debug("gate: no child workspace for %s (%s)", sid, made.get("reason"))
            if parent_state.get("mode") == "repo":
                # A repo parent with a failed childspace (git-only repo, jj
                # error) must NOT fall through to inheritance: that puts the
                # child into the PARENT'S tree - the exact two-agents-one-tree
                # collision this branch exists to prevent. Inheritance is only
                # for parents with no repo to branch from (chatting/external).
                return {
                    "action": "block",
                    "message": (
                        "Delegated child could not get its own workspace: "
                        f"{made.get('reason')}. Repo-touching tools are blocked.\n"
                        "Run the child's task directly in this session instead, or "
                        "convert the repo to jj (jj git init --colocate) and re-dispatch."
                    ),
                }
            # Non-destructive inheritance: the child's own record wins. If the
            # child already has a record (it resolved its own workspace, or it
            # was written by an earlier hook), it is NOT overwritten - the old
            # code copied the parent's dict wholesale and clobbered it.
            if store.read_state(sid) is None:
                inherited = {
                    k: v for k, v in parent_state.items()
                    if k not in {"session_id", "inherited_from", "inherited_at", "parent_session_id"}
                }
                store.write_state(sid, inherited)
                # The relationship goes to the edge, not into the record: a
                # copied record is a snapshot and would keep saying "child" of
                # whoever it was copied from even after a re-dispatch.
                try:
                    db.set_parent_edge(sid, parent)
                except Exception:
                    logger.warning("gate: could not record the parent edge for %s", sid, exc_info=True)
            logger.info("gate: delegated child %s inherits binding of %s", sid, parent)
            return None
        # The state is resolved ONCE here and reused by every branch below.
        detail = store.resolve_detail(sid)
        if detail["state"] == "stale":
            # A stale binding must warn EVEN WHEN the cwd is pinned: the pin
            # means the shell runs in a workspace, but the workspace it NAMES
            # is dead - the user is never told if the pin floor wins.
            listing = _candidate_listing()
            return _stale_block(detail, listing)
        if detail["state"] == "unbound" and _readonly_allowed(tool_name, kw):
            return None
        # Second line of defence: a pinned cwd inside the workspace root means
        # the tool physically runs in a workspace, whatever the database read
        # says - so a corrupted or unreachable binding row cannot fail open.
        # Unbound (not stale) only: a stale session was already warned above.
        if _pinned_workspace():
            return None
        try:
            repos = store.candidate_repos(limit=6)
            roots = ", ".join(store.settings()["repo_roots"])
            listing = ", ".join(repos) if repos else f"(none found under {roots})"
        except Exception as scan_exc:
            listing = f"(could not scan the configured repo roots: {type(scan_exc).__name__})"
        return {
            "action": "block",
            "message": (
                "No workspace resolved for this session. Ask the user, then call ONE of:\n"
                f"  ws_new(repo, slug)  - repo work; creates {store.workspaces_base()}/<repo>/<slug>\n"
                "  ws_chatting()       - talk-only session, no repo, full tools\n"
                "  repo on GitHub/Forgejo but not on disk: ws_new(repo, slug, create_repo=true) - clone it, after the user approves\n"
                f"Candidate repos: {listing}\n"
                "Ask in one short line offering these repos or 'just chatting'."
            ),
        }
    except Exception as exc:
        logger.exception("workspace gate failed")
        # A pinned cwd inside the workspace root is independent evidence the
        # session sits in a workspace - the SAME evidence the normal path
        # accepts, so the error path accepts it too. Without this, a session
        # whose cwd is a real workspace is blocked on a db hiccup but allowed
        # the moment the db recovers - the two branches disagreeing about what
        # a pinned cwd proves.
        if _pinned_workspace():
            return None
        # Fail CLOSED for the tools this gate exists to stop. Failing open meant
        # a locked or corrupt database silently allowed `terminal` - the exact
        # hole the audits found. Repair stays possible: read-only tools are
        # allowed, and ws_new / ws_chatting / ws_doctor are not gated tools.
        if tool_name in store.GATED_TOOLS and not _readonly_allowed(tool_name, kw):
            return {
                "action": "block",
                "message": (
                    "Workspace gate unavailable: the plugin could not read its own state.\n"
                    f"  error: {type(exc).__name__}: {exc}\n"
                    "Repo-touching tools are blocked until it recovers.\n"
                    "  ws_doctor   - show the binding and the error\n"
                    "  ws_chatting - declare a talk-only session, which needs no state read\n"
                    "Report the error above to the user; do not retry the same tool."
                ),
            }
        return None
