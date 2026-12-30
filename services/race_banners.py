"""What goes on a Skill/Boss of the Week banner (suggestion #312): the words, the
pictures, and a clan's saved template. The drawing is utils/race_banner.

Works on a race's stored config, not on a request, so anything that creates
races can use it."""
from __future__ import annotations

import json
import os
from typing import Optional

TEMPLATE_KEY = "event_banner_template"
IMG_ROOT = "/store/droptracker/disc/static/assets/img"
IMG_URL = "https://www.droptracker.io/img"
#: Pictured as someone other than the name the kills are recorded under.
_PICTURED_AS = {"lunar chest": "Blood Moon"}
#: Metric icons filed under another name than the skill's.
_ICON_FILES = {"runecraft": "runecrafting"}


def race_words(config: dict) -> Optional[tuple]:
    """``(kicker, name)`` for a race config, or None before anything is picked."""
    from services.competition import boss_name

    if config.get("metric_kind") == "skill":
        skill = str(config.get("skill") or "").strip()
        return ("Skill of the Week", skill.title()) if skill else None
    # A stored name keeps its own capitals ("TzKal-Zuk"); boss_name is for the
    # ones held in lower case and those players call something else.
    npcs = [boss_name(n) if n == n.lower() or n.lower() in _PICTURED_AS else n
            for n in map(str, config.get("npcs") or ())]
    if not npcs:
        return None
    if len(npcs) > 2:
        return "Boss of the Week", f"{len(npcs)} bosses"
    return "Boss of the Week", " & ".join(npcs)


def _read(relative: str) -> Optional[bytes]:
    try:
        with open(os.path.join(IMG_ROOT, relative), "rb") as f:
            return f.read()
    except OSError:
        pass
    import urllib.request

    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"{IMG_URL}/{relative}", headers={"User-Agent": "DropTracker-banner/1.0"}), timeout=6) as r:
            return r.read(4_000_000) if r.status == 200 else None
    except Exception:
        return None


def _area(raw: Optional[bytes]) -> int:
    if not raw:
        return 0
    import io

    from PIL import Image

    try:
        box = Image.open(io.BytesIO(raw)).convert("RGBA").getchannel("A").getbbox()
    except Exception:
        return 0
    return (box[2] - box[0]) * (box[3] - box[1]) if box else 0


def race_pictures(session, config: dict) -> list:
    """The boss pictures (three at most) or the skill's icon. A boss has one id
    per form: the biggest picture among them is the fullest view."""
    if config.get("metric_kind") == "skill":
        key = str(config.get("skill") or "").strip().lower()
        icon = _read(f"metrics/{_ICON_FILES.get(key, key)}.png") if key.isalpha() else None
        return [icon] if icon else []
    from db.models import NpcList

    out = []
    for name in list(config.get("npcs") or ())[:3]:
        name = _PICTURED_AS.get(str(name).lower(), name)
        ids = [i for (i,) in session.query(NpcList.npc_id).filter(NpcList.npc_name == name)
               .order_by(NpcList.npc_id).limit(8).all()]
        best = max((_read(f"npcdb/{int(i)}.png") for i in ids), key=_area, default=None)
        if _area(best):
            out.append(best)
    return out


def fetch_background(url: str) -> Optional[bytes]:
    """A stored template's picture."""
    import urllib.request

    try:
        with urllib.request.urlopen(urllib.request.Request(
                url, headers={"User-Agent": "DropTracker-banner/1.0"}), timeout=10) as r:
            return r.read(10_000_000) if r.status == 200 else None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# A clan's own banner
# --------------------------------------------------------------------------- #
def _row(session, group_id: int):
    from db.models import GroupConfiguration

    return (session.query(GroupConfiguration)
            .filter(GroupConfiguration.group_id == group_id,
                    GroupConfiguration.config_key == TEMPLATE_KEY)
            .order_by(GroupConfiguration.id).first())


def clean_template(raw) -> Optional[dict]:
    from utils.race_banner import SIDES

    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(data, dict) or not str(data.get("url") or "").startswith("https://"):
        return None
    side = data.get("side") if data.get("side") in SIDES else "right"
    return {"url": data["url"], "side": side, "show_name": data.get("show_name") is not False}


def load_template(session, group_id) -> Optional[dict]:
    row = _row(session, int(group_id)) if group_id else None
    return clean_template(row.long_value) if row is not None else None


def save_template(session, group_id: int, template: Optional[dict]) -> None:
    """Store or (None) clear the clan's template. The caller commits."""
    from db.models import GroupConfiguration

    row = _row(session, group_id)
    value = json.dumps(template) if template else None
    if row is None:
        if value is None:
            return
        session.add(GroupConfiguration(group_id=group_id, config_key=TEMPLATE_KEY,
                                       config_value="", long_value=value))
    else:
        row.long_value = value
