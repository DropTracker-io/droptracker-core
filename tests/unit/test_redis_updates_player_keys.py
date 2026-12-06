"""services/redis_updates.player_key_names: a player's keys are deleted by
name, never found with SCAN.

On 2026-12-06 the player-updates loop SCANned the whole keyspace (~5M keys)
for ``player:{id}:*`` on every rebuild, which kept Redis ~50% busy and backed
the submission queue up by 30+ minutes. These tests pin that the computed
names cover every shape the trackers write, and that clearing a player never
SCANs. Loaded by file path (conftest stubs ``services.redis_updates``).
"""

import importlib.util
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_REAL_PATH = Path(__file__).resolve().parents[2] / "services" / "redis_updates.py"


@pytest.fixture()
def ru():
    spec = importlib.util.spec_from_file_location("_real_redis_updates_keys", _REAL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_real_redis_updates_keys"] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop("_real_redis_updates_keys", None)


def test_covers_every_written_shape(ru):
    names = set(ru.player_key_names(42, today=date(2026, 12, 6)))
    for key in (
        "player:42:all:total_loot",
        "player:42:all:recent_items",
        "player:42:202410:total_items",
        "player:42:202612:high_value_items",
        "player:42:202412:npc_totals",
        "player:42:daily:20241015:total_loot",
        "player:42:daily:20261206:drop_history",
        "player:42:daily:20261207:recent_items",  # a host a day ahead
    ):
        assert key in names, key
    assert not any(":43:" in n for n in names)


def test_writer_keys_are_covered(ru):
    """Every key _get_redis_keys builds for the main world is in the list."""
    from datetime import datetime

    tracker = ru.RedisLootTracker()
    keys = tracker._get_redis_keys(7, 202611, drop_date=datetime(2026, 11, 3))
    names = set(ru.player_key_names(7, today=date(2026, 12, 6)))
    assert set(keys.values()) <= names


def test_clear_deletes_by_name_without_scanning(ru, monkeypatch):
    client = MagicMock()
    client.scan_iter.side_effect = AssertionError("must not SCAN")
    monkeypatch.setattr(ru.redis_client, "client", client, raising=False)
    ru.RedisLootTracker()._clear_player_redis_data(9)
    deleted = [k for call in client.delete.call_args_list for k in call.args]
    assert deleted == ru.player_key_names(9)
    assert all(len(call.args) <= 1000 for call in client.delete.call_args_list)
