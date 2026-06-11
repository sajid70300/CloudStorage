#!/usr/bin/env python
"""
create_admin.py
────────────────
One-time script to create the first admin account.
Run once on the server after initial deployment.

Usage:
    python create_admin.py --username admin --password YourStrongPass123!
"""
from __future__ import annotations

import argparse
import asyncio
import sys


async def main(username: str, password: str) -> None:
    if len(password) < 12:
        print("ERROR: Admin password must be at least 12 characters.")
        sys.exit(1)

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy import select
    from app.config import settings
    from app.auth import hash_password
    from app.models import Admin

    engine  = create_async_engine(settings.DATABASE_URL, echo=False)
    Session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with Session() as db:
        existing = await db.scalar(select(Admin).where(Admin.username == username))
        if existing:
            print(f"ERROR: Admin '{username}' already exists.")
            await engine.dispose()
            sys.exit(1)

        admin = Admin(username=username, hashed_password=hash_password(password))
        db.add(admin)
        await db.commit()
        print(f"✅  Admin created — username: {admin.username}  id: {admin.id}")

    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create admin account")
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", required=True)
    args = parser.parse_args()
    asyncio.run(main(args.username, args.password))
