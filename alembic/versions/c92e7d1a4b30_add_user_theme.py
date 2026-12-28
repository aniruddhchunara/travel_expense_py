"""add user theme

Revision ID: c92e7d1a4b30
Revises: a81c4f9b2e10
Create Date: 2026-12-26 19:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c92e7d1a4b30'
down_revision: Union[str, None] = 'a81c4f9b2e10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'users',
        sa.Column('theme', sa.String(length=10), nullable=False, server_default='dark'),
    )


def downgrade() -> None:
    op.drop_column('users', 'theme')
