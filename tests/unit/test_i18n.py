"""utils/i18n.py — the bot's translation helpers (same model as the website)."""
import json

import pytest

from utils import i18n


@pytest.fixture
def dutch(tmp_path, monkeypatch):
    d = {
        "You have no linked accounts.": "Je hebt geen gekoppelde accounts.",
        "{player} received a drop:": "{player} kreeg een drop:",
        "{count} point|{count} points": "{count} punt|{count} punten",
        "View helpful commands": "Bekijk handige commando's",
        "Too long": "x" * 101,
    }
    (tmp_path / "nl.json").write_text(json.dumps(d), encoding="utf-8")
    monkeypatch.setattr(i18n, "_LOCALES_DIR", str(tmp_path))
    i18n._dicts.clear()
    i18n._mtimes.clear()
    yield d
    i18n._dicts.clear()
    i18n._mtimes.clear()


def test_english_is_the_key_and_the_fallback(dutch):
    assert i18n.tr("You have no linked accounts.", "en") == "You have no linked accounts."
    assert i18n.tr("You have no linked accounts.", "nl") == "Je hebt geen gekoppelde accounts."
    assert i18n.tr("Not translated", "nl") == "Not translated"
    assert i18n.tr("You have no linked accounts.", None) == "You have no linked accounts."


def test_placeholders_fill_and_unknown_ones_survive(dutch):
    assert i18n.tr("{player} received a drop:", "nl", player="Zezima") == "Zezima kreeg een drop:"
    # A default template keeps its notification placeholders for the renderer.
    assert i18n.tr_default("{player} received a drop:", "nl") == "{player} kreeg een drop:"
    assert i18n.interpolate("{a} and {b}", {"a": 1}) == "1 and {b}"


def test_plural(dutch):
    assert i18n.tr_plural(1, "{count} point", "{count} points", "nl") == "1 punt"
    assert i18n.tr_plural(5, "{count} point", "{count} points", "nl") == "5 punten"
    assert i18n.tr_plural(5, "{count} point", "{count} points", "en") == "5 points"
    assert i18n.tr_plural(2, "{count} pet", "{count} pets", "nl") == "2 pets"


def test_locale_normalisation():
    assert i18n.normalize_locale("nl") == "nl"
    assert i18n.normalize_locale("en-US") == "en"
    assert i18n.normalize_locale("de") == "en"
    assert i18n.normalize_locale(None) == "en"


def test_user_locale_prefers_the_stored_choice(monkeypatch):
    class Ctx:
        locale = "nl"
        author = type("A", (), {"id": 1})()

    monkeypatch.setattr(i18n, "user_id_for_discord", lambda s, d: 7)
    monkeypatch.setattr(i18n, "stored_user_locale", lambda s, uid: "en")
    assert i18n.user_locale(object(), ctx=Ctx()) == "en"
    monkeypatch.setattr(i18n, "stored_user_locale", lambda s, uid: None)
    assert i18n.user_locale(object(), ctx=Ctx()) == "nl"
    assert i18n.user_locale(None) == "en"


def test_ldesc_localises_and_respects_discords_limit(dutch, monkeypatch):
    import sys
    import types

    class LocalisedDesc:  # interactions is a MagicMock under the unit conftest
        def __init__(self, **kw):
            self.__dict__.update(kw)

    monkeypatch.setitem(sys.modules, "interactions", types.SimpleNamespace(LocalisedDesc=LocalisedDesc))
    d = i18n.ldesc("View helpful commands")
    assert d.english_us == "View helpful commands"
    assert getattr(d, "dutch", None) == "Bekijk handige commando's"
    assert i18n.ldesc("Too long") == "Too long"
    assert i18n.ldesc("No Dutch") == "No Dutch"
