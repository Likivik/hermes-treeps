"""A session start refreshes the checkout of the repo it is bound to - and never breaks."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
STORE = plugin_loader.STORE


def _bound(monkeypatch, repo="hermes-treeps"):
    monkeypatch.setattr(
        STORE, "resolve_detail",
        lambda sid: {"state": "bound", "record": {"mode": "repo", "repo": repo}, "path": "/tmp/ws"},
    )
    monkeypatch.setattr(STORE, "find_repo", lambda name: Path("/tmp") / name)


def test_session_start_calls_the_refresh_for_the_bound_repo(monkeypatch):
    calls = []
    _bound(monkeypatch)
    monkeypatch.setattr(
        PLUGIN.refresh, "refresh", lambda repo, session_id="": calls.append((str(repo), session_id))
    )
    PLUGIN._on_session_start(session_id="s-refresh")
    assert calls and calls[0][1] == "s-refresh", calls
    assert calls[0][0].endswith("hermes-treeps"), calls


def test_a_chatting_session_does_not_refresh(monkeypatch):
    calls = []
    monkeypatch.setattr(
        STORE, "resolve_detail",
        lambda sid: {"state": "bound", "record": {"mode": "chatting"}, "path": None},
    )
    monkeypatch.setattr(PLUGIN.refresh, "refresh", lambda repo, session_id="": calls.append(repo))
    PLUGIN._on_session_start(session_id="s-chat")
    assert calls == [], calls


def test_a_broken_refresh_never_breaks_session_start(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("vcs exploded")

    _bound(monkeypatch)
    monkeypatch.setattr(PLUGIN.refresh, "refresh", boom)
    PLUGIN._on_session_start(session_id="s-refresh-2")  # must not raise
