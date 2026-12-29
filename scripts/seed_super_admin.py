"""CLI bootstrap script to create or promote a TravelExpense super_admin user.

Usage:
    python scripts/seed_super_admin.py --email admin@example.com --name "Platform Admin" --password "strong-password-here"
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select

from backend.core.security import hash_password
from backend.database import SessionLocal
from backend.models import User


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or promote a TravelExpense super_admin user.")
    parser.add_argument("--email", required=True, help="Email address of the super admin user")
    parser.add_argument("--name", default="Super Admin", help="Display name (used when creating a new user)")
    parser.add_argument("--password", default=None, help="Password (required when creating a new user)")
    parser.add_argument("--currency", default="INR", help="Home currency ISO code (default: INR)")
    args = parser.parse_args()

    email = args.email.strip().lower()
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if user is None:
            if not args.password or len(args.password) < 8:
                raise SystemExit("ERROR: --password (min 8 chars) is required when creating a new user.")
            user = User(
                email=email,
                full_name=args.name.strip() or "Super Admin",
                home_currency=args.currency.strip().upper()[:3] or "INR",
                password_hash=hash_password(args.password),
                role="super_admin",
                is_active=True,
            )
            db.add(user)
            db.commit()
            print(f"Created super_admin user #{user.id}: {user.email}")
        else:
            user.role = "super_admin"
            user.is_active = True
            if args.password:
                if len(args.password) < 8:
                    raise SystemExit("ERROR: --password must be at least 8 characters.")
                user.password_hash = hash_password(args.password)
            db.commit()
            print(f"Promoted existing user #{user.id} ({user.email}) to super_admin")


if __name__ == "__main__":
    main()
