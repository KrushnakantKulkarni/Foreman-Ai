"""Record an independently verified demo mailbox using the operator database configuration.

Run as a module and supply the user UUID. Verify mailbox control out of band
before entering the exact account address. The command sends no email.
"""

import argparse
import asyncio
import sys
from uuid import UUID


async def record_verification(user_id: UUID, email: str) -> bool:
    from app.core.email_delivery import verify_mailbox
    from app.db.session import AsyncSessionLocal, engine, managed_session

    try:
        async with managed_session(AsyncSessionLocal(), commit=True) as session:
            return await verify_mailbox(session, user_id, email)
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("user_id", type=UUID)
    args = parser.parse_args()
    email = input("Exact account email after independent mailbox verification: ")

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        verified = asyncio.run(record_verification(args.user_id, email))
    except Exception:
        print("Mailbox verification could not be recorded.", file=sys.stderr)
        return 1
    if not verified:
        print("No account matched the verified address.", file=sys.stderr)
        return 1
    print("Mailbox verification recorded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
