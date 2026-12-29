"""Luck Ladder scoring. A KC belongs to a player, even in a shared pool.
Input is ordered by receipt time and drop ID. A kill takes its position on
the first item, so late items from the last eligible kill still count.
"""
from collections import defaultdict
from hashlib import sha256
import json


def validate(config):
    if not isinstance(config, dict) or set(config) != {"ranking", "quota", "bosses"}:
        raise ValueError("Provide a ranking, quota and boss targets.")
    if config["ranking"] not in ("richest", "driest", "highest", "lowest") or config["quota"] not in ("shared", "player"):
        raise ValueError("Choose a valid ranking and quota.")
    bosses = config["bosses"]
    if not isinstance(bosses, list) or not bosses:
        raise ValueError("Select at least one boss.")
    seen = set()
    for b in bosses:
        if not isinstance(b, dict) or set(b) != {"id", "target"} or any(
            type(n) is not int or not 0 < n <= 2147483647 for n in b.values()
        ):
            raise ValueError("Each boss needs a positive whole KC target.")
        if b["id"] in seen:
            raise ValueError("Each boss may appear only once.")
        seen.add(b["id"])
    return seen


def token(*values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def stacks(drops):
    by_item = {}
    for d in drops:
        item = by_item.setdefault(d["item"], dict(id=d["item"], name=d["name"], quantity=0, gp=0))
        item["quantity"] += d["qty"]
        item["gp"] += d["qty"] * d["value"]
    return [
        dict(item, quantity=str(item["quantity"]), gp=str(item["gp"]))
        for item in sorted(by_item.values(), key=lambda i: (-i["gp"], i["id"]))
    ]


def score(config, roster, evidence, decisions, solo):
    teams, sources = defaultdict(list), defaultdict(list)
    queue, standings = [], []
    for pid, member in roster.items():
        teams[int(pid) if solo else member["team"]].append(int(pid))
    for drop in evidence:
        sources[drop["boss"], drop["pid"] if solo else roster[str(drop["pid"])]["team"]].append(drop)
    shared = not solo and config["quota"] == "shared"
    for key, players in teams.items():
        first = roster[str(players[0])]
        entry = dict(id=key, name=first["name" if solo else "team_name"], rank=None,
                     bosses=[], done=0, target=0, pending=0)
        all_drops = []
        results = []
        for boss in config["bosses"]:
            limit = boss["target"]
            target = limit if shared else limit * len(players)
            kills, previous = defaultdict(list), {}
            counts, values = defaultdict(int), defaultdict(int)
            included = []
            start = len(queue)
            for d in sources[boss["id"], key]:
                pid = d["pid"]
                player = roster[str(pid)]["name"]
                kc = d["kc"]
                issue = token(d) if kc is None or d["confirm"] else None
                choice = decisions.get(issue) if issue else None
                if choice == "exclude":
                    continue
                if type(choice) is int:
                    kc = choice
                fresh = (pid, kc) not in kills
                if fresh and (len(kills) >= target or (not shared and counts[pid] >= limit)):
                    continue
                if kc is None or (d["confirm"] and choice is None):
                    queue.append(dict(token=issue, player=player, boss=boss["name"],
                                      reason="missing" if kc is None else "confirm",
                                      detail=d["name"], drop_id=str(d["id"]), kc=kc))
                    continue
                if fresh:
                    counter = (pid, d.get("window"))
                    last = previous.get(counter)
                    if last is not None and last + 1 != kc:
                        gap = token("gap", pid, boss["id"], last, kc, d["id"])
                        if decisions.get(gap) != "verify":
                            queue.append(dict(token=gap, player=player, boss=boss["name"],
                                              reason="gap", detail=f"{last} → {kc}",
                                              drop_id=str(d["id"]), kc=kc))
                    previous[counter] = kc
                    counts[pid] += 1
                kills[pid, kc].append(d)
                included.append(d)
                values[pid] += d["qty"] * d["value"]
            for (pid, kc), loot in kills.items():
                results.append((sum(d["qty"] * d["value"] for d in loot), pid, kc, boss["name"], loot))
            entry["bosses"].append(dict(
                id=boss["id"], name=boss["name"], done=len(kills), target=target,
                gp=str(sum(values.values())), items=stacks(included),
                members=[] if solo else [
                    dict(id=p, name=roster[str(p)]["name"], done=counts[p], gp=str(values[p]))
                    for p in players
                ],
            ))
            entry["pending"] += len(queue) - start
            entry["done"] += len(kills)
            entry["target"] += target
            all_drops.extend(included)
        entry["items"] = stacks(all_drops)
        entry["gp"] = str(sum(int(item["gp"]) for item in entry["items"]))
        entry["score"] = entry["gp"]
        entry["highlight"] = None
        if config["ranking"] in ("highest", "lowest") and results:
            pick = max if config["ranking"] == "highest" else min
            gp, pid, kc, name, loot = pick(results, key=lambda result: result[0])
            entry["score"] = str(gp)
            entry["highlight"] = dict(player=roster[str(pid)]["name"], kc=kc,
                                      source=name, items=stacks(loot))
        entry["qualified"] = entry["target"] == entry["done"] and not entry["pending"]
        standings.append(entry)
    sign = 1 if config["ranking"] in ("driest", "lowest") else -1
    standings.sort(key=lambda r: (not r["qualified"], sign * int(r["score"]), r["id"]))
    for i, row in enumerate(standings):
        if row["qualified"]:
            row["rank"] = standings[i-1]["rank"] if i and standings[i-1]["score"] == row["score"] else i+1
    return dict(solo=solo, config=config, standings=standings), queue
