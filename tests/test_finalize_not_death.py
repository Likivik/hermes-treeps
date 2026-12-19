"""Detach/finalize is not death: the finalize hook must not stamp ``session_ended_at``.

THE LIVE BUG THIS FILE EXISTS FOR: ``on_session_finalize`` fires on TUI
websocket disconnects, gateway SIGTERM shutdowns, ``/new`` boundaries and
session resets - paused-but-live sessions. Stamping ``session_ended_at`` there
fed the mass-stamper sweep and marked live bindings ended. Only
``on_session_end`` (gateway disposal / reap) stamps death.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
STORE = plugin_loader.STORE

SESSION = "local-" + "b" * 64
EARLIER_END = "2020-01-02T00:00:00"


def test_on_session_finalize_does_not_stamp_a_live_binding():
    """Finalize (detach/reset) leaves a live binding unended."""
    STORE.write_state(SESSION, {"mode": "chatting"})

    PLUGIN._on_session_finalize(session_id=SESSION)

    state = STORE.read_state(SESSION)
    assert state is not None
    assert "session_ended_at" not in state, state
    assert state.get("mode") == "chatting", state


def test_on_session_finalize_leaves_an_existing_end_stamp_alone():
    """Finalize neither writes nor clears an end stamp."""
    STORE.write_state(
        SESSION, {"mode": "chatting", "session_ended_at": EARLIER_END}
    )

    PLUGIN._on_session_finalize(session_id=SESSION)

    state = STORE.read_state(SESSION)
    assert state is not None
    assert state.get("session_ended_at") == EARLIER_END, state
