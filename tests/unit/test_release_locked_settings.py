"""A clan setting with ``min_plugin`` can't be turned on until that plugin
version is out, on any of the three surfaces that save settings."""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

import web_api.routes.config as cfg
from tests.local_artifacts import ts_registry
from utils import group_config, plugin_release
from web_api import config_registry as reg
from web_api.common import ProblemException

KEY = "post_clip_videos"


@pytest.fixture
def state(monkeypatch):
    now = {"released": "6.1.34", "stored": None}
    monkeypatch.setattr(plugin_release, "advertised_row",
                        lambda s: SimpleNamespace(config_value=now["released"]) if now["released"] else None)
    monkeypatch.setattr(group_config, "get", lambda s, g, k, default=None: now["stored"])
    monkeypatch.setattr(cfg, "db_session", lambda: nullcontext(object()))
    return now


@pytest.mark.parametrize("released,out", [
    ("6.1.49", False), ("6.1.50", True), ("6.2.0", True), ("7.0", True), (None, False), ("soon", False)])
def test_a_release_counts_from_its_version_on(state, released, out):
    state["released"] = released
    assert plugin_release.is_released("6.1.50", object()) is out


def test_the_site_refuses_to_turn_it_on_early(state):
    with pytest.raises(ProblemException) as e:
        cfg._refuse_unreleased(5, {KEY: True})
    assert e.value.status == 422 and "6.1.50" in e.value.detail


def test_a_clan_that_has_it_keeps_it_and_can_turn_it_off(state):
    cfg._refuse_unreleased(5, {KEY: False})
    state["stored"] = "1"
    cfg._refuse_unreleased(5, {KEY: True})


def test_it_opens_by_itself(state):
    state["released"] = "6.1.50"
    cfg._refuse_unreleased(5, {KEY: True})


def test_in_game_it_says_which_version(state):
    pa = pytest.importorskip("api.routes.plugin_admin")
    errors = pa._validate(object(), 7, 5, {KEY: True})
    assert errors == {KEY: "Available once plugin version 6.1.50 is out."}
    assert pa._validate(object(), 7, 5, {KEY: False}) == {}
    state["stored"] = "1"
    assert pa._validate(object(), 7, 5, {KEY: True}) == {}


def test_the_discord_panel_leaves_it_out_until_then(state, monkeypatch):
    panel = pytest.importorskip("services.group_onboarding_panel")
    monkeypatch.setattr(plugin_release, "is_released", lambda v, s=None: False)
    assert KEY not in {f["key"] for f in panel.category_fields("style")}
    monkeypatch.setattr(plugin_release, "is_released", lambda v, s=None: True)
    assert KEY in {f["key"] for f in panel.category_fields("style")}


@pytest.mark.skipif(ts_registry("group-config.ts") is None, reason="web repo not checked out beside this one")
def test_the_website_waits_for_the_same_version():
    src = ts_registry("group-config.ts").read_text(encoding="utf-8")
    for field in reg.GROUP_CONFIG_FIELDS:
        if field.get("min_plugin"):
            line = next(x for x in src.splitlines() if f'key: "{field["key"]}"' in x)
            assert f'minPlugin: "{field["min_plugin"]}"' in line
