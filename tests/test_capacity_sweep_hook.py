"""The sweep runs from session start, at most once an hour, and never breaks it."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
STORE = plugin_loader.STORE

UNBOUND = {"state": "unbound", "record": None, "path": None, "reason": "no binding"}


def test_session_start_sweeps_the_ledger(monkeypatch):
    calls = []
    monkeypatch.setattr(STORE, "resolve_detail", lambda sid: dict(UNBOUND))
    monkeypatch.setattr(
        PLUGIN.capacity, "close_stale_rows",
        lambda apply=False: calls.append(apply) or {"closed": 0},
    )
    PLUGIN._on_session_start(session_id="sweep-1")
    assert calls == [True], calls


def test_the_sweep_runs_at_most_once_an_hour(monkeypatch):
    calls = []
    monkeypatch.setattr(STORE, "resolve_detail", lambda sid: dict(UNBOUND))
    monkeypatch.setattr(
        PLUGIN.capacity, "close_stale_rows",
        lambda apply=False: calls.append(apply) or {"closed": 0},
    )
    PLUGIN._on_session_start(session_id="sweep-2")
    PLUGIN._on_session_start(session_id="sweep-3")
    assert len(calls) == 1, calls


def test_a_broken_sweep_never_breaks_session_start(monkeypatch):
    monkeypatch.setattr(STORE, "resolve_detail", lambda sid: dict(UNBOUND))

    def boom(*a, **k):
        raise RuntimeError("ledger exploded")

    monkeypatch.setattr(PLUGIN.capacity, "close_stale_rows", boom)
    PLUGIN._on_session_start(session_id="sweep-4")  # must not raise
