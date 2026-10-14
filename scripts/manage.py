#!/usr/bin/env python3
"""Local operator bootstrap/recovery; platform admin never grants transcript ACL."""
import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "apps/api"), str(ROOT / "packages/contracts")]
from dungeonbot import models as m  # noqa: E402
from dungeonbot.config import Settings  # noqa: E402
from dungeonbot.db import Database  # noqa: E402
from sqlalchemy import select  # noqa: E402


async def manage(args):
    db = Database(Settings())
    try:
        async with db.sessions() as session:
            user = await session.scalar(select(m.User).where(m.User.email == args.email.casefold()))
            if not user or not user.is_active:
                raise ValueError("Active registered user not found")
            if args.action == "lookup-user":
                print(json.dumps({"user_id": user.id, "is_admin": user.is_admin}))
                return
            if args.action == "grant-admin":
                user.is_admin = True
            else:
                campaign = await session.get(m.Campaign, str(args.campaign_id))
                if not campaign:
                    raise ValueError("Campaign not found")
                prior = await session.scalar(select(m.CampaignMembership).where(m.CampaignMembership.campaign_id == campaign.id, m.CampaignMembership.role == "owner"))
                if prior:
                    prior.role = "co_gm"
                member = await session.scalar(select(m.CampaignMembership).where(m.CampaignMembership.campaign_id == campaign.id, m.CampaignMembership.user_id == user.id))
                if not member:
                    member = m.CampaignMembership(campaign_id=campaign.id, user_id=user.id)
                    session.add(member)
                member.role = "owner"
                campaign.owner_user_id = user.id
            await session.commit()
            print(json.dumps({"updated": args.action, "user_id": user.id}))
    finally:
        await db.engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ["lookup-user", "grant-admin", "recover-campaign-owner"]:
        command = sub.add_parser(name)
        command.add_argument("--email", required=True)
        if name == "recover-campaign-owner":
            command.add_argument("--campaign-id", type=UUID, required=True)
    try:
        asyncio.run(manage(parser.parse_args()))
    except Exception as error:
        print(f"Operator operation failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
