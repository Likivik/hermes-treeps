"""The on_session_end hook stamps a binding ended when the gateway ends a session.

THE LIVE BUG THIS FILE EXISTS FOR: one-shot CLI sessions (session ids shaped
``local-<64 hex>``) got ``mode=chatting`` bindings, but nothing ever marked
them ended. The gateway reaps them (``end_reason ws_orphan_reap``) and fires
its ``on_session_end`` plugin hook - the plugin never subscribed, so the rows
stayed live forever.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
STORE = plugin_loader.STORE

#: A one-shot CLI session id: `local-` plus 64 hex chars.
ONESHOT = "local-" + "a" * 64

#: A fixed stamp, so the "does not overwrite" test can compare exactly.
EARLIER_END = "2020-01-02T00:00:00"


def test_on_session_end_stamps_an_unended_binding():
    """The handler stamps ``session_ended_at`` on an existing unended binding."""
    STORE.write_state(ONESHOT, {"mode": "chatting"})

    PLUGIN._on_session_end(session_id=ONESHOT)

    state = STORE.read_state(ONESHOT)
    assert state is not None
    assert state["mode"] == "chatting"
    assert state.get("session_ended_at"), state


def test_on_session_end_does_not_create_a_binding_for_an_unknown_session():
    """An unknown session is left unknown: no row is created for it."""
    assert STORE.read_state(ONESHOT) is None

    PLUGIN._on_session_end(session_id=ONESHOT)

    assert STORE.read_state(ONESHOT) is None


def test_on_session_end_leaves_an_already_stamped_binding_alone():
    """The first end wins: an existing ``session_ended_at`` is not rewritten."""
    STORE.write_state(
        ONESHOT, {"mode": "chatting", "session_ended_at": EARLIER_END}
    )

    PLUGIN._on_session_end(session_id=ONESHOT)

    state = STORE.read_state(ONESHOT)
    assert state is not None
    assert state.get("session_ended_at") == EARLIER_END, state
