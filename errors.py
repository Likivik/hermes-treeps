"""Shared error types for the plugin.

Kept in their own module so `vcs.py` and `settings.py` can raise the same
refusals the rest of the plugin uses without importing `store.py` (which
imports them - a cycle).
"""

from __future__ import annotations


class WorkspaceError(RuntimeError):
    """A refusal with a message meant for the user, not a traceback."""


# ── reporting a swallowed failure ────────────────────────────────────────────
#
# WHY this exists: a capacity ledger row was updated with a WHERE clause that
# matched nothing, the code called that success, and the bug survived a week
# because the only trace was a DEBUG line nobody reads. Write paths get a
# WARNING and a counter; read paths keep DEBUG, because a failing read on the
# pre_tool_call hot path must never turn into log spam.

_LAST_LOGGED: dict[str, float] = {}
_RATE_LIMIT_S = 3600.0


def report(what: str, exc: BaseException | None = None) -> int:
    """Record a swallowed failure. Returns the running count.

    Never raises and never blocks: this is called FROM exception handlers of
    the same database, so an exception here would mask the original error.
    The counter write is best-effort for the same reason, and the WARNING is
    rate-limited to once per hour per key so a hot path cannot flood the log.
    """
    import logging as _logging
    import time as _time

    logger = _logging.getLogger(__name__)
    key = f"error_count:{what}"
    count = 1
    try:
        from . import db as _db

        count = int(_db.get_kv(key) or 0) + 1
        _db.set_kv(key, str(count))
    except Exception:
        # Deliberately silent: this IS the error-reporting path, so a failure
        # to count must not raise - there is nothing left to report it to.
        count = max(count, 1)
    try:
        now = _time.time()
        if now - _LAST_LOGGED.get(key, 0.0) >= _RATE_LIMIT_S:
            _LAST_LOGGED[key] = now
            logger.warning("treeps failure: %s (count=%d)", what, count, exc_info=exc)
    except Exception:
        # Logging itself failing is not worth a second failure path; drop the
        # rate-limit stamp so the next failure tries again.
        _LAST_LOGGED.pop(key, None)
    return count
