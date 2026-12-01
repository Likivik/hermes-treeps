"""A swallowed write failure must be loud once, counted always, and never fatal."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plugin_loader  # noqa: E402

ERRORS = plugin_loader.PLUGIN.errors
DB = plugin_loader.STORE.db


def test_count_increments_and_warning_is_rate_limited(caplog):
    ERRORS._LAST_LOGGED.clear()
    with caplog.at_level(logging.WARNING, logger="hermes_treeps.errors"):
        first = ERRORS.report("unit.test", RuntimeError("boom"))
        second = ERRORS.report("unit.test", RuntimeError("boom again"))
    assert (first, second) == (1, 2), "the counter counts every failure"
    warnings = [r for r in caplog.records if "unit.test" in r.getMessage()]
    assert len(warnings) == 1, "only one WARNING within the hour"
    assert DB.get_kv("error_count:unit.test") == "2"


def test_it_never_raises_even_when_the_database_is_gone(monkeypatch):
    def boom(_key, _value=None):
        raise RuntimeError("db is down")

    monkeypatch.setattr(DB, "get_kv", boom)
    monkeypatch.setattr(DB, "set_kv", boom)
    assert ERRORS.report("unit.broken", RuntimeError("x")) >= 1
