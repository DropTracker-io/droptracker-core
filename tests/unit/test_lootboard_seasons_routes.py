"""/admin/lootboard-seasons: superadmin-only CRUD for the seasonal schedule
and the art upload.

What these pin:

* only a superadmin can list or change anything;
* windows are validated (month/day exist, 0-90 days either side) on create
  and on a partial update merged with the stored row;
* removing a season keeps its style, unless delete_style is asked for, and
  that is refused for standard styles and for styles a group has picked;
* uploaded art must have the board's shape, is resized to 1074x795, and
  lands as a style with its background and picker preview on disk.
"""
from __future__ import annotations

import io
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import web_api.routes.lootboard as lootboard_routes
import web_api.routes.lootboard_seasons as ls
from db.models.lootboard import LootboardSeason, LootboardStyle
from utils import seasonal_boards as sb

ADMIN, NOBODY = 0, 9
BASE = "/api/v1/admin/lootboard-seasons"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    engine = sa.create_engine("sqlite://", poolclass=StaticPool,
                              connect_args={"check_same_thread": False})
    LootboardStyle.__table__.create(engine)
    LootboardSeason.__table__.create(engine)
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE group_configurations "
                          "(group_id INTEGER, config_key TEXT, config_value TEXT)"))
    factory = sessionmaker(bind=engine)

    @contextmanager
    def _db_session():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    theme = tmp_path / "seasonal"
    theme.mkdir()
    previews = tmp_path / "previews"
    previews.mkdir()
    std = tmp_path / "halloween.png"
    std.write_bytes(b"png")
    xmas = theme / "christmas.png"
    xmas.write_bytes(b"png")
    for i in (6, 81):
        (previews / f"{i}.png").write_bytes(b"png")
    with factory() as s:
        s.add_all([
            LootboardStyle(id=6, name="Halloween", category="default", description="d", local_url=str(std)),
            LootboardStyle(id=81, name="Christmas", category="default", description="d", local_url=str(xmas)),
        ])
        s.commit()

    state = SimpleNamespace(factory=factory, engine=engine, user=ADMIN, audit=[],
                            theme=theme, previews=previews)
    monkeypatch.setattr(ls, "db_session", _db_session)
    monkeypatch.setattr(ls, "load_user", lambda s, uid: SimpleNamespace(
        user_id=uid, is_superadmin=uid == ADMIN))
    monkeypatch.setattr(ls, "is_superadmin", lambda u: u.is_superadmin)
    monkeypatch.setattr(ls, "current_user_id", lambda: state.user)
    monkeypatch.setattr(ls, "_audit", lambda *a, **k: state.audit.append(a[1]))
    monkeypatch.setattr(ls, "_PREVIEW_DIR", str(previews))
    monkeypatch.setattr(lootboard_routes, "_STYLE_PREVIEW_DIR", str(previews))
    monkeypatch.setattr(sb, "THEME_DIR", str(theme) + "/")
    return state


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


XMAS = {"name": "Christmas", "style_id": 81, "month": 12, "day": 25}


async def _create(client, **over):
    return await client.post(BASE, json={**XMAS, **over})


@pytest.mark.asyncio
async def test_non_superadmin_refused(env, client):
    env.user = NOBODY
    assert (await client.get(BASE)).status_code == 403
    assert (await _create(client)).status_code == 403


@pytest.mark.asyncio
async def test_create_defaults_to_six_days_and_lists(env, client):
    res = await _create(client)
    assert res.status_code == 201
    body = await res.get_json()
    (row,) = body["seasons"]
    assert (row["days_before"], row["days_after"], row["enabled"]) == (6, 6, True)
    assert row["window_start"].endswith("-12-19") and row["window_end"].endswith("-12-31")
    assert row["style_name"] == "Christmas" and row["art_ok"]
    assert {s["id"] for s in body["styles"]} == {6, 81}
    assert env.audit == ["lootboard_season.create"]


@pytest.mark.asyncio
@pytest.mark.parametrize("over", [
    {"month": 2, "day": 30}, {"days_before": 91}, {"style_id": 999}, {"name": " "},
])
async def test_create_rejects_bad_input(env, client, over):
    assert (await _create(client, **over)).status_code == 400


@pytest.mark.asyncio
async def test_update_merges_and_validates(env, client):
    sid = (await (await _create(client)).get_json())["seasons"][0]["id"]
    res = await client.put(f"{BASE}/{sid}", json={"days_before": 10, "enabled": False})
    row = (await res.get_json())["seasons"][0]
    assert (row["days_before"], row["days_after"], row["enabled"]) == (10, 6, False)
    # day 31 is invalid against the stored month (12 → fine) but not for 11.
    assert (await client.put(f"{BASE}/{sid}", json={"month": 11, "day": 31})).status_code == 400
    assert (await client.put(f"{BASE}/{sid}", json={})).status_code == 400
    assert (await client.put(f"{BASE}/999", json={"enabled": True})).status_code == 404


@pytest.mark.asyncio
async def test_remove_keeps_style_by_default(env, client):
    sid = (await (await _create(client)).get_json())["seasons"][0]["id"]
    res = await client.delete(f"{BASE}/{sid}")
    assert (await res.get_json())["seasons"] == []
    with env.factory() as s:
        assert s.get(LootboardStyle, 81) is not None


@pytest.mark.asyncio
async def test_delete_style_refused_for_standard_and_picked(env, client):
    hid = (await (await _create(client, name="Halloween", style_id=6, month=10, day=31))
           .get_json())["seasons"][0]["id"]
    assert (await client.delete(f"{BASE}/{hid}?delete_style=1")).status_code == 409

    body = await (await _create(client)).get_json()
    xid = next(s["id"] for s in body["seasons"] if s["style_id"] == 81)
    with env.engine.begin() as c:
        c.execute(sa.text("INSERT INTO group_configurations VALUES (5, 'loot_board_type', '81')"))
    assert (await client.delete(f"{BASE}/{xid}?delete_style=1")).status_code == 409
    with env.engine.begin() as c:
        c.execute(sa.text("DELETE FROM group_configurations"))

    res = await client.delete(f"{BASE}/{xid}?delete_style=1")
    assert res.status_code == 200
    with env.factory() as s:
        assert s.get(LootboardStyle, 81) is None
    assert not (env.theme / "christmas.png").exists()
    assert not (env.previews / "81.png").exists()


def _png(w, h):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


async def _upload(client, data, name="Easter"):
    from werkzeug.datastructures import FileStorage

    return await client.post(f"{BASE}/art", form={"name": name}, files={
        "file": FileStorage(io.BytesIO(data), filename="art.png", content_type="image/png")})


@pytest.mark.asyncio
async def test_upload_resizes_and_registers_style(env, client):
    res = await _upload(client, _png(1455, 1081))
    assert res.status_code == 201
    style = (await res.get_json())["style"]
    from PIL import Image

    with env.factory() as s:
        row = s.get(LootboardStyle, style["id"])
        assert row.local_url.startswith(str(env.theme))
        assert Image.open(row.local_url).size == (1074, 795)
    assert (env.previews / f"{style['id']}.png").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("w,h", [(1600, 900), (800, 592)])
async def test_upload_rejects_wrong_shape_or_too_small(env, client, w, h):
    assert (await _upload(client, _png(w, h))).status_code == 422


@pytest.mark.asyncio
async def test_upload_rejects_non_images(env, client):
    assert (await _upload(client, b"not an image")).status_code == 422
