"""Push Dutch slash-command descriptions to Discord: `python -m scripts.sync_command_localizations [--apply]`.

Dry run unless --apply. Each global command's (and option's) description is
looked up by its exact English text in locales/nl.json (utils/i18n.ldesc).

Why this exists: interactions.py decides whether to re-sync a command by
comparing it with Discord's copy, and that comparison ignores
description_localizations. A new or corrected Dutch description for a command
whose English didn't change is therefore never sent on a bot restart. Run this
after changing Dutch command descriptions in locales/nl.json.
"""
import json, os, sys, time, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
from utils.i18n import lookup, DESCRIPTION_MAX
tok = os.getenv("BOT_TOKEN")
H = {"Authorization": "Bot " + tok, "User-Agent": "DiscordBot (droptracker, 1)", "Content-Type": "application/json"}
def req(method, u, body=None):
    for attempt in range(6):
        r = urllib.request.Request("https://discord.com/api/v10" + u, method=method, headers=H,
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            return json.load(urllib.request.urlopen(r))
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            wait = float(json.loads(e.read() or b"{}").get("retry_after", 10)) + 1
            print(f"  429, waiting {wait:.0f}s"); time.sleep(wait)
    raise RuntimeError("still rate limited")
def nl(desc):
    d = lookup(desc or "", "nl")
    return {"nl": d} if desc and d != desc and len(d) <= DESCRIPTION_MAX else None
def fix_options(opts):
    changed = False
    out = []
    for o in opts or []:
        o = dict(o)
        loc = nl(o.get("description"))
        if loc and o.get("description_localizations") != loc:
            o["description_localizations"] = loc; changed = True
        if o.get("options"):
            sub, c = fix_options(o["options"]); o["options"] = sub; changed |= c
        if o.get("choices"):
            ch = []
            for c_ in o["choices"]:
                c_ = dict(c_); d = lookup(c_["name"], "nl")
                if d != c_["name"] and len(d) <= 100 and c_.get("name_localizations") != {"nl": d}:
                    c_["name_localizations"] = {"nl": d}; changed = True
                ch.append(c_)
            o["choices"] = ch
        out.append(o)
    return out, changed
app = req("GET", "/oauth2/applications/@me")
cmds = req("GET", f"/applications/{app['id']}/commands?with_localizations=true")
apply = "--apply" in sys.argv
for c in cmds:
    if c.get("type") != 1:
        continue
    body = {}
    loc = nl(c.get("description"))
    if loc and c.get("description_localizations") != loc:
        body["description_localizations"] = loc
    opts, ch = fix_options(c.get("options"))
    if ch:
        body["options"] = opts
    if not body:
        continue
    print(("PATCH " if apply else "would patch ") + c["name"], json.dumps(body, ensure_ascii=False)[:160])
    if apply:
        req("PATCH", f"/applications/{app['id']}/commands/{c['id']}", body)
        time.sleep(5)
