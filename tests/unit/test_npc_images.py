"""NPC art lookup, saving and stand-ins (ticket 610)."""
import asyncio

import pytest

from utils import npc_images


@pytest.fixture(autouse=True)
def _img_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(npc_images, "NPC_IMG_DIR", str(tmp_path))
    npc_images._negative_cache.clear()
    yield tmp_path
    npc_images._negative_cache.clear()


def _touch(tmp_path, npc_id):
    (tmp_path / f"{npc_id}.png").write_bytes(b"png")


class TestTitleCandidates:
    def test_override_first_for_rows_we_minted(self):
        assert npc_images.wiki_title_candidates("Fractured Archive")[0] == "The Fractured Archive"

    def test_article_and_sentence_case(self):
        cands = npc_images.wiki_title_candidates("Deep Sea Trawling")
        assert "Deep sea trawling" in cands
        assert "The Leviathan" in npc_images.wiki_title_candidates("Leviathan")

    def test_parenthetical_base_comes_last(self):
        cands = npc_images.wiki_title_candidates("Cow (hard)")
        assert cands[0] == "Cow (hard)"
        assert cands[-1] == "Cow"

    def test_names_with_no_art_are_not_looked_up(self):
        assert npc_images.wiki_title_candidates("Clan Broadcast") == []
        assert npc_images.wiki_title_candidates("") == []


class TestVariants:
    @pytest.mark.parametrize("name", [
        "Vardorvis (Awakened)",
        "Doom of Mokhaiotl (Level: 8+)",
        "Hallowed Sepulchre Floor 3",
        "Theatre of Blood: Hard Mode",
    ])
    def test_variant_names(self, name):
        assert npc_images.is_variant_name(name)

    @pytest.mark.parametrize("name", ["Doom of Mokhaiotl", "Fractured Archive", "Bork", "Hallowed Sepulchre"])
    def test_not_variants(self, name):
        assert not npc_images.is_variant_name(name)

    def test_fallback_names_point_at_the_parent(self):
        assert npc_images.fallback_names("Vardorvis (Awakened)")[0] == "Vardorvis"
        assert npc_images.fallback_names("Doom of Mokhaiotl (Level: 3)")[0] == "Doom of Mokhaiotl"
        assert "Hallowed Sepulchre" in npc_images.fallback_names("Hallowed Sepulchre Floor 2")
        assert "The Leviathan" in npc_images.fallback_names("Leviathan")

    def test_same_name_rows_are_siblings(self):
        assert "Mummy" in npc_images.fallback_names("Mummy")


def _page(title, image=None, width=280, height=280, missing=False):
    page = {"title": title}
    if missing:
        page["missing"] = True
    if image:
        page["pageimage"] = image
        page["thumbnail"] = {"source": f"https://wiki/{image}", "width": width, "height": height}
    return {"query": {"pages": [page]}}


def _file(width=None):
    if width is None:
        return {"query": {"pages": [{"title": "File:x", "missing": True}]}}
    return {"query": {"pages": [{"title": "File:x", "imageinfo": [
        {"width": width, "height": width, "thumburl": f"https://wiki/file{width}", "url": "u"}]}]}}


def _fake_wiki(monkeypatch, answers):
    calls = []

    async def fake(http, **params):
        calls.append(params)
        return answers.pop(0)

    monkeypatch.setattr(npc_images, "_wiki_query", fake)
    return calls


class TestResolve:
    def test_page_image_wins(self, monkeypatch):
        _fake_wiki(monkeypatch, [_page("The Fractured Archive", "The_Fractured_Archive_logo.png")])
        url = asyncio.run(npc_images.resolve_wiki_image("Fractured Archive", None))
        assert url == "https://wiki/The_Fractured_Archive_logo.png"

    def test_holiday_picture_is_skipped_for_the_plain_file(self, monkeypatch):
        _fake_wiki(monkeypatch, [_page("Bork", "Bork_(Christmas).png"), _file(1186)])
        assert asyncio.run(npc_images.resolve_wiki_image("Bork", None)) == "https://wiki/file1186"

    def test_item_icon_is_not_art(self, monkeypatch):
        # The page has no picture and the same-named file is a 28px item icon.
        answers = [_page("Manta ray"), _file(28)]
        for _ in npc_images.wiki_title_candidates("Manta ray")[1:]:
            answers.append(_page("x", missing=True))
        _fake_wiki(monkeypatch, answers)
        assert asyncio.run(npc_images.resolve_wiki_image("Manta ray", None)) is None

    def test_missing_pages_try_the_next_title(self, monkeypatch):
        _fake_wiki(monkeypatch, [_page("Leviathan", missing=True), _page("The Leviathan", "The_Leviathan.png")])
        assert asyncio.run(npc_images.resolve_wiki_image("Leviathan", None)) == "https://wiki/The_Leviathan.png"


class TestEnsure:
    def test_variant_borrows_sibling_without_asking_the_wiki(self, monkeypatch, _img_dir):
        _touch(_img_dir, 12223)
        monkeypatch.setattr(npc_images, "fallback_npc_id", lambda s, i, n: 12223)

        async def no_wiki(*a, **k):
            raise AssertionError("wiki asked for a variant with sibling art")

        monkeypatch.setattr(npc_images, "fetch_npc_image", no_wiki)
        assert asyncio.run(npc_images.ensure_npc_image(13976, "Vardorvis (Awakened)", session=object()))
        assert (_img_dir / "13976.png").read_bytes() == b"png"

    def test_wiki_outage_never_pins_a_stand_in(self, monkeypatch, _img_dir):
        _touch(_img_dir, 1)

        async def outage(*a, **k):
            return None

        monkeypatch.setattr(npc_images, "fetch_npc_image", outage)
        monkeypatch.setattr(npc_images, "fallback_npc_id", lambda s, i, n: 1)
        assert not asyncio.run(npc_images.ensure_npc_image(2, "Mummy", session=object()))
        assert not (_img_dir / "2.png").exists()

    def test_no_wiki_art_uses_a_sibling(self, monkeypatch, _img_dir):
        _touch(_img_dir, 1)

        async def none(*a, **k):
            return False

        monkeypatch.setattr(npc_images, "fetch_npc_image", none)
        monkeypatch.setattr(npc_images, "fallback_npc_id", lambda s, i, n: 1)
        assert asyncio.run(npc_images.ensure_npc_image(2, "Mummy", session=object()))
        assert (_img_dir / "2.png").exists()

    def test_wiki_error_backs_off(self, monkeypatch):
        async def boom(name, http):
            raise npc_images._WikiUnavailable("429")

        monkeypatch.setattr(npc_images, "resolve_wiki_image", boom)

        class _Http:
            async def close(self):
                pass

        assert asyncio.run(npc_images.fetch_npc_image(5, "Corpse", _Http())) is None
        assert npc_images._negatively_cached(5)


class TestArtUrl:
    def test_recent_art_is_versioned(self, _img_dir):
        import os

        _touch(_img_dir, 900006)
        os.utime(_img_dir / "900006.png", (npc_images._VERSIONED_SINCE + 5,) * 2)
        assert npc_images.npc_art_url(900006).endswith(f"/900006.png?v={npc_images._VERSIONED_SINCE + 5}")

    def test_old_art_keeps_its_bare_link(self, _img_dir):
        import os

        _touch(_img_dir, 13695)
        os.utime(_img_dir / "13695.png", (npc_images._VERSIONED_SINCE - 86400,) * 2)
        assert npc_images.npc_art_url(13695) == "https://www.droptracker.io/img/npcdb/13695.png"

    def test_missing_art_is_bare(self):
        assert npc_images.npc_art_url(1).endswith("/1.png")
