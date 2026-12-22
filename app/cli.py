"""Admin CLI.
  python -m app.cli create-admin <email> <password> [role]
  python -m app.cli vapid-keys      prints VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY lines for .env (web push)"""
import asyncio
import sys

from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.security import hash_password
from app.models.admin import ADMIN_ROLES, AdminUser


async def create_admin(email: str, password: str, role: str = "superadmin") -> None:
    if role not in ADMIN_ROLES:
        sys.exit(f"role must be one of {ADMIN_ROLES}")
    if len(password) < 12:
        sys.exit("password must be at least 12 characters")
    async with SessionLocal() as db:
        existing = (await db.execute(select(AdminUser).where(AdminUser.email == email.lower()))).scalar_one_or_none()
        if existing:
            existing.password_hash, existing.role, existing.active = hash_password(password), role, True
            print(f"updated admin {email} ({role})")
        else:
            db.add(AdminUser(email=email.lower(), password_hash=hash_password(password), role=role))
            print(f"created admin {email} ({role})")
        await db.commit()


def vapid_keys() -> None:
    """A new key pair for web push. Append to .env: python -m app.cli vapid-keys >> .env"""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    print("\n# Web push (notifications in browsers and the installed web app)")
    print(f"VAPID_PUBLIC_KEY={b64(public)}")
    print(f"VAPID_PRIVATE_KEY={b64(key.private_numbers().private_value.to_bytes(32, 'big'))}")


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "vapid-keys":
        vapid_keys()
    elif len(sys.argv) >= 4 and sys.argv[1] == "create-admin":
        asyncio.run(create_admin(*sys.argv[2:5]))
    else:
        sys.exit(__doc__)
