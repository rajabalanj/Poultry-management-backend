"""add performance standard source to batch

Revision ID: c2f7439ad181
Revises: 1c8f18d04116
Create Date: 2026-11-10

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c2f7439ad181'
down_revision: Union[str, None] = '1c8f18d04116'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'batch',
        sa.Column('performance_standard_source', sa.String(length=50), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('batch', 'performance_standard_source')
