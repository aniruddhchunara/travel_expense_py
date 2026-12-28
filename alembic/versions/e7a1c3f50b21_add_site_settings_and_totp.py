"""add site_settings and user totp_secret

Revision ID: e7a1c3f50b21
Revises: d8f4a2b91c05
Create Date: 2026-12-28 18:28:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e7a1c3f50b21'
down_revision: Union[str, None] = 'd8f4a2b91c05'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('totp_secret', sa.String(length=64), nullable=True))
    op.create_table(
        'site_settings',
        sa.Column('key', sa.String(length=64), primary_key=True, nullable=False),
        sa.Column('value', sa.String(length=500), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('site_settings')
    op.drop_column('users', 'totp_secret')
