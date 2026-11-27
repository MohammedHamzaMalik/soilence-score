"""seed sites and metrics

Revision ID: 0002_seed_sites_and_metrics
Revises: 0001_initial_schema
Create Date: 2026-11-27 00:00:00.000000
"""
from pathlib import Path
from alembic import op

revision = "0002_seed_sites_and_metrics"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    seed_sql = Path("seeds/seed_data.sql").read_text(encoding="utf-8")
    op.execute(seed_sql)


def downgrade() -> None:
    op.execute("DELETE FROM observations;")
    op.execute("DELETE FROM metrics;")
    op.execute("DELETE FROM sites;")