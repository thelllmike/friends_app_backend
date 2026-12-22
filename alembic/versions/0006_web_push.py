"""Browsers can get notifications (web push subscriptions in push_tokens).

Revision ID: 0006
Revises: 0005
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0006'
down_revision: Union[str, None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("push_tokens", sa.Column("web_sub", sa.JSON()))


def downgrade() -> None:
    op.execute("DELETE FROM push_tokens WHERE platform = 'web'")
    op.drop_column("push_tokens", "web_sub")
