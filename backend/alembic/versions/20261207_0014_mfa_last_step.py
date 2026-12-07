"""Último intervalo TOTP aceito (o mesmo código não entra duas vezes)

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-07 18:00:00.000000
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0014'
down_revision: str | None = '0013'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('app_system_user', sa.Column('mfa_last_step', sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column('app_system_user', 'mfa_last_step')
