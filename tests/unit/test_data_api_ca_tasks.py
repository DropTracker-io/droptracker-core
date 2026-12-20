"""Per-task combat achievements on the Data API (ticket #574)."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

from services.state_sync import completed_task_ids

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sect = _load("_real_sections_ca", "data_api/sections.py")
ref = _load("_real_reference_ca", "data_api/routes/reference.py")

REGISTRY = [
    {"index": 0, "name": "Noxious Foe", "tier": "Easy", "varp": 3116, "bit": 0,
     "monster": "Aberrant Spectre", "description": "Kill one.", "type": "Kill Count"},
    {"index": 1, "name": "Top Bit", "tier": "Master", "varp": 3116, "bit": 31,
     "monster": "X", "description": "d", "type": "Mechanical"},
    {"index": 2, "name": "Other Varp", "tier": "Hard", "varp": 3117, "bit": 2,
     "monster": "Y", "description": "d", "type": "Speed"},
]


class TestDecoding:
    def test_set_bits_become_task_ids(self):
        assert completed_task_ids({3116: 1, 3117: 4}, REGISTRY) == [0, 2]

    def test_a_negative_varp_still_decodes_its_top_bit(self):
        # Signed 32-bit: bit 31 set arrives negative.
        assert completed_task_ids({3116: -2147483648}, REGISTRY) == [1]

    def test_no_registry_is_none_not_empty(self):
        assert completed_task_ids({3116: 1}, []) is None
        assert completed_task_ids({3116: 1}, [{"name": "no varp"}]) is None

    def test_nothing_done_is_empty(self):
        assert completed_task_ids({}, REGISTRY) == []


class _Session:
    def __init__(self, *results):
        self.results = list(results)

    def execute(self, _statement):
        return _Rows(self.results.pop(0))


class _Rows(list):
    def first(self):
        return self[0] if self else None


def _registry_row():
    return [(json.dumps({"tasks": REGISTRY}), datetime(2026, 12, 1))]


class TestSection:
    def setup_method(self):
        sect._ca_registry_cache = None

    def test_completed_ids_per_player(self):
        at = datetime(2026, 12, 10, 10, 2)
        session = _Session(_registry_row(),
                           [(1, json.dumps({"3116": 1, "3117": 4}), at, at)])
        out = sect._load_ca_tasks(session, [1], {})
        assert out[1]["completed"] == [0, 2]
        assert out[1]["count"] == 2
        assert out[1]["synced_at"].startswith("2026-12-10")

    def test_without_a_registry_nobody_is_reported(self):
        assert sect._load_ca_tasks(_Session([]), [1], {}) == {}

    def test_an_empty_registry_is_not_cached(self):
        sect.ca_task_registry(_Session([]))
        assert sect._ca_registry_cache is None
        tasks, _ = sect.ca_task_registry(_Session(_registry_row()))
        assert len(tasks) == 3 and sect._ca_registry_cache is not None

    def test_the_section_is_registered_and_priced(self):
        assert "ca_tasks" in sect.ALL_SECTION_KEYS


class TestReference:
    def test_shape(self):
        out = ref.combat_achievements_payload(REGISTRY, datetime(2026, 12, 1))
        assert out["task_count"] == 3
        assert out["by_tier"] == {"Easy": 1, "Master": 1, "Hard": 1}
        assert out["tasks"][0] == {"id": 0, "name": "Noxious Foe", "description": "Kill one.",
                                   "tier": "Easy", "points": 1, "monster": "Aberrant Spectre",
                                   "type": "Kill Count"}
        assert "varp" not in out["tasks"][0]

    def test_nothing_usable_is_none(self):
        assert ref.combat_achievements_payload([{"name": "no id"}], None) is None
