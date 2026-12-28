"""add user upi_id

Revision ID: a81c4f9b2e10
Revises: d314d8d5224e
Create Date: 2026-12-26 11:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a81c4f9b2e10'
down_revision: Union[str, None] = 'd314d8d5224e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('upi_id', sa.String(length=120), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'upi_id')
