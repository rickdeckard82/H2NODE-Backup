"""Andamento da réplica e disco do secundário (painel do principal)

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-07 12:00:00.000000
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '0013'
down_revision: str | None = '0012'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'replica_status',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(), nullable=False),
        sa.Column('state', sa.String(length=16), nullable=False),
        sa.Column('cycle_started_at', sa.DateTime(), nullable=True),
        sa.Column('last_ok_at', sa.DateTime(), nullable=True),
        sa.Column('last_error_at', sa.DateTime(), nullable=True),
        sa.Column('last_error', sa.String(length=500), nullable=True),
        sa.Column('files_total', sa.Integer(), nullable=False),
        sa.Column('files_done', sa.Integer(), nullable=False),
        sa.Column('bytes_total', sa.BigInteger(), nullable=False),
        sa.Column('bytes_done', sa.BigInteger(), nullable=False),
        sa.Column('current_file', sa.String(length=400), nullable=True),
        sa.Column('sec_reachable', sa.Boolean(), nullable=False),
        sa.Column('sec_checked_at', sa.DateTime(), nullable=True),
        sa.Column('sec_disk_total', sa.BigInteger(), nullable=True),
        sa.Column('sec_disk_used', sa.BigInteger(), nullable=True),
        sa.Column('sec_disk_free', sa.BigInteger(), nullable=True),
        sa.Column('sec_backups_bytes', sa.BigInteger(), nullable=True),
        sa.Column('sec_last_sync_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('replica_status')
