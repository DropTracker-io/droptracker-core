"""The Loot Sweep board's "who got this" card (GET .../loot-sweep/receipts)."""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import web_api
import web_api.routes.events as api

CONFIG = json.dumps({"kind": "loot_sweep", "groups": [
    {"npcs": ["Zulrah"], "items": [{"item_name": "Tanzanite fang", "points": 5}]},
    {"npcs": ["Callisto"], "items": [{"item_name": "Dragon 2h sword", "points": 3}]},
]})


class _Query:
    def __init__(self, first=None):
        self._first = first

    def filter(self, *_a):
        return self

    distinct = filter

    def first(self):
        return self._first

    def all(self):
        return []


@pytest.fixture
def get(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "services" / "loot_sweep.py"
    spec = importlib.util.spec_from_file_location("services.loot_sweep", path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "services.loot_sweep", mod)
    monkeypatch.setattr(sys.modules["services"], "loot_sweep", mod, raising=False)
    spec.loader.exec_module(mod)

    rows = {api.Event: SimpleNamespace(id=9), api.EventTask: SimpleNamespace(id=4, config=CONFIG)}

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def query(self, *entities):
            return _Query(rows.get(entities[0]) if len(entities) == 1 else None)

    monkeypatch.setattr(api, "db_session", _Session)
    monkeypatch.setattr(api, "optional_user_id", lambda: None)
    monkeypatch.setattr(api, "_is_restricted", lambda _ev: False)
    monkeypatch.setattr(api, "_tasks_visible", lambda *_a: True)

    def _get(query):
        async def _call():
            resp = await web_api.create_app().test_client().get(
                f"/api/v1/events/9/loot-sweep/receipts?task_id=4&{query}")
            return resp.status_code, await resp.get_json()
        return asyncio.new_event_loop().run_until_complete(_call())
    return _get


@pytest.mark.parametrize("query, group", [
    ("item=Dragon 2h sword", 1),            # no group: the one listing the item
    ("item=Dragon 2h sword&group=1", 1),
    ("item=Tanzanite fang&group=0", 0),
])
def test_the_group_is_optional(get, query, group):
    status, body = get(query)
    assert (status, body.get("group")) == (200, group)


@pytest.mark.parametrize("query", ["item=Twisted bow", "item=Tanzanite fang&group=7"])
def test_an_unknown_item_or_group_is_a_404(get, query):
    assert get(query)[0] == 404
