"""Bring the event help pages in line with the new Skill/Boss of the Week setup
(suggestion #312). Run it once, right after the website release.

The docs CMS (``/admin/docs``) is the source of truth, so a page is only changed
while it still reads the way it did when this was written: the race page as a
whole, the general page passage by passage. Anything edited since is reported
and left alone.

    venv/bin/python -m scripts.update_race_docs            # dry run
    venv/bin/python -m scripts.update_race_docs --apply
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RACE_SLUG = "events-competitions"
#: sha256 of the race page this replaces (2026-12-30).
RACE_BEFORE = "9a9858190352fca06655ef3816ae41cf4ee6e415bcab0a593a073df66e9584e9"

RACE_BODY = """\
# Skill and Boss of the Week

A straight race: the most XP in one skill (**Skill of the Week**) or the most kills at a boss or group of bosses (**Boss of the Week**) between the start and end time. Despite the name, it can run for any length of time.

## For players

Your XP or kills are picked up by the RuneLite plugin as you play, so the standings move between hiscores updates. Clan members who don't use the plugin still count through Wise Old Man.

Depending on the setup, you are entered automatically as a clan member or you press **Join** on the event page. Bonus points (below) need the plugin, since they come from your drops, pets and kill times.

## Setting one up

Create an event from your group's **Events** tab and choose Skill of the Week or Boss of the Week. The guide has a **Competition** step instead of Tasks. See [Running an event](/docs/events-create) for the steps they share.

- **What it tracks**: one skill, or up to 10 bosses. Kills at any of them count.
- **Banner**: upload one, press **Make a banner** for one with the boss or skill on it, or keep your clan's own picture and have the boss put on it each time.
- **When it runs**: the end date fills in a week after the start. **+1 week** moves it a week later.
- **Who takes part**: your whole clan automatically, or only players who sign up.
- **Individual or teams**: a team race splits your clan into teams. Team score is the members' total, or their average if team sizes differ.
- **Where it runs**: on The DropTracker only, or mirrored with a Wise Old Man competition. You can link an existing one or have one created, and the dates stay in sync.

The competition settings lock when the race starts. Races are for one clan only; clan vs clan isn't available for this format.

## Ranking and bonus points

Rank by the **amount gained**, with bonus points shown alongside. Or rank by **points**: gained XP or kills are turned into points (for example, 1 point per 10,000 XP) and bonuses are added to the same total.

For a boss race, **Use suggested bonuses** is the quickest start. It adds the boss's uniques, its pet and a kill time, with more points for rarer drops. Change or remove anything you like.

You can add up to 12 bonuses yourself:

- **Drops** from the boss, each with its own points. Pay for every drop, only for different items, for a full set, or for a number of drops from a list. An example under the form shows how it adds up.
- A **pet** from the skill or boss.
- A **kill under a time**. Pick one of the game's own Combat Achievement times or type your own. Only bosses that send kill times offer this.
- **Clanmates** or **learners** in the kill, for bosses that can be fought in a group.
- **Milestones**, **loot value** and **combat achievements**.

Each bonus has a limit per player, or **No limit** to pay every time.

## Lightning rounds

A lightning round makes everything count more for a while, for example double points on Saturday evening. Give it a name, a time and a multiplier. The race's own rules stay the same, bonuses included. A planned round stays hidden until it starts, then it is announced on Discord and in game.

## Prizes

Turn on the prize pot in the **Rules & prizes** step. You can set a buy-in and put in a **starting prize**, also straight from your clan bank. With **Count buy-ins in the clan bank** on, paid buy-ins show in the bank's balance until you record the prizes as paid.

To reward players with points instead, set up [Clan points](/docs/events-create#clan-points) for placement.

## Discord

A race posts its start (with the rules and prize pot), live standings that update themselves, new leaders, and the results. Everything else is off until you turn it on.

## Results

Standings update live on the event page, in the Discord Activity, and in the live standings message on Discord. The **Breakdown** view splits the score into kills per boss and points per bonus, and you can export it as a spreadsheet. When the race ends, final standings are posted and frozen.
"""

CREATE_SLUG = "events-create"
#: (what it says now, what it should say)
CREATE_EDITS = (
    ("Name the event, add a description, and pick a format:",
     "Name the event, add a description and a banner, and pick a format. Descriptions can use your "
     "server's own emojis. The banner shows on the event page, on the Discord event and on the start post."),
    ("You can also have the bot create a matching **Discord scheduled event**.",
     "The bot can add a matching **Discord event** to your server: shortly before the start (you choose "
     "how long before), right away, or not at all."),
    ("(such as any 4 of 8 hilts)", "(such as any 3 of the 6 Barrows weapons)"),
    ("and optionally let team leaders mark their own team. Payouts are still traded in-game.",
     "and optionally let team leaders mark their own team. Payouts are still traded in-game.\n\n"
     "If you keep a clan bank, you can add GP from it to the pot, and count buy-ins in "
     "its balance until the prizes are paid."),
)


def edit_create(body: str) -> tuple:
    """``(new body, passages that no longer match)``. Safe to run twice."""
    missing = []
    for old, new in CREATE_EDITS:
        if new in body:
            continue
        if body.count(old) == 1:
            body = body.replace(old, new)
        else:
            missing.append(old)
    return body, missing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true")
    apply = parser.parse_args().apply

    from db.models import DocsPage, session

    pages = {p.slug: p for p in session.query(DocsPage)
             .filter(DocsPage.slug.in_((RACE_SLUG, CREATE_SLUG))).all()}
    problems = 0

    race = pages.get(RACE_SLUG)
    if race is None:
        print(f"{RACE_SLUG}: no such page"); problems += 1
    elif race.body_md == RACE_BODY:
        print(f"{RACE_SLUG}: already up to date")
    elif hashlib.sha256(race.body_md.encode()).hexdigest() != RACE_BEFORE:
        print(f"{RACE_SLUG}: edited since this was written, left alone"); problems += 1
    else:
        print(f"{RACE_SLUG}: rewrite, {len(race.body_md)} -> {len(RACE_BODY)} characters")
        race.body_md = RACE_BODY

    create = pages.get(CREATE_SLUG)
    if create is None:
        print(f"{CREATE_SLUG}: no such page"); problems += 1
    else:
        body, missing = edit_create(create.body_md)
        print(f"{CREATE_SLUG}: " + ("change" if body != create.body_md else "nothing to change"))
        for old in missing:
            print(f"  not found, left alone: {old[:70]}"); problems += 1
        create.body_md = body

    if apply:
        session.commit()
        print("saved")
    else:
        session.rollback()
        print("dry run: nothing saved (--apply to save)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
