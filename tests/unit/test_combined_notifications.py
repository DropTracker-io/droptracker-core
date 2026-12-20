"""Combined notification posts (services/combined_notifications.py).

One Discord message for a batch: a kill's drops (grouped exactly, by the
payload's bundle id) and a burst of collection log slots or combat
achievements (grouped by a quiet spell). Covered here: the pure rules, the
intake stamp, and the queue claiming a batch end to end on SQLite.
"""
import asyncio
import importlib.util
import io
import json
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_REPO, rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cn = _load("services.combined_notifications", "services/combined_notifications.py")

for _name in ("services.contribution_notifications", "services.event_notifications"):
    if _name not in sys.modules:
        sys.modules[_name] = MagicMock()
ns = _load("_notification_combined_under_test", "services/notification_service.py")

NOW = datetime(2026, 12, 20, 12, 0, 0)


def _ago(seconds):
    return NOW - timedelta(seconds=seconds)


# --- settings ----------------------------------------------------------------------

class TestSettings:
    def test_parse_types_keeps_known_values_only(self):
        assert cn.parse_combine_types("drop, ca,pb,,clog") == frozenset({"drop", "ca", "clog"})
        assert cn.parse_combine_types(None) == frozenset()
        assert cn.parse_combine_types("") == frozenset()

    def test_image_mode_defaults_to_items(self):
        assert cn.parse_image_mode("top") == "top"
        assert cn.parse_image_mode("TOP ") == "top"
        assert cn.parse_image_mode("whatever") == "items"
        assert cn.parse_image_mode(None) == "items"

    def test_lookup_fault_means_not_combined(self, monkeypatch):
        from utils import group_config as gc

        def boom(*_a, **_k):
            raise RuntimeError("db down")

        monkeypatch.setattr(gc, "get", boom)
        assert cn.combine_enabled(MagicMock(), 5, "drop") is False

    def test_only_combinable_types(self, monkeypatch):
        from utils import group_config as gc

        monkeypatch.setattr(gc, "get", lambda *_a, **_k: "drop,clog,ca")
        assert cn.combine_enabled(MagicMock(), 5, "drop") is True
        assert cn.combine_enabled(MagicMock(), 5, "pb") is False
        assert cn.combine_enabled(MagicMock(), None, "drop") is False

    def test_registry_offers_both_settings(self):
        from web_api import config_registry as reg

        keys = {d["key"]: d for d in reg.GROUP_CONFIG_FIELDS}
        combine = keys[cn.COMBINE_TYPES_KEY]
        assert combine["type"] == "multiselect"
        assert {o["value"] for o in combine["options"]} == set(cn.COMBINABLE_TYPES)
        image = keys[cn.COMBINED_IMAGE_KEY]
        assert image["default"] == cn.DEFAULT_IMAGE_MODE
        assert set(image["options"]) == set(cn.IMAGE_MODES)


# --- which rows join ------------------------------------------------------------------

class TestRowCanCombine:
    def test_drop_needs_a_bundle(self):
        assert cn.row_can_combine("drop", {"bundle_id": "b1"}) is True
        assert cn.row_can_combine("drop", {}) is False

    def test_tests_and_videos_go_alone(self):
        assert cn.row_can_combine("drop", {"bundle_id": "b1", "test": True}) is False
        assert cn.row_can_combine("clog", {"video_key": "v"}) is False

    def test_other_types_never_combine(self):
        assert cn.row_can_combine("pb", {"bundle_id": "b1"}) is False

    def test_drops_batch_by_bundle_others_by_time(self):
        assert cn.same_batch("drop", {"bundle_id": "a"}, {"bundle_id": "a"}) is True
        assert cn.same_batch("drop", {"bundle_id": "a"}, {"bundle_id": "b"}) is False
        assert cn.same_batch("clog", {}, {}) is True


class TestHoldDecision:
    def test_drop_waits_for_the_bundle(self):
        assert cn.hold_decision("drop", NOW, [_ago(1)], bundle_done=False) == "wait"
        assert cn.hold_decision("drop", NOW, [_ago(1)], bundle_done=True) == "go"

    def test_drop_never_waits_past_the_cap(self):
        cap = cn.MAX_HOLD_SECONDS["drop"]
        assert cn.hold_decision("drop", NOW, [_ago(cap), _ago(1)], bundle_done=False) == "go"

    def test_clog_waits_for_a_quiet_spell(self):
        quiet = cn.QUIET_SECONDS["clog"]
        assert cn.hold_decision("clog", NOW, [_ago(quiet + 5), _ago(2)]) == "wait"
        assert cn.hold_decision("clog", NOW, [_ago(quiet + 5), _ago(quiet)]) == "go"

    def test_steady_trickle_is_capped_from_the_oldest(self):
        cap = cn.MAX_HOLD_SECONDS["ca"]
        assert cn.hold_decision("ca", NOW, [_ago(cap + 1), _ago(1)]) == "go"

    def test_no_times_goes(self):
        assert cn.hold_decision("ca", NOW, []) == "go"


# --- combining -----------------------------------------------------------------------

def _drop(item, value, qty=1, item_id=None, **extra):
    return {"item_name": item, "total_value": value, "quantity": qty, "item_id": item_id,
            "bundle_id": "b1", "drop_id": hash(item) % 10_000, **extra}


class TestCombineDrops:
    def test_lead_is_the_most_valuable_and_values_add_up(self):
        datas = [_drop("Rune platebody", 38_000), _drop("Twisted bow", 1_200_000_000, item_id=20997),
                 _drop("Dexterous prayer scroll", 22_000_000, item_id=21034)]
        combined = cn.combine("drop", datas, loot_value=1_222_100_000)
        assert combined.data["item_name"] == "Twisted bow"
        assert combined.combined_value == 1_222_038_000
        assert combined.loot_value == 1_222_100_000
        assert combined.count == 3
        assert combined.item_ids[:2] == (20997, 21034)
        assert "Twisted bow" in combined.lines[0]
        assert combined.datas == datas

    def test_partial_tally_never_reads_below_the_post(self):
        combined = cn.combine("drop", [_drop("A", 10), _drop("B", 20)], loot_value=5)
        assert combined.loot_value == 30

    def test_unknown_tally_stays_unknown(self):
        combined = cn.combine("drop", [_drop("A", 10), _drop("B", 20)], loot_value=None)
        assert combined.loot_value is None
        assert cn.combined_values(combined)["{loot_value}"] == ""

    def test_points_add_up_and_total_is_the_latest(self):
        datas = [
            _drop("A", 10, group_points_awarded=5, group_points_receiver_total=105,
                  group_points_members_awarded=["Ron"], has_awarded_points=True),
            _drop("B", 20, group_points_awarded=3, group_points_receiver_total=108,
                  group_points_members_awarded=["Ron", "Bob"], has_awarded_points=True),
        ]
        merged = cn.combine("drop", datas).data
        assert merged["group_points_awarded"] == 8
        assert merged["group_points_receiver_total"] == 108
        assert merged["group_points_members_awarded"] == ["Ron", "Bob"]
        assert merged["group_points_member_count"] == 2

    def test_values_redefine_the_post_value(self):
        combined = cn.combine("drop", [_drop("A", 1_500_000), _drop("B", 2_500_000, qty=3)])
        values = cn.combined_values(combined)
        assert values["{item_count}"] == "2"
        assert values["{total_value}"] == "`4,000,000`"
        assert values["{combined_value}"] == values["{item_value}"]
        assert "3 x [B]" in values["{item_list}"]

    def test_wiki_links_survive_parentheses(self):
        line = cn._drop_line({"item_name": "Ring of wealth (5)", "total_value": 1})
        assert "(https://oldschool.runescape.wiki/w/Ring_of_wealth_%285%29)" in line


class TestCombineAchievements:
    def test_ca_lead_is_the_tier_unlock_then_the_highest_tier(self):
        datas = [
            {"task_name": "Noxious Foe", "tier": "Easy", "points_awarded": 1, "points_total": 100},
            {"task_name": "Perfect Zulrah", "tier": "Elite", "points_awarded": 4, "points_total": 104},
            {"task_name": "Zulrah Veteran", "tier": "Medium", "points_awarded": 2, "points_total": 106,
             "completed_tier": "Medium"},
        ]
        combined = cn.combine("ca", datas)
        assert combined.data["task_name"] == "Zulrah Veteran"
        assert combined.data["points_awarded"] == 7
        assert combined.data["points_total"] == 106
        values = cn.combined_values(combined)
        assert values["{task_count}"] == "3"
        assert "Perfect Zulrah" in values["{task_list}"]

    def test_ca_without_an_unlock_leads_with_the_highest_tier(self):
        datas = [{"task_name": "A", "tier": "2"}, {"task_name": "B", "tier": "4"}]
        assert cn.combine("ca", datas).data["task_name"] == "B"

    def test_clog_lead_is_a_completed_page_else_the_newest(self):
        datas = [
            {"item_name": "Tanzanite fang", "log_slots": 800},
            {"item_name": "Magic fang", "log_slots": 801, "completed_collection": "Zulrah"},
            {"item_name": "Serpentine visage", "log_slots": 799},
        ]
        combined = cn.combine("clog", datas)
        assert combined.data["item_name"] == "Magic fang"
        assert combined.data["log_slots"] == 801
        assert cn.combine("clog", [datas[0], datas[2]]).data["item_name"] == "Serpentine visage"


class TestFormatList:
    def test_cuts_to_the_line_limit(self):
        text = cn.format_list([f"line {i}" for i in range(20)], limit=5)
        assert text.splitlines()[-1] == "+15 more"
        assert len(text.splitlines()) == 6

    def test_cuts_to_the_field_limit(self):
        lines = ["x" * 400 for _ in range(5)]
        text = cn.format_list(lines, limit=15, max_chars=1024)
        assert len(text) <= 1024
        assert text.endswith("more")

    def test_short_list_is_untouched(self):
        assert cn.format_list(["a", "b"]) == "a\nb"


class TestTemplateMentions:
    def test_finds_token_in_fields(self):
        embed = SimpleNamespace(title="t", description=None, footer=None,
                                fields=[SimpleNamespace(name="Loot", value="{item_list}")])
        assert cn.template_mentions(embed, "{item_list}") is True
        assert cn.template_mentions(embed, "{task_list}") is False
        assert cn.template_mentions(None, "{item_list}") is False


class TestItemGrid:
    def test_grid_shape(self):
        assert cn.grid_shape(1) == (1, 1)
        assert cn.grid_shape(2) == (2, 1)
        assert cn.grid_shape(5) == (3, 2)
        assert cn.grid_shape(40) == (4, 4)

    def test_renders_icons_it_has_and_skips_the_rest(self, tmp_path, monkeypatch):
        from PIL import Image
        from utils import item_images

        for item_id in (1, 2):
            Image.new("RGBA", (36, 32), (200, 0, 0, 255)).save(tmp_path / f"{item_id}.png")
        monkeypatch.setattr(item_images, "item_image_path", lambda i: str(tmp_path / f"{int(i)}.png"))
        png = cn.render_item_grid([1, 2, 3], [1, 25_000, 1])
        assert png is not None
        image = Image.open(io.BytesIO(png))
        assert image.size == (2 * 36 * 2, 32 * 2)

    def test_nothing_drawable_is_none(self, tmp_path, monkeypatch):
        from utils import item_images

        monkeypatch.setattr(item_images, "item_image_path", lambda i: str(tmp_path / "missing.png"))
        assert cn.render_item_grid([1, 2]) is None


# --- intake stamp --------------------------------------------------------------------------

class TestStampDropBundle:
    def test_two_drops_share_a_fresh_id(self):
        from api.routes.webhook import stamp_drop_bundle

        items = [{"type": "drop", "_bundle_id": "client"}, {"type": "npc"}, {"type": "clog"}]
        stamp_drop_bundle(items)
        assert items[0]["_bundle_id"] == items[1]["_bundle_id"] != "client"
        assert "_bundle_id" not in items[2]

    def test_a_lone_drop_gets_none_and_loses_a_client_value(self):
        from api.routes.webhook import stamp_drop_bundle

        items = [{"type": "drop", "_bundle_id": "client"}]
        stamp_drop_bundle(items)
        assert "_bundle_id" not in items[0]


# --- the sender's helpers ---------------------------------------------------------------------

class _Embed:
    def __init__(self, fields=None):
        self.fields = list(fields or [])
        self.thumbnail = None

    def add_field(self, name, value, inline=False):
        self.fields.append(SimpleNamespace(name=name, value=value, inline=inline))

    def set_thumbnail(self, url):
        self.thumbnail = SimpleNamespace(url=url)


class TestSenderHelpers:
    def test_list_field_goes_first(self):
        combined = cn.combine("drop", [_drop("A", 10), _drop("B", 20)])
        embed = _Embed([SimpleNamespace(name="Player Stats", value="x", inline=True)])
        ns.NotificationService._add_combined_list(embed, combined, True, "en")
        assert embed.fields[0].name == "Loot (2)"
        assert "[B]" in embed.fields[0].value
        assert embed.fields[1].name == "Player Stats"

    def test_a_design_with_its_own_list_gets_no_field(self):
        combined = cn.combine("ca", [{"task_name": "A"}, {"task_name": "B"}])
        template = SimpleNamespace(title="", description="{task_list}", footer=None, fields=[])
        assert ns.NotificationService._combined_list_needed(combined, template) is False
        assert ns.NotificationService._combined_list_needed(None, template) is False

    def test_drops_in_post_is_the_batch_while_combined(self):
        combined = cn.combine("drop", [_drop("A", 10), _drop("B", 20)])
        token = ns._COMBINED.set(combined)
        try:
            assert len(ns.NotificationService._drops_in_post({"drop_id": 1})) == 2
            assert ns.NotificationService._combined_for("drop") is combined
            assert ns.NotificationService._combined_for("clog") is None
        finally:
            ns._COMBINED.reset(token)
        assert ns.NotificationService._drops_in_post({"drop_id": 1}) == [{"drop_id": 1}]

    def test_grid_respects_mode_and_a_custom_thumbnail(self):
        service = ns.NotificationService(MagicMock(), MagicMock())
        combined = cn.combine("drop", [_drop("A", 10, item_id=1), _drop("B", 20, item_id=2)])
        combined.image_mode = "top"
        assert asyncio.run(service._combined_grid(combined, _Embed(), "")) is None
        combined.image_mode = "items"
        assert asyncio.run(service._combined_grid(combined, _Embed(), "https://x/logo.png")) is None

    def test_settle_followers_takes_the_leads_outcome(self):
        lead = SimpleNamespace(id=7, status="sent", error_message=None)
        followers = [SimpleNamespace(id=8, status="processing", error_message=None, processed_at=None)]
        ns.NotificationService._settle_followers(MagicMock(), lead, followers)
        assert followers[0].status == "sent"
        assert "combined into notification 7" in followers[0].error_message
        lead.status, lead.error_message = "failed", "No channel configured"
        ns.NotificationService._settle_followers(MagicMock(), lead, followers)
        assert followers[0].status == "failed"
        assert followers[0].error_message == "No channel configured"


# --- end to end on the queue ---------------------------------------------------------------------

@pytest.fixture
def queue(monkeypatch):
    """A real notification_queue on SQLite, and a service whose send is a probe."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from db.models import NotificationQueue

    engine = create_engine("sqlite://")
    NotificationQueue.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    class _Ctx:
        def __enter__(self):
            self.s = factory()
            return self.s

        def __exit__(self, *exc):
            self.s.close()

    api_core = MagicMock()
    api_core.get_db_session = lambda: _Ctx()
    monkeypatch.setitem(sys.modules, "api.core", api_core)
    monkeypatch.setitem(sys.modules, "services.combined_notifications", cn)

    from utils import group_config as gc

    settings = {cn.COMBINE_TYPES_KEY: "drop,clog"}
    monkeypatch.setattr(gc, "get", lambda _s, _g, key, default=None: settings.get(key, default))
    bundle = {"done": True}
    monkeypatch.setattr(cn, "bundle_state", lambda _b: (bundle["done"], 50_000_000, 3))

    service = ns.NotificationService(MagicMock(), MagicMock())
    sent = []

    async def probe(notification, _session):
        combined = ns._COMBINED.get()
        sent.append((notification.id, combined))
        notification.status = "sent"
        _session.commit()

    service.process_notification_with_session = probe

    def add(ntype, data, age, player_id=1, group_id=5):
        s = factory()
        row = NotificationQueue(notification_type=ntype, player_id=player_id, group_id=group_id,
                                data=json.dumps(data), status="pending",
                                created_at=datetime.now() - timedelta(seconds=age))
        s.add(row)
        s.commit()
        s.close()
        return row.id

    def statuses():
        s = factory()
        out = {r.id: (r.status, r.error_message) for r in s.query(NotificationQueue).all()}
        s.close()
        return out

    return SimpleNamespace(service=service, add=add, sent=sent, statuses=statuses,
                           settings=settings, bundle=bundle)


def _run(service, nid):
    return asyncio.run(service._process_one_notification(nid))


class TestQueueEndToEnd:
    def test_a_bundle_goes_out_as_one_post(self, queue):
        a = queue.add("drop", _drop("A", 3_000_000), 2)
        b = queue.add("drop", _drop("B", 9_000_000), 2)
        c = queue.add("drop", _drop("C", 4_000_000), 2)
        assert _run(queue.service, a) == 1
        assert len(queue.sent) == 1
        lead_id, combined = queue.sent[0]
        assert lead_id == a
        assert combined.count == 3 and combined.data["item_name"] == "B"
        assert combined.loot_value == 50_000_000
        status = queue.statuses()
        assert status[b] == ("sent", f"combined into notification {a}")
        assert status[c][0] == "sent"
        # The siblings' own turns find nothing left to send.
        assert _run(queue.service, b) == 0
        assert len(queue.sent) == 1

    def test_waits_while_the_bundle_is_still_arriving(self, queue):
        queue.bundle["done"] = False
        a = queue.add("drop", _drop("A", 3_000_000), 1)
        queue.add("drop", _drop("B", 9_000_000), 1)
        assert _run(queue.service, a) == 0
        assert queue.sent == []
        assert queue.statuses()[a][0] == "pending"

    def test_other_bundles_players_and_groups_stay_apart(self, queue):
        a = queue.add("drop", _drop("A", 1), 2)
        queue.add("drop", {**_drop("B", 2), "bundle_id": "other"}, 2)
        queue.add("drop", _drop("C", 3), 2, player_id=2)
        queue.add("drop", _drop("D", 4), 2, group_id=6)
        _run(queue.service, a)
        assert queue.sent == [(a, None)]  # alone: no sibling shares all three

    def test_setting_off_sends_alone_without_waiting(self, queue):
        queue.settings[cn.COMBINE_TYPES_KEY] = "clog"
        queue.bundle["done"] = False
        a = queue.add("drop", _drop("A", 1), 0)
        queue.add("drop", _drop("B", 2), 0)
        _run(queue.service, a)
        assert queue.sent == [(a, None)]

    def test_clogs_wait_for_quiet_then_combine(self, queue):
        a = queue.add("clog", {"item_name": "Tanzanite fang"}, 20)
        b = queue.add("clog", {"item_name": "Magic fang"}, 1)
        assert _run(queue.service, a) == 0
        assert queue.sent == []

    def test_clogs_after_quiet_combine(self, queue):
        quiet = cn.QUIET_SECONDS["clog"]
        a = queue.add("clog", {"item_name": "Tanzanite fang"}, quiet + 3)
        b = queue.add("clog", {"item_name": "Magic fang"}, quiet + 1)
        assert _run(queue.service, a) == 1
        assert queue.sent[0][1].count == 2
        assert queue.statuses()[b][0] == "sent"

    def test_a_transient_failure_requeues_the_whole_batch(self, queue, monkeypatch):
        a = queue.add("drop", _drop("A", 1), 2)
        b = queue.add("drop", _drop("B", 2), 2)

        async def flaky(_n, _s):
            raise RuntimeError("503")

        queue.service.process_notification_with_session = flaky
        monkeypatch.setattr(queue.service, "_should_retry_send", lambda *_a: True)
        assert _run(queue.service, a) == 0
        status = queue.statuses()
        assert status[a][0] == "pending" and status[b][0] == "pending"
