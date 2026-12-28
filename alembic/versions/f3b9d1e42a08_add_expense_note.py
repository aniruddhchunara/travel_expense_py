"""add expense note

Revision ID: f3b9d1e42a08
Revises: e7a1c3f50b21
Create Date: 2026-12-28 19:08:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f3b9d1e42a08'
down_revision: Union[str, None] = 'e7a1c3f50b21'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('expenses', sa.Column('note', sa.String(length=240), nullable=True))


def downgrade() -> None:
    op.drop_column('expenses', 'note')
