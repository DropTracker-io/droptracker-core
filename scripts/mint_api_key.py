"""Mint a data-API (v2) key from the shell.

The plaintext token prints exactly once and is not recoverable — only its
SHA-256 lands in the table. Self-serve minting (supporter-gated user keys,
group-admin group keys) arrives with the web_api routes; this script is the
admin/dev path and the only mint path until then.

    ./venv/bin/python -m scripts.mint_api_key --group 2 --label "smoke test"
    ./venv/bin/python -m scripts.mint_api_key --user 1 --label "joel dev" --tier elevated
    ./venv/bin/python -m scripts.mint_api_key --global --label "partner site"
    ./venv/bin/python -m scripts.mint_api_key --revoke 3
    # a group key that may POST /v2/submissions (suggestion #198)
    ./venv/bin/python -m scripts.mint_api_key --group 7 --label "clan bot" --can-submit --preapproved
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    owner = parser.add_mutually_exclusive_group()
    owner.add_argument("--user", type=int, help="owner user_id (user key)")
    owner.add_argument("--group", type=int, help="owner group_id (group key)")
    owner.add_argument("--global", dest="is_global", action="store_true",
                       help="all-access key for a third-party integration "
                            "(every group, every player; hidden players still hidden)")
    parser.add_argument("--label", default="", help="what this key is for")
    parser.add_argument("--tier", default="standard",
                        help="tier_key (default: standard — the floor, per policy)")
    parser.add_argument("--revoke", type=int, metavar="KEY_ID",
                        help="revoke this key id instead of minting")
    parser.add_argument("--list", action="store_true", help="list keys and exit")
    parser.add_argument("--can-submit", action="store_true",
                        help="group keys only: may POST /v2/submissions")
    parser.add_argument("--preapproved", action="store_true",
                        help="with --can-submit: the group already reviews what it sends")
    parser.add_argument("--can-adjust-points", action="store_true",
                        help="group keys: may add/remove the group's clan points (ticket #591)")
    parser.add_argument("--points-access", nargs=2, metavar=("KEY_ID", "on|off"),
                        help="switch an existing group key's clan points access "
                             "(dry run unless --apply; audit-logged)")
    parser.add_argument("--apply", action="store_true",
                        help="with --points-access: write the change")
    args = parser.parse_args()

    from db.models import ApiKey, ApiKeyTier, Session
    from db import api_keys as keys

    session = Session()
    try:
        if args.list:
            for row in session.query(ApiKey).order_by(ApiKey.id).all():
                state = ("revoked" if row.revoked_at else
                         "expired" if row.expires_at and row.expires_at <= datetime.utcnow()
                         else "active")
                scope = getattr(row, "scope", None) or (
                    "user" if row.owner_user_id is not None else "group")
                owner_desc = ("GLOBAL" if scope == "global"
                              else f"user {row.owner_user_id}" if row.owner_user_id is not None
                              else f"group {row.group_id}")
                submit = ("submit+pre" if getattr(row, "submit_preapproved", False)
                          else "submit" if getattr(row, "can_submit", False) else "read")
                if getattr(row, "can_adjust_points", False):
                    submit += "+pts"
                print(f"#{row.id:<4} {state:<8} {row.tier_key:<10} {owner_desc:<12} "
                      f"{submit:<10} dtk_{row.id}_{row.token_prefix}…  {row.label}")
            return 0

        if args.points_access is not None:
            key_arg, state = args.points_access
            if state not in ("on", "off") or not key_arg.isdigit():
                parser.error("--points-access KEY_ID on|off")
            wanted = state == "on"
            row = session.query(ApiKey).filter(ApiKey.id == int(key_arg)).first()
            if row is None:
                print(f"No key #{key_arg}")
                return 1
            if (row.scope or "group") != "group" or row.group_id is None:
                print(f"Key #{row.id} is not a group key; only group keys can adjust points.")
                return 1
            if row.revoked_at is not None:
                print(f"Key #{row.id} is revoked.")
                return 1
            before = bool(row.can_adjust_points)
            print(f"Key #{row.id} (group {row.group_id}, {row.label!r}): "
                  f"points access {before} -> {wanted}")
            if before == wanted:
                print("Nothing to change.")
                return 0
            if not args.apply:
                print("Dry run. Re-run with --apply to write it.")
                return 0
            import json

            from db.models import AuditLog

            row.can_adjust_points = wanted
            session.add(AuditLog(actor_user_id=None, group_id=None,
                                 action="api_key.points_update", target=f"api_keys.{row.id}",
                                 before=json.dumps({"can_adjust_points": before}),
                                 after=json.dumps({"can_adjust_points": wanted,
                                                   "group_id": row.group_id,
                                                   "by": "scripts.mint_api_key"})))
            session.commit()
            print("Done.")
            return 0

        if args.revoke is not None:
            row = session.query(ApiKey).filter(ApiKey.id == args.revoke).first()
            if row is None:
                print(f"No key #{args.revoke}")
                return 1
            if row.revoked_at is not None:
                print(f"Key #{row.id} was already revoked at {row.revoked_at}")
                return 0
            row.revoked_at = datetime.utcnow()
            session.commit()
            print(f"Revoked key #{row.id} ({row.label!r})")
            return 0

        if not args.is_global and (args.user is None) == (args.group is None):
            parser.error("exactly one of --user / --group / --global is required")
        if (args.can_submit or args.preapproved) and args.group is None:
            parser.error("--can-submit / --preapproved need a --group key")
        if args.preapproved and not args.can_submit:
            parser.error("--preapproved needs --can-submit")
        if args.can_adjust_points and args.group is None:
            parser.error("--can-adjust-points needs a --group key")

        tier = session.query(ApiKeyTier).filter(
            ApiKeyTier.tier_key == args.tier, ApiKeyTier.enabled == True  # noqa: E712
        ).first()
        if tier is None:
            known = [t.tier_key for t in session.query(ApiKeyTier).all()]
            print(f"Unknown/disabled tier {args.tier!r}. Known: {', '.join(known)}")
            return 1

        row, token = keys.create_key(
            session,
            owner_user_id=args.user,
            group_id=args.group,
            scope="global" if args.is_global else None,
            label=args.label,
            tier_key=args.tier,
            can_submit=args.can_submit,
            submit_preapproved=args.preapproved,
            can_adjust_points=args.can_adjust_points,
        )
        session.commit()
        print(f"Key #{row.id} minted (tier {row.tier_key}, {args.label!r}).")
        if args.can_submit:
            print("  may submit" + (" (pre-approved)" if args.preapproved else
                                    " (submissions go through the group's normal review)"))
        if args.can_adjust_points:
            print("  may adjust the group's clan points")
        print("Token — shown once, store it now:")
        print(f"  {token}")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
