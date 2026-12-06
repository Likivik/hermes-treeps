"""Ghost capacity rows are closed by evidence, never by guesswork."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

PLUGIN = plugin_loader.PLUGIN
CAPACITY = PLUGIN.capacity


@pytest.fixture(autouse=True)
def pinned_home(tmp_path, monkeypatch):
    """Pin every path the sweep resolves, and prove the pin holds.

    conftest isolates the plugin DB through ``HERMES_TREEPS_DB_PATH``, and
    ``_ledger_paths("profile")`` goes through ``db.db_path()``, so ROWS are
    already isolated. ``live_transcript_root()`` is not: it goes through
    ``db.hermes_home()``, which conftest does not patch, so the manifest glob
    would read the LIVE delegation cache. A canary here turns that from a silent
    dependency into a failure.
    """
    home = tmp_path / "hermes-home"
    (home / "cache" / "delegation" / "live").mkdir(parents=True)
    monkeypatch.setattr(PLUGIN.db, "hermes_home", lambda: home)
    yield
    ledger = Path(CAPACITY._ledger_paths("profile", None, "")[0])
    assert str(ledger).startswith(str(tmp_path)), f"ledger escaped the tmp dir: {ledger}"
    assert str(CAPACITY.live_transcript_root()).startswith(str(tmp_path)), "transcripts escaped"


def _row(subagent_id: str, *, hours_old: float, session_id: str | None = None,
         delegation_id: str = "") -> None:
    """Insert an open ledger row aged `hours_old` hours."""
    import datetime as _dt

    started = _dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=hours_old)
    with PLUGIN.db.transaction() as conn:
        conn.execute(
            "INSERT INTO child_capacity(subagent_id, child_session_id, delegation_id,"
            " gateway_pid, started_at, ended_at) VALUES(?,?,?,?,?,'')",
            (subagent_id, session_id if session_id is not None else subagent_id,
             delegation_id, 0, started.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )


def _open_ids() -> set[str]:
    return {r["subagent_id"] for r in CAPACITY.open_rows_any_pid()}


def test_a_row_without_a_binding_is_stale_after_the_cutoff():
    _row("ghost-no-binding", hours_old=48)
    stale = CAPACITY.stale_open_rows(older_than_hours=24)
    assert {r["subagent_id"] for r in stale} == {"ghost-no-binding"}
    assert stale[0]["evidence"] == "no binding"


def test_a_young_row_without_a_binding_is_left_alone():
    _row("fresh-no-binding", hours_old=0.2)
    assert CAPACITY.stale_open_rows(older_than_hours=24) == []


def test_a_row_whose_session_ended_is_still_stale():
    PLUGIN.db.write_binding(
        "ended-sess",
        {"mode": "repo", "repo": "r", "slug": "s", "path": "/tmp/s",
         "session_ended_at": "2026-12-01T00:00:00Z"},
    )
    _row("ghost-ended", hours_old=48, session_id="ended-sess")
    stale = CAPACITY.stale_open_rows(older_than_hours=24)
    assert [(r["subagent_id"], r["evidence"]) for r in stale] == [("ghost-ended", "session-ended")]


def test_a_modeless_binding_is_stale():
    """Probe rows and purged sessions: a binding with no mode never was a session."""
    PLUGIN.db.write_binding("shell-sess", {"path": "/tmp/s"})
    _row("ghost-shell", hours_old=48, session_id="shell-sess")
    stale = CAPACITY.stale_open_rows(older_than_hours=24)
    assert [(r["subagent_id"], r["evidence"]) for r in stale] == [("ghost-shell", "shell binding")]


def test_a_row_with_an_open_binding_is_never_stale():
    PLUGIN.db.write_binding(
        "alive-sess", {"mode": "repo", "repo": "r", "slug": "s", "path": "/tmp/s"}
    )
    _row("maybe-alive", hours_old=72, session_id="alive-sess")
    assert CAPACITY.stale_open_rows(older_than_hours=24) == []


def test_a_stale_manifest_does_not_protect_a_row(tmp_path, monkeypatch):
    """A crashed writer leaves "running" forever: freshness must bound the exemption."""
    import os
    import time as _time

    live = tmp_path / "live" / "deleg_abandoned"
    live.mkdir(parents=True)
    manifest = live / "manifest.json"
    manifest.write_text('{"delegation_id": "deleg_abandoned", "tasks": [{"status": "running"}]}')
    eight_hours_ago = _time.time() - 8 * 3600
    os.utime(manifest, (eight_hours_ago, eight_hours_ago))
    monkeypatch.setattr(CAPACITY, "live_transcript_root", lambda: tmp_path / "live")

    _row("ghost-abandoned", hours_old=48, delegation_id="deleg_abandoned")
    stale = CAPACITY.stale_open_rows(older_than_hours=24)
    assert [r["subagent_id"] for r in stale] == ["ghost-abandoned"], stale


def test_a_running_manifest_keeps_the_row_open(tmp_path, monkeypatch):
    live = tmp_path / "live" / "deleg_running"
    live.mkdir(parents=True)
    (live / "manifest.json").write_text(
        '{"delegation_id": "deleg_running", "tasks": [{"status": "running"}]}'
    )
    monkeypatch.setattr(CAPACITY, "live_transcript_root", lambda: tmp_path / "live")
    _row("ghost-but-running", hours_old=48, delegation_id="deleg_running")
    assert CAPACITY.stale_open_rows(older_than_hours=24) == []


def test_close_stale_rows_closes_only_the_stale_ones():
    _row("ghost-old", hours_old=48)
    _row("ghost-young", hours_old=0.1)
    report = CAPACITY.close_stale_rows(apply=True)
    assert report["closed"] == 1, report
    assert _open_ids() == {"ghost-young"}


def test_a_report_only_pass_closes_nothing():
    _row("ghost-report", hours_old=48)
    assert CAPACITY.close_stale_rows(apply=False)["closed"] == 0
    assert _open_ids() == {"ghost-report"}
