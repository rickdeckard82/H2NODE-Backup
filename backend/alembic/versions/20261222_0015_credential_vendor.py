"""Credenciais de acesso SSH por fabricante (MikroTik | Ubiquiti)

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-22 10:00:00.000000
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0015'
down_revision: str | None = '0014'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('device_credential', sa.Column('vendor', sa.String(length=16), server_default='mikrotik',
                                                 nullable=False))


def downgrade() -> None:
    op.drop_column('device_credential', 'vendor')
