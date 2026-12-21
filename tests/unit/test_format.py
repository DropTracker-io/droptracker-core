"""
Unit tests for utils/format.py — pure utility functions with no external deps.
"""

import pytest
from utils.format import (
    convert_from_ms,
    convert_to_ms,
    fill_url_template,
    format_number,
    get_current_partition,
    get_extension_from_content_type,
    normalize_player_display_equivalence,
    normalize_claim_rsn_input,
    replace_placeholders,
    replace_placeholders_in_text,
    strip_title_markdown,
    tidy_title,
)


# ── format_number ─────────────────────────────────────────────────────────────

class TestFormatNumber:
    def test_billions(self):
        assert format_number(1_500_000_000) == "1.500B"

    def test_billions_exact(self):
        assert format_number(1_000_000_000) == "1.000B"

    def test_millions(self):
        assert format_number(2_500_000) == "2.50M"

    def test_millions_exact(self):
        assert format_number(1_000_000) == "1.00M"

    def test_thousands(self):
        assert format_number(15_000) == "15.00K"

    def test_thousands_exact(self):
        assert format_number(1_000) == "1.00K"

    def test_small_number(self):
        assert format_number(500) == "500"

    def test_single_digit(self):
        assert format_number(7) == "7"

    def test_zero(self):
        assert format_number(0) == "0"

    def test_none(self):
        assert format_number(None) == "0"

    def test_bytes_input(self):
        # format_number decodes bytes before processing
        assert format_number(b"2500000") == "2.50M"

    def test_float_string(self):
        # Accepts numeric strings via float() → int() conversion
        assert format_number(1000000.0) == "1.00M"


# ── convert_to_ms / convert_from_ms ──────────────────────────────────────────

class TestConvertToMs:
    def test_minutes_seconds_with_ticks(self):
        # 1:33.00 → 93 seconds + 0 ticks → 93000 ms
        assert convert_to_ms("1:33.00") == 93000

    def test_sub_minute_with_ticks(self):
        # 0:50.40 → 50 seconds + 40 ticks (400 ms) → 50400 ms
        assert convert_to_ms("0:50.40") == 50400

    def test_no_ticks(self):
        # 2:00 (no decimal) → 120 seconds → 120000 ms
        assert convert_to_ms("2:00") == 120000

    def test_hours_minutes_seconds(self):
        # 1:02:30.00 → 3750 seconds → 3750000 ms
        assert convert_to_ms("1:02:30.00") == 3750000

    def test_two_digit_minutes(self):
        # 10:00.00 → 600 seconds → 600000 ms
        assert convert_to_ms("10:00.00") == 600000

    def test_returns_none_for_invalid(self):
        # No colons → neither branch matches
        assert convert_to_ms("invalid") is None


class TestConvertFromMs:
    def test_minutes_seconds(self):
        # 93000 ms → 1:33.0
        assert convert_from_ms(93000) == "1:33.0"

    def test_hours_minutes_seconds(self):
        # 3750000 ms → 1:02:30.0
        assert convert_from_ms(3750000) == "1:02:30.0"

    def test_sub_minute(self):
        # 45200 ms → 0:45.2
        assert convert_from_ms(45200) == "0:45.2"

    def test_zero(self):
        assert convert_from_ms(0) == "0:00.0"

    def test_roundtrip_note(self):
        # convert_to_ms parses RuneLite's hundredths-of-a-second ticks (e.g. "1:23.40")
        # convert_from_ms formats as tenths-of-a-second (e.g. "1:23.4")
        # Both represent the same duration; verify the ms value is stable.
        ms_in = convert_to_ms("1:23.40")   # 83400 ms
        display = convert_from_ms(ms_in)     # "1:23.4"
        assert display == "1:23.4"
        # The displayed tenths value (4) × 100ms == original fractional part (400ms)
        ticks_tenths = int(display.split(".")[-1])
        assert ticks_tenths * 100 == ms_in % 1000


# ── normalize_player_display_equivalence ──────────────────────────────────────

class TestNormalizePlayerDisplayEquivalence:
    def test_already_lowercase(self):
        assert normalize_player_display_equivalence("player name") == "player name"

    def test_uppercase(self):
        assert normalize_player_display_equivalence("Player Name") == "player name"

    def test_underscores_to_spaces(self):
        assert normalize_player_display_equivalence("player_name") == "player name"

    def test_hyphens_to_spaces(self):
        assert normalize_player_display_equivalence("player-name") == "player name"

    def test_mixed_separators(self):
        assert normalize_player_display_equivalence("My_Cool-Player") == "my cool player"

    def test_extra_whitespace_collapsed(self):
        assert normalize_player_display_equivalence("player  name") == "player name"

    def test_none_returns_empty_string(self):
        assert normalize_player_display_equivalence(None) == ""

    def test_equivalence_between_underscore_and_space(self):
        # The core OSRS display rule: "zezima" == "ze_zima" (spaces ~ underscores)
        a = normalize_player_display_equivalence("ze zima")
        b = normalize_player_display_equivalence("ze_zima")
        assert a == b


# ── normalize_claim_rsn_input ─────────────────────────────────────────────────

class TestNormalizeClaimRsnInput:
    def test_strips_whitespace(self):
        assert normalize_claim_rsn_input("  Zezima  ") == "Zezima"

    def test_collapses_internal_spaces(self):
        assert normalize_claim_rsn_input("Player  Name") == "Player Name"

    def test_none_returns_empty(self):
        assert normalize_claim_rsn_input(None) == ""

    def test_empty_string(self):
        assert normalize_claim_rsn_input("") == ""

    def test_preserves_case(self):
        # normalize_claim_rsn_input does NOT lowercase (it's for lookup normalization)
        assert normalize_claim_rsn_input("Zezima") == "Zezima"


# ── get_extension_from_content_type ──────────────────────────────────────────

class TestGetExtensionFromContentType:
    def test_png(self):
        assert get_extension_from_content_type("image/png") == "png"

    def test_jpeg(self):
        assert get_extension_from_content_type("image/jpeg") == "jpg"

    def test_jpg_alias(self):
        assert get_extension_from_content_type("image/jpg") == "jpg"

    def test_gif(self):
        assert get_extension_from_content_type("image/gif") == "gif"

    def test_webp(self):
        assert get_extension_from_content_type("image/webp") == "webp"

    def test_uppercase(self):
        assert get_extension_from_content_type("image/PNG") == "png"

    def test_none_defaults_to_jpg(self):
        assert get_extension_from_content_type(None) == "jpg"

    def test_no_slash_defaults_to_jpg(self):
        assert get_extension_from_content_type("png") == "jpg"

    def test_with_charset_param(self):
        # Parameters after semicolon should be ignored
        result = get_extension_from_content_type("image/jpeg; charset=utf-8")
        assert result == "jpg"


# ── get_current_partition ─────────────────────────────────────────────────────

class TestGetCurrentPartition:
    def test_returns_int(self):
        partition = get_current_partition()
        assert isinstance(partition, int)

    def test_six_digit_yyyymm_format(self):
        partition = get_current_partition()
        # Should be between 202001 and 209912 for any foreseeable date
        assert 202001 <= partition <= 209912

    def test_month_in_valid_range(self):
        partition = get_current_partition()
        month = partition % 100
        assert 1 <= month <= 12


# ── replace_placeholders_in_text ─────────────────────────────────────────────

class TestReplacePlaceholdersInText:
    def test_single_placeholder(self):
        result = replace_placeholders_in_text(
            "Hello, {player_name}!",
            {"{player_name}": "Alice"},
        )
        assert result == "Hello, Alice!"

    def test_multiple_placeholders(self):
        result = replace_placeholders_in_text(
            "{player_name} received {item_name} worth {value}",
            {"{player_name}": "Bob", "{item_name}": "Dragon claws", "{value}": "1.50M"},
        )
        assert result == "Bob received Dragon claws worth 1.50M"

    def test_no_placeholders(self):
        text = "No placeholders here"
        result = replace_placeholders_in_text(text, {"{player_name}": "Alice"})
        assert result == "No placeholders here"

    def test_empty_value_replaces_with_empty_string(self):
        result = replace_placeholders_in_text(
            "Hello {player_name}",
            {"{player_name}": ""},
        )
        assert result == "Hello "

    def test_numeric_value_becomes_string(self):
        result = replace_placeholders_in_text(
            "Value: {value}",
            {"{value}": 2500000},
        )
        assert result == "Value: 2500000"

    def test_empty_text(self):
        result = replace_placeholders_in_text("", {"{player_name}": "Alice"})
        assert result == ""

    def test_code_formatted_stack_is_not_wrapped_twice(self):
        # The stock drop embed wraps {item_value}, which the sender already
        # formats as inline code. Nested, Discord showed stray backticks.
        result = replace_placeholders_in_text(
            "G/E Value: `{item_value}`",
            {"{item_value}": "`163.48K` (670 x `238`)"},
        )
        assert result == "G/E Value: `163.48K` (670 x `238`)"

    def test_code_formatted_single_value_keeps_one_pair(self):
        result = replace_placeholders_in_text(
            "G/E Value: `{item_value}`", {"{item_value}": "`38.15K`"}
        )
        assert result == "G/E Value: `38.15K`"

    def test_plain_value_keeps_the_template_backticks(self):
        result = replace_placeholders_in_text(
            "Received at `{killcount}`", {"{killcount}": "412"}
        )
        assert result == "Received at `412`"

    def test_code_formatted_value_used_bare_is_unchanged(self):
        result = replace_placeholders_in_text(
            "Group Rank: {group_rank}", {"{group_rank}": "`1`/`2`"}
        )
        assert result == "Group Rank: `1`/`2`"


# ── strip_title_markdown ──────────────────────────────────────────────────────

class TestStripTitleMarkdown:
    """Discord renders embed titles as plain text, so the sender flattens them."""

    def test_masked_link_becomes_its_label(self):
        assert (
            strip_title_markdown("[Beast Owned](https://www.droptracker.io/players/1)")
            == "Beast Owned"
        )

    def test_player_link_inside_a_sentence(self):
        assert (
            strip_title_markdown("[Ron](https://www.droptracker.io/players/1) Planked!")
            == "Ron Planked!"
        )

    def test_bold(self):
        assert strip_title_markdown("**Levels achieved:** {skills_text}") == (
            "Levels achieved: {skills_text}"
        )

    def test_code_ticks(self):
        assert strip_title_markdown("New `Zulrah` Personal Best") == "New Zulrah Personal Best"

    def test_italic_and_strikethrough(self):
        assert strip_title_markdown("*a* ~~b~~ ___c___") == "a b c"

    def test_lone_underscore_in_a_name_survives(self):
        # OSRS display names carry underscores (the plugin submits `Beast_Owned`).
        assert strip_title_markdown("Beast_Owned Planked!") == "Beast_Owned Planked!"

    def test_plain_text_untouched(self):
        assert strip_title_markdown(":tada: Zulrah :tada:") == ":tada: Zulrah :tada:"

    def test_empty_and_none(self):
        assert strip_title_markdown("") == ""
        assert strip_title_markdown(None) is None


# ── replace_placeholders (title + url) ────────────────────────────────────────

class _StubEmbed:
    """conftest stubs `interactions`, so a real Embed here is a MagicMock whose
    attribute writes never stick. replace_placeholders only touches these."""

    def __init__(self, title=None, url=None, description=None):
        self.title = title
        self.url = url
        self.description = description
        self.footer = None
        self.fields = []
        self.thumbnail = None
        self.image = None


def _embed(title, url=None):
    return _StubEmbed(title=title, url=url)


class TestReplacePlaceholdersTitle:
    def test_player_name_in_title_is_flattened(self):
        """The reported bug: {player_name} resolves to a markdown link."""
        embed = _embed("{player_name} Planked!")
        out = replace_placeholders(
            embed, {"{player_name}": "[Ron](https://www.droptracker.io/players/1)"}
        )
        assert out.title == "Ron Planked!"
        assert out.url is None

    def test_npc_name_token_still_auto_links_the_wiki(self):
        embed = _embed(":tada: {npc_name} :tada:")
        out = replace_placeholders(embed, {"{npc_name}": "Theatre of Blood"})
        assert out.title == ":tada: Theatre of Blood :tada:"
        assert out.url == "https://oldschool.runescape.wiki/w/Theatre_of_Blood"

    def test_item_name_token_still_auto_links_the_wiki(self):
        embed = _embed("{item_name}")
        out = replace_placeholders(embed, {"{item_name}": "Abyssal whip"})
        assert out.url == "https://oldschool.runescape.wiki/w/Abyssal_whip"

    def test_item_emoji_leads_the_title_and_keeps_the_wiki_link(self):
        # The shipped default template. `title_has_item` is evaluated on the
        # template, before substitution, so a token in front of {item_name}
        # must not cost the auto-link.
        embed = _embed("{item_emoji} {item_name}")
        out = replace_placeholders(
            embed,
            {"{item_emoji}": "<:item_abyssal_whip:123>", "{item_name}": "Abyssal whip"},
        )
        assert out.title == "<:item_abyssal_whip:123> Abyssal whip"
        assert out.url == "https://oldschool.runescape.wiki/w/Abyssal_whip"

    def test_item_with_no_emoji_leaves_no_leading_space(self):
        # ~28k of 29k items have no glyph, so this is the common path.
        embed = _embed("{item_emoji} {item_name}")
        out = replace_placeholders(
            embed, {"{item_emoji}": "", "{item_name}": "Bronze dagger"}
        )
        assert out.title == "Bronze dagger"
        assert out.url == "https://oldschool.runescape.wiki/w/Bronze_dagger"

    def test_emoji_name_survives_the_markdown_flattener(self):
        # `__underscored__` is a flattening pattern and every emoji name is
        # underscore-separated; a name that produced `__` would be mangled into
        # a reference Discord renders as raw text.
        embed = _embed("{item_emoji} {item_name}")
        out = replace_placeholders(
            embed,
            {"{item_emoji}": "<:item_tumeken_s_shadow_uncharged:9>",
             "{item_name}": "Tumeken's shadow (uncharged)"},
        )
        assert out.title.startswith("<:item_tumeken_s_shadow_uncharged:9> ")

    def test_custom_url_wins_over_wiki_autolink(self):
        embed = _embed("{npc_name}", url="https://www.droptracker.io/npcs/{npc_id}")
        out = replace_placeholders(embed, {"{npc_name}": "Zulrah", "{npc_id}": "2042"})
        assert out.url == "https://www.droptracker.io/npcs/2042"

    def test_custom_url_makes_a_plain_title_clickable(self):
        embed = _embed("A new drop!", url="https://www.droptracker.io/")
        out = replace_placeholders(embed, {})
        assert out.url == "https://www.droptracker.io/"

    def test_unresolved_url_placeholder_is_dropped_not_sent(self):
        # Discord rejects the whole embed on a malformed url.
        embed = _embed("A new drop!", url="https://www.droptracker.io/npcs/{npc_id}")
        out = replace_placeholders(embed, {})
        assert out.url is None

    def test_unresolved_url_placeholder_falls_back_to_the_wiki_link(self):
        embed = _embed("{item_name}", url="https://www.droptracker.io/npcs/{npc_id}")
        out = replace_placeholders(embed, {"{item_name}": "Abyssal whip"})
        assert out.url == "https://oldschool.runescape.wiki/w/Abyssal_whip"

    def test_junk_url_is_dropped(self):
        embed = _embed("A new drop!", url="{image_url}")
        out = replace_placeholders(embed, {"{image_url}": ""})
        assert out.url is None

    def test_title_without_tokens_gets_no_url(self):
        embed = _embed("New Combat Achievement")
        out = replace_placeholders(embed, {})
        assert out.url is None

    def test_multi_word_name_in_custom_url_is_encoded(self):
        # AstralStar (group 126): Discord refused every drop embed with
        # "embeds->0->url URL_TYPE_INVALID_URL" once their Title URL filled in
        # names like "Bandos chestplate", so none of their drops posted.
        embed = _embed(
            "{item_name}", url="https://oldschool.runescape.wiki/w/{item_name}"
        )
        out = replace_placeholders(embed, {"{item_name}": "Bandos chestplate"})
        assert out.url == "https://oldschool.runescape.wiki/w/Bandos%20chestplate"

    def test_player_link_in_custom_url_contributes_its_name(self):
        embed = _embed(
            "A new drop!", url="https://www.droptracker.io/players/{player_name}"
        )
        out = replace_placeholders(
            embed, {"{player_name}": "[brudda fett](https://www.droptracker.io/players/7)"}
        )
        assert out.url == "https://www.droptracker.io/players/brudda%20fett"

    def test_screenshot_url_as_the_whole_link_is_kept(self):
        url = "https://cdn.droptracker.io/dt_img/user-upload/1/drop/Yama/Oathplate_legs.jpg"
        embed = _embed("{item_name}", url="{image_url}")
        out = replace_placeholders(
            embed, {"{image_url}": url, "{item_name}": "Oathplate legs"}
        )
        assert out.url == url

    def test_url_without_a_title_is_still_resolved(self):
        embed = _embed(None, url="https://oldschool.runescape.wiki/w/{npc_name}")
        out = replace_placeholders(embed, {"{npc_name}": "General Graardor"})
        assert out.url == "https://oldschool.runescape.wiki/w/General%20Graardor"


class _StubThumbnail:
    def __init__(self, url):
        self.url = url


class TestReplacePlaceholdersThumbnail:
    def _thumb(self, url):
        embed = _embed("A new drop!")
        embed.thumbnail = _StubThumbnail(url)
        return embed

    def test_screenshot_thumbnail_is_kept(self):
        url = "https://cdn.droptracker.io/dt_img/user-upload/1/drop/Yama/x.jpg"
        out = replace_placeholders(self._thumb("{image_url}"), {"{image_url}": url})
        assert out.thumbnail.url == url

    def test_empty_screenshot_thumbnail_is_removed(self):
        out = replace_placeholders(self._thumb("{image_url}"), {"{image_url}": ""})
        assert out.thumbnail is None

    def test_name_in_thumbnail_is_encoded(self):
        out = replace_placeholders(
            self._thumb("https://oldschool.runescape.wiki/images/{item_name}.png"),
            {"{item_name}": "Masori body"},
        )
        assert out.thumbnail.url == "https://oldschool.runescape.wiki/images/Masori%20body.png"

    def test_item_icon_thumbnail_unchanged(self):
        out = replace_placeholders(
            self._thumb("https://static.runelite.net/cache/item/icon/{item_id}.png"),
            {"{item_id}": "4151"},
        )
        assert out.thumbnail.url == "https://static.runelite.net/cache/item/icon/4151.png"


class TestFillUrlTemplate:
    @pytest.mark.parametrize("value", [
        "Bandos chestplate",
        "Chest (Tombs of Amascut)",
        "Tumeken's shadow (uncharged)",
        "`1.2M` (3 x `400K`)",
        "<:item_masori_body:123>",
        "a/b?c#d&e=f 100%",
        "Æther",
    ])
    def test_any_value_yields_a_well_formed_url(self, value):
        url = fill_url_template("https://example.com/x/{v}?q={v}", {"{v}": value})
        assert url.startswith("https://example.com/x/")
        assert not any(c in url for c in " `<>{}\"|^\\")
        assert url.isascii()
        # A value can never add path or query structure of its own.
        assert url.count("/") == 4 and url.count("?") == 1

    def test_literal_space_in_template_is_escaped(self):
        assert (fill_url_template("https://example.com/my page", {})
                == "https://example.com/my%20page")

    def test_existing_escapes_are_left_alone(self):
        assert (fill_url_template("https://example.com/a%20b", {})
                == "https://example.com/a%20b")

    def test_none_value_drops_the_url(self):
        assert fill_url_template("https://example.com/{kill_count}",
                                 {"{kill_count}": None}) == ""

    def test_scheme_must_be_allowed(self):
        assert fill_url_template("javascript:alert(1)", {}) == ""
        assert fill_url_template("attachment://board.png", {}) == ""
        assert (fill_url_template("attachment://board.png", {},
                                  schemes=("http", "https", "attachment"))
                == "attachment://board.png")

    def test_url_value_mid_template_is_fully_encoded(self):
        assert (fill_url_template("https://example.com/?img={image_url}",
                                  {"{image_url}": "https://cdn.example.com/a b.png"})
                == "https://example.com/?img=https%3A%2F%2Fcdn.example.com%2Fa%20b.png")


# ── replace_placeholders (fields / {team_size}) ───────────────────────────────

class _StubField:
    def __init__(self, name, value):
        self.name = name
        self.value = value


def _embed_with_fields(*fields):
    embed = _StubEmbed(title="A new personal best!")
    embed.fields = [_StubField(name, value) for name, value in fields]
    return embed


class TestReplacePlaceholdersTeamSizeField:
    def test_missing_team_size_does_not_raise(self):
        """A template field can reference {team_size} on an embed type whose
        caller supplies none — that must not abort the whole render."""
        embed = _embed_with_fields(("Team Size", "{team_size}"))
        out = replace_placeholders(embed, {"{player_name}": "Ron"})
        # No value means no field — never the raw token.
        assert out.fields == []

    def test_two_team_size_fields_both_render_once(self):
        embed = _embed_with_fields(
            ("Team Size", "{team_size}"), ("Players", "{team_size}")
        )
        out = replace_placeholders(embed, {"{team_size}": "4"})
        assert [f.value for f in out.fields] == ["4 players", "4 players"]

    def test_solo_is_left_alone(self):
        embed = _embed_with_fields(("Team Size", "{team_size}"))
        out = replace_placeholders(embed, {"{team_size}": "Solo"})
        assert out.fields[0].value == "Solo"

    def test_callers_value_dict_is_not_mutated(self):
        embed = _embed_with_fields(("Team Size", "{team_size}"))
        value_dict = {"{team_size}": "4"}
        replace_placeholders(embed, value_dict)
        assert value_dict == {"{team_size}": "4"}


# ── tidy_title ────────────────────────────────────────────────────────────────

class TestTidyTitle:
    """An empty placeholder must not leave its space behind in the title."""

    def test_leading_space_from_an_empty_token_is_trimmed(self):
        assert tidy_title(" Bronze dagger") == "Bronze dagger"

    def test_trailing_space_is_trimmed(self):
        assert tidy_title("Bronze dagger ") == "Bronze dagger"

    def test_internal_run_collapses_to_one_space(self):
        assert tidy_title("A  B") == "A B"

    def test_an_ordinary_title_is_untouched(self):
        for title in ("Abyssal whip", ":tada: Theatre of Blood :tada:",
                      "<:item_twisted_bow:1> Twisted bow"):
            assert tidy_title(title) == title

    def test_none_becomes_empty_rather_than_raising(self):
        assert tidy_title(None) == ""


# ── derived + unresolved tokens ──────────────────────────────────────────────

from services.component_layout import NOTIFICATION_TYPES  # noqa: E402

class TestDerivedItemEmoji:
    """{item_emoji} follows from {item_name}, so replace_placeholders fills it
    for every sender. Only the new-drop sender used to, and the collection log
    sender and the Modify Entry rebuild printed "{item_emoji} Elidinis' ward"."""

    @pytest.fixture(autouse=True)
    def _glyphs(self, monkeypatch):
        import utils.game_emojis as ge
        monkeypatch.setattr(ge, "emoji_for_item",
                            lambda name, profile=None: "<:item_elidinis_ward:1>" if name == "Elidinis' ward" else None)
        monkeypatch.setattr(ge, "emoji_for_item_id",
                            lambda item_id, profile=None: "<:item_elidinis_ward:1>" if str(item_id) == "25985" else None)

    def test_filled_from_item_name_when_the_sender_omits_it(self):
        out = replace_placeholders(_embed("{item_emoji} {item_name}"), {"{item_name}": "Elidinis' ward"})
        assert out.title == "<:item_elidinis_ward:1> Elidinis' ward"

    def test_falls_back_to_item_id(self):
        out = replace_placeholders(_embed("{item_emoji} {item_name}"),
                                   {"{item_name}": "Odd spelling", "{item_id}": 25985})
        assert out.title == "<:item_elidinis_ward:1> Odd spelling"

    def test_item_outside_the_set_renders_bare(self):
        out = replace_placeholders(_embed("{item_emoji} {item_name}"), {"{item_name}": "Bronze dagger"})
        assert out.title == "Bronze dagger"

    def test_a_value_the_sender_supplied_wins(self):
        out = replace_placeholders(_embed("{item_emoji} {item_name}"),
                                   {"{item_name}": "Elidinis' ward", "{item_emoji}": ""})
        assert out.title == "Elidinis' ward"

    def test_callers_dict_is_not_mutated(self):
        values = {"{item_name}": "Elidinis' ward"}
        replace_placeholders(_embed("{item_emoji} {item_name}"), values)
        assert values == {"{item_name}": "Elidinis' ward"}

    def test_component_layouts_fill_it_too(self):
        from services.component_layout import render_layout

        layout = {"blocks": [{"type": "text", "content": "## {item_emoji} {item_name}"}]}
        payload = render_layout(layout, {"{item_name}": "Elidinis' ward"})
        text = payload["components"][0]["components"][0]["content"]
        assert text == "## <:item_elidinis_ward:1> Elidinis' ward"


class TestDerivedPetEmoji:
    """{pet_emoji} follows from {pet_name}: a pet is an item in the glyph set."""

    @pytest.fixture(autouse=True)
    def _glyphs(self, monkeypatch):
        import utils.game_emojis as ge
        monkeypatch.setattr(ge, "emoji_for_item",
                            lambda name, profile=None: "<:item_olmlet:1>" if name == "Olmlet" else None)

    def test_filled_from_pet_name(self):
        out = replace_placeholders(_embed("{pet_emoji} {pet_name}"), {"{pet_name}": "Olmlet"})
        assert out.title == "<:item_olmlet:1> Olmlet"

    def test_pet_outside_the_set_renders_bare(self):
        out = replace_placeholders(_embed("{pet_emoji} {pet_name}"), {"{pet_name}": "Pet rock"})
        assert out.title == "Pet rock"

    def test_component_layouts_fill_it_too(self):
        from services.component_layout import render_layout

        layout = {"blocks": [{"type": "text", "content": "## {pet_emoji} {pet_name}"}]}
        payload = render_layout(layout, {"{pet_name}": "Olmlet"})
        assert payload["components"][0]["components"][0]["content"] == "## <:item_olmlet:1> Olmlet"

    def test_not_derived_for_other_notification_types(self):
        from utils.game_emojis import with_derived_tokens

        assert "{pet_emoji}" not in with_derived_tokens({"{item_name}": "Olmlet"})


class TestDerivedSkillEmoji:
    """{skill_emoji} and {skills_text_emoji} follow from the level-up values
    every level sender already supplies."""

    @pytest.fixture(autouse=True)
    def _glyphs(self, monkeypatch):
        import utils.app_emojis as ae
        monkeypatch.setattr(ae, "load_map", lambda path=None: {"core": {
            "skill_slayer": "<:skill_slayer:1>", "skill_attack": "<:skill_attack:2>"}})
        monkeypatch.setattr(ae, "current_profile", lambda: "core")

    def test_filled_from_the_level_up_values(self):
        out = replace_placeholders(
            _embed("{skill_emoji} {skills_text_emoji}"),
            {"{skill_name}": "Slayer, Attack", "{skills_text}": "Slayer 99 (+1), Attack 80"},
        )
        assert out.title == "<:skill_slayer:1> <:skill_slayer:1> Slayer 99 (+1), <:skill_attack:2> Attack 80"

    def test_unseeded_skill_renders_bare(self):
        out = replace_placeholders(
            _embed("{skill_emoji} {skills_text_emoji}"),
            {"{skill_name}": "Mining", "{skills_text}": "Mining 70"},
        )
        assert out.title == "Mining 70"

    def test_other_notification_types_are_untouched(self):
        from utils.game_emojis import with_derived_tokens

        values = {"{item_name}": "Bronze dagger"}
        out = with_derived_tokens(values)
        assert "{skill_emoji}" not in out and "{skills_text_emoji}" not in out


class TestDerivedWikiLinks:
    """{item_name} is plain text; only an embed title links it (through the
    title url). Component layouts have no title url, so the linked form is
    its own token."""

    def test_item_link_in_a_component_layout(self):
        from services.component_layout import render_layout

        layout = {"blocks": [{"type": "text", "content": "## {item_link}"}]}
        payload = render_layout(layout, {"{item_name}": "Graceful hood (Hosidius)"})
        text = payload["components"][0]["components"][0]["content"]
        # The bracket is encoded, or Discord ends the link at "(Hosidius".
        assert text == ("## [Graceful hood (Hosidius)]"
                        "(https://oldschool.runescape.wiki/w/Graceful_hood_%28Hosidius%29)")

    def test_item_name_stays_plain_in_a_component_layout(self):
        from services.component_layout import render_layout

        layout = {"blocks": [{"type": "text", "content": "## {item_name}"}]}
        payload = render_layout(layout, {"{item_name}": "Twisted bow"})
        assert payload["components"][0]["components"][0]["content"] == "## Twisted bow"

    def test_links_work_in_embed_fields(self):
        embed = _embed_with_fields(("Source", "{npc_link}"))
        out = replace_placeholders(embed, {"{npc_name}": "Chambers of Xeric", "{item_name}": "Olmlet"})
        assert out.fields[0].value == "[Chambers of Xeric](https://oldschool.runescape.wiki/w/Chambers_of_Xeric)"

    def test_unknown_source_links_to_nothing(self):
        from utils.game_emojis import with_derived_tokens

        assert with_derived_tokens({"{npc_name}": "unknown"})["{npc_link}"] == ""
        assert with_derived_tokens({"{npc_name}": None})["{npc_link}"] == ""

    def test_not_derived_when_the_sender_has_no_name(self):
        from utils.game_emojis import with_derived_tokens

        out = with_derived_tokens({"{task_name}": "Perfect Zulrah"})
        assert "{item_link}" not in out and "{npc_link}" not in out


class TestUnresolvedKnownTokens:
    def test_known_token_is_blanked_not_printed(self):
        out = replace_placeholders(_embed("{npc_name} {item_name}"), {"{item_name}": "Twisted bow"})
        assert out.title == "Twisted bow"

    def test_unknown_brace_text_is_left_alone(self):
        out = replace_placeholders(_embed("{not_a_token} {item_name}"), {"{item_name}": "Twisted bow"})
        assert out.title == "{not_a_token} Twisted bow"

    def test_group_points_field_still_dropped_by_its_own_rule(self):
        embed = _embed_with_fields(("Points", "+{group_points_awarded}"), ("Item", "{item_name}"))
        out = replace_placeholders(embed, {"{item_name}": "Twisted bow"})
        assert [f.name for f in out.fields] == ["Item"]

    def test_group_points_left_for_the_finalizer_outside_fields(self):
        # _finalize_group_points_embed keys off the leftover token.
        out = replace_placeholders(_embed("{item_name} {group_points_awarded}"), {"{item_name}": "Bow"})
        assert "{group_points_awarded}" in out.title

    def test_field_whose_name_was_only_a_token_keeps_a_valid_name(self):
        embed = _embed_with_fields(("{collection_name}", "{item_name}"))
        out = replace_placeholders(embed, {"{item_name}": "Bow"})
        assert out.fields[0].name == "\u200b"
        assert out.fields[0].value == "Bow"

    @pytest.mark.parametrize("notification_type", NOTIFICATION_TYPES)
    def test_no_documented_token_survives_an_empty_value_map(self, notification_type):
        """Every token the editor offers for a type, with a sender that knows
        none of them, must not reach Discord as raw text."""
        from services.component_layout import tokens_for

        tokens = [d["token"] for d in tokens_for(notification_type)
                  if not d["token"].startswith("group_points_")]
        line = " ".join("{%s}" % t for t in tokens)
        embed = _StubEmbed(title=line, description=line)
        embed.fields = [_StubField("x", line)]
        out = replace_placeholders(embed, {})
        for text in (out.title or "", out.description or "", *(f.value for f in out.fields)):
            leaked = [t for t in tokens if "{%s}" % t in text]
            assert not leaked, f"{notification_type}: {leaked}"


# ── missing values ("None") ───────────────────────────────────────────────────

class _StubField:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class TestMissingValuesAreSkipped:
    """A sender with no data for a token (a clan-broadcast drop has no KC)
    often stringifies it to "None". The part showing it goes, not the word."""

    def test_a_field_referencing_a_none_value_is_skipped(self):
        embed = _StubEmbed(title="{item_name}")
        embed.fields = [_StubField("Kill count", "`{kill_count}`"), _StubField("Rank", "{group_rank}")]
        out = replace_placeholders(embed, {"{item_name}": "Twisted bow", "{kill_count}": "None",
                                           "{group_rank}": "`3`/`40`"})
        assert [f.name for f in out.fields] == ["Rank"]

    def test_a_real_none_object_is_skipped_too(self):
        embed = _StubEmbed(title="{item_name}")
        embed.fields = [_StubField("KC", "{kill_count}")]
        out = replace_placeholders(embed, {"{item_name}": "Twisted bow", "{kill_count}": None})
        assert out.fields == []

    def test_the_clog_description_line_without_kc_is_dropped(self):
        embed = _StubEmbed(title="{item_name}",
                           description="They currently have `{kc_received}` kc at `{npc_name}`")
        out = replace_placeholders(embed, {"{item_name}": "Tanzanite fang", "{kc_received}": None,
                                           "{npc_name}": "Zulrah"})
        assert out.description is None

    def test_only_the_line_with_the_missing_value_goes(self):
        embed = _StubEmbed(title="{item_name}", description="G/E Value: {item_value}\nKC: `{kill_count}`")
        out = replace_placeholders(embed, {"{item_name}": "Twisted bow", "{item_value}": "`1.3B`",
                                           "{kill_count}": "`None`"})
        assert out.description == "G/E Value: `1.3B`"

    def test_a_missing_value_in_the_title_is_blanked(self):
        out = replace_placeholders(_embed("{item_name} at {kill_count} KC"),
                                   {"{item_name}": "Twisted bow", "{kill_count}": "None"})
        assert "None" not in out.title

    def test_a_player_literally_named_none_still_shows(self):
        embed = _StubEmbed(title="{item_name}", description="{player_name_plain} got it")
        out = replace_placeholders(embed, {"{item_name}": "Twisted bow", "{player_name_plain}": "None"})
        assert out.description == "None got it"

    def test_text_substitution_never_prints_none(self):
        assert replace_placeholders_in_text("KC {kill_count}", {"{kill_count}": None}) == "KC "


class TestCodeFormattedValuesInsideTemplateCode:
    """{item_value} carries its own backticks ("`53.25K` (250 x `213`)").
    Inside a template's own code they go in bare (suggestion #289)."""

    STACK = "`53.25K` (250 x `213`)"

    def test_fenced_block(self):
        # Rinev's "Loot value" field.
        out = replace_placeholders_in_text("```{item_value}```", {"{item_value}": self.STACK})
        assert out == "```53.25K (250 x 213)```"

    def test_fenced_block_with_other_text(self):
        out = replace_placeholders_in_text(
            "```\nValue: {item_value}\n```", {"{item_value}": self.STACK})
        assert out == "```\nValue: 53.25K (250 x 213)\n```"

    def test_inline_span_with_other_text(self):
        out = replace_placeholders_in_text("`{item_value} gp`", {"{item_value}": self.STACK})
        assert out == "`53.25K (250 x 213) gp`"

    def test_bare_wrap_keeps_the_values_own_formatting(self):
        # The stock design: "G/E Value: `{item_value}`".
        out = replace_placeholders_in_text("G/E Value: `{item_value}`", {"{item_value}": self.STACK})
        assert out == f"G/E Value: {self.STACK}"

    def test_outside_code_is_unchanged(self):
        out = replace_placeholders_in_text("Value: {item_value}", {"{item_value}": self.STACK})
        assert out == f"Value: {self.STACK}"

    def test_mixed_in_one_text(self):
        out = replace_placeholders_in_text(
            "```{item_value}``` and `{item_value}`", {"{item_value}": "`1.2M`"})
        assert out == "```1.2M``` and `1.2M`"

    def test_plain_values_in_code_are_untouched(self):
        out = replace_placeholders_in_text(
            "```{kill_count}``` `{item_name}`", {"{kill_count}": "1455", "{item_name}": "Chaos rune"})
        assert out == "```1455``` `Chaos rune`"


class TestMultiLineValuesKeepTheTemplatesMarkdown:
    """Combined posts: markdown around {item_list} must reach every item,
    not just the first (Discord ends formatting at a line break)."""

    VALUE = "<:item_bones:1> [Bones](https://w/Bones) (`46`)\n[Raw beef](https://w/Raw_beef) (`40`)"

    def _r(self, template):
        from utils.format import replace_placeholders_in_text

        return replace_placeholders_in_text(template, {"{item_list}": self.VALUE})

    def test_quote_starts_every_line(self):
        assert self._r("> {item_list}").splitlines() == [
            "> <:item_bones:1> [Bones](https://w/Bones) (`46`)",
            "> [Raw beef](https://w/Raw_beef) (`40`)",
        ]

    def test_small_text_starts_every_line_and_later_lines_stay(self):
        lines = self._r("-# {item_list}\nAfter").splitlines()
        assert lines[0].startswith("-# ") and lines[1].startswith("-# ")
        assert lines[2] == "After"

    def test_bold_wraps_every_line(self):
        assert self._r("**{item_list}**").splitlines() == [
            "**<:item_bones:1> [Bones](https://w/Bones) (`46`)**",
            "**[Raw beef](https://w/Raw_beef) (`40`)**",
        ]

    def test_marker_and_wrapper_together(self):
        assert self._r("> **{item_list}** tail").splitlines() == [
            "> **<:item_bones:1> [Bones](https://w/Bones) (`46`)**",
            "> **[Raw beef](https://w/Raw_beef) (`40`)** tail",
        ]

    def test_inline_code_wraps_each_line_as_plain_text(self):
        assert self._r("`{item_list}`").splitlines() == ["`Bones (46)`", "`Raw beef (40)`"]

    def test_fenced_block_gets_plain_lines_and_its_own_fence_lines(self):
        assert self._r("```{item_list}```") == "```\nBones (46)\nRaw beef (40)\n```"
        assert self._r("```\n{item_list}\n```") == "```\nBones (46)\nRaw beef (40)\n```"

    def test_bare_list_is_unchanged(self):
        assert self._r("Loot:\n{item_list}") == "Loot:\n" + self.VALUE

    # Suggestion #292: markdown stacked around the list reaches every line.
    PLAIN = "Cowhide (104)\nBones (44)"

    def _p(self, template):
        from utils.format import replace_placeholders_in_text

        return replace_placeholders_in_text(template, {"{item_list}": self.PLAIN})

    def test_block_quote_then_heading_heads_every_line(self):
        assert self._p(">>> ## {item_list}").splitlines() == [">>> ## Cowhide (104)", "## Bones (44)"]

    def test_list_then_heading_repeats_both(self):
        assert self._p("- ## {item_list}").splitlines() == ["- ## Cowhide (104)", "- ## Bones (44)"]

    def test_nested_wrappers_wrap_every_line(self):
        assert self._p("## **__{item_list}__**").splitlines() == [
            "## **__Cowhide (104)__**", "## **__Bones (44)__**"]
        assert self._p("||**{item_list}**||").splitlines() == [
            "||**Cowhide (104)**||", "||**Bones (44)**||"]
        assert self._p("**`{item_list}`**").splitlines() == ["**`Cowhide (104)`**", "**`Bones (44)`**"]

    def test_fence_after_a_heading_becomes_inline_code(self):
        assert self._p("## ```{item_list}```").splitlines() == ["## `Cowhide (104)`", "## `Bones (44)`"]

    def test_block_quote_alone_is_not_repeated(self):
        assert self._p(">>> {item_list}").splitlines() == [">>> Cowhide (104)", "Bones (44)"]

    def test_single_line_values_keep_the_old_rules(self):
        from utils.format import replace_placeholders_in_text

        assert replace_placeholders_in_text(
            "G/E Value: `{item_value}`", {"{item_value}": "`1.2M`"}) == "G/E Value: `1.2M`"
        assert replace_placeholders_in_text(
            "> **{player_name}**", {"{player_name}": "Rinev"}) == "> **Rinev**"
