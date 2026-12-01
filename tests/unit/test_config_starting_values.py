"""GET /groups/{id}/config/starting-values: what a brand-new group starts with.

New groups copy the template group's rows, which differ from the registry
defaults on several keys. The settings page's "changed from default" view
compares against this, so it must prefer the template row, fall back to the
registry default for keys the template lacks, and never hand out secrets.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import web_api.routes.config as cfg
from web_api import config_registry as reg


class _Query:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *a, **k):
        return self

    def order_by(self, *a, **k):
        return self

    def all(self):
        return self._rows


class _Session:
    def __init__(self, rows):
        self._rows = rows

    def query(self, *a, **k):
        return _Query(self._rows)


class _CM:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *exc):
        return False


class _FakeConfigRow(SimpleNamespace):
    group_id = config_key = id = MagicMock()


def _row(key, value, long_value=None):
    return SimpleNamespace(config_key=key, config_value=value, long_value=long_value)


def _load(monkeypatch, rows):
    monkeypatch.setattr(cfg, "db_session", lambda: _CM(_Session(rows)))
    monkeypatch.setattr(cfg, "GroupConfiguration", _FakeConfigRow)
    return cfg.load_starting_values()


def test_template_row_wins_over_registry_default(monkeypatch):
    out = _load(monkeypatch, [_row("minimum_value_to_notify", "1000"), _row("send_stacks_of_items", "1")])
    assert out["minimum_value_to_notify"] == 1000
    assert out["send_stacks_of_items"] is True


def test_lowest_id_duplicate_wins(monkeypatch):
    # Rows arrive ordered by id; the first is the one every reader's .first() sees.
    out = _load(monkeypatch, [_row("minimum_value_to_notify", "1000"), _row("minimum_value_to_notify", "9")])
    assert out["minimum_value_to_notify"] == 1000


def test_absent_key_falls_back_to_registry_default(monkeypatch):
    out = _load(monkeypatch, [])
    field = reg.get_config_field("notify_deaths")
    assert out["notify_deaths"] == reg.coerce_from_storage(field, None)


def test_secrets_managed_ids_and_name_are_left_out(monkeypatch):
    out = _load(monkeypatch, [_row("export_api_key", "secret"), _row("wom_verification_code", "x")])
    for key in reg.SENSITIVE_KEYS | reg.MANAGED_KEYS | {"group_name"}:
        assert key not in out


def test_description_is_the_new_group_default(monkeypatch):
    out = _load(monkeypatch, [])
    assert out["group_description"] == "An Old School RuneScape group."
