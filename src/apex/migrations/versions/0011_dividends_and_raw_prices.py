"""Dividends, splits and actually-traded prices; when each paper order was decided.

- ``bars.raw_open`` / ``raw_close`` / ``dividend`` / ``split``: for sources whose prices are
  dividend-adjusted (Tiingo), what really traded that day and any dividend or split. NULL
  for other sources and for every bar stored before this migration.
- ``paper_cash_events``: dividends paid on, and splits applied to, paper positions (part of
  the ledger that reconciliation checks).
- ``paper_orders.created_at``: wall-clock time an order was decided, so the practice record
  can flag fills a real broker could not have given (decided after the market opened).

Revision ID: 0011
Revises: 0010
"""
import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bars") as batch:
        for col in ("raw_open", "raw_close", "dividend", "split"):
            batch.add_column(sa.Column(col, sa.Float(), nullable=True))
    with op.batch_alter_table("paper_orders") as batch:
        batch.add_column(sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "paper_cash_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(),
                  sa.ForeignKey("paper_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("units", sa.Float(), nullable=False),
        sa.Column("per_share", sa.Float(), nullable=False),
        sa.Column("cash", sa.Float(), nullable=False),
        sa.Column("units_change", sa.Float(), nullable=False),
    )
    op.create_index("ix_paper_cash_events_account_id", "paper_cash_events", ["account_id"])


def downgrade() -> None:
    op.drop_index("ix_paper_cash_events_account_id", table_name="paper_cash_events")
    op.drop_table("paper_cash_events")
    with op.batch_alter_table("paper_orders") as batch:
        batch.drop_column("created_at")
    with op.batch_alter_table("bars") as batch:
        for col in ("split", "dividend", "raw_close", "raw_open"):
            batch.drop_column(col)
