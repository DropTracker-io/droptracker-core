"""Fetch pictures of the emoji badges use, for the plugin's player card.

Swing can't draw colour emoji, so the card shows a picture of each badge's
emoji (api/routes/players.badge_icon_path). They come from Google's Noto Emoji
(SIL Open Font License) and are stored under /img/badges/emoji/, which is not
in git. Run again after giving a badge a new emoji; files already there are
left alone.

Usage:
    ./venv/bin/python -m scripts.fetch_badge_icons
"""
import os
import urllib.request

import db  # noqa: F401  (import order: utils.format needs it first)
from api.routes.helpers import IMG_ROOT
from db.models import Badge, Session

SOURCE = "https://raw.githubusercontent.com/googlefonts/noto-emoji/v2.047/png/72/emoji_u{}.png"
FOLDER = IMG_ROOT + "badges/emoji"


def main():
    os.makedirs(FOLDER, exist_ok=True)
    session = Session()
    try:
        emoji = {e for (e,) in session.query(Badge.icon_emoji).filter(Badge.icon_emoji.isnot(None)) if e}
    finally:
        session.close()
    for e in sorted(emoji):
        codes = [f"{ord(c):x}" for c in e if c != "\ufe0f"]
        path = f"{FOLDER}/{'-'.join(codes)}.png"
        if os.path.exists(path):
            continue
        try:
            with urllib.request.urlopen(SOURCE.format("_".join(codes)), timeout=20) as r:
                data = r.read()
        except OSError as exc:
            print(f"{e} {'-'.join(codes)}: {exc}")
            continue
        with open(path, "wb") as f:
            f.write(data)
        print(f"{e} {path} {len(data)} bytes")


if __name__ == "__main__":
    main()
