"""wider run fields, run dedupe key, user token cut-off

- runs.trigger / runs.stage: 32 -> 128 characters. They hold user names ("api:<name>", "approved by <name>"), and
  Postgres rejects longer values (SQLite never enforced the length, so only Postgres needs the change).
- runs.dedupe_key: unique, so two deliveries of the same GitHub event can never create two runs.
- users.tokens_after: JWTs issued before this time (epoch seconds) are refused; set when a user's keys are revoked.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-19 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        for col in ("trigger", "stage"):
            op.alter_column('runs', col, type_=sa.String(length=128), existing_type=sa.String(length=32),
                            existing_nullable=False)
    # A database adopted from before migrations gets its missing tables from the current models (with these
    # columns already in them), so only add what is not there yet.
    if 'dedupe_key' not in _columns('runs'):
        op.add_column('runs', sa.Column('dedupe_key', sa.String(length=128), nullable=True))
        op.create_index('ix_runs_dedupe_key', 'runs', ['dedupe_key'], unique=True)
    if 'tokens_after' not in _columns('users'):
        op.add_column('users', sa.Column('tokens_after', sa.Integer(), nullable=False, server_default='0'))


def downgrade() -> None:
    op.drop_column('users', 'tokens_after')
    op.drop_index('ix_runs_dedupe_key', table_name='runs')
    op.drop_column('runs', 'dedupe_key')
    if op.get_bind().dialect.name != "sqlite":
        for col in ("trigger", "stage"):
            op.alter_column('runs', col, type_=sa.String(length=32), existing_type=sa.String(length=128),
                            existing_nullable=False)
