"""New Premium prices: 1 Week $1, 1 Month $3, 1 Year $9.

These are the prices the server charges for PayPal (web) and shows as the fallback price. In the
Android/iOS apps the price shown and charged comes from Google Play / App Store, so the matching
products must also be repriced in Play Console and App Store Connect.

Revision ID: 0002
Revises: 0001
"""
from typing import Sequence, Union

from alembic import op

revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW = {"week": 100, "month": 300, "year": 900}
OLD = {"week": 499, "month": 1299, "year": 5999}


def _set(prices: dict[str, int]) -> None:
    for code, cents in prices.items():
        op.execute(f"UPDATE plans SET price_cents = {int(cents)} WHERE code = '{code}'")


def upgrade() -> None:
    _set(NEW)


def downgrade() -> None:
    _set(OLD)
