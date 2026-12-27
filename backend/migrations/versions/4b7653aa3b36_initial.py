"""Create the FitnessBridge schema with canonical sample identities."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "4b7653aa3b36"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "goals",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "logs",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_logs_date", "logs", ["date"], unique=False)
    op.create_index("ix_logs_kind", "logs", ["kind"], unique=False)
    op.create_table(
        "samples",
        sa.Column("metric", sa.String(length=40), nullable=False),
        sa.Column("uuid", postgresql.UUID(), nullable=False),
        sa.Column("start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("stage", sa.Text(), nullable=True),
        sa.Column("workout", sa.Text(), nullable=True),
        sa.CheckConstraint('"end" >= start', name="sample_order"),
        sa.PrimaryKeyConstraint("metric", "uuid"),
    )
    op.create_index("ix_samples_end", "samples", ["end"], unique=False)
    op.create_index("ix_samples_start", "samples", ["start"], unique=False)
    op.execute("SELECT pg_advisory_xact_lock(7594044)")
    op.execute("ALTER TABLE samples ADD COLUMN aliases uuid[] NOT NULL DEFAULT '{}'")
    op.execute(
        """
        CREATE TEMP TABLE duplicate_readings ON COMMIT DROP AS
        SELECT metric, array_agg(uuid ORDER BY uuid) AS ids
        FROM samples
        GROUP BY metric, start, "end", source, unit, value, stage, workout
        HAVING count(*) > 1
        """
    )
    op.execute(
        """
        UPDATE samples s SET aliases = d.ids[2:]
        FROM duplicate_readings d
        WHERE s.metric = d.metric AND s.uuid = d.ids[1]
        """
    )
    op.execute(
        """
        DELETE FROM samples s USING (
            SELECT metric, unnest(ids[2:]) AS uuid FROM duplicate_readings
        ) d WHERE s.metric = d.metric AND s.uuid = d.uuid
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_sample_reading
        ON samples (metric, start, "end", source, unit, value, stage, workout)
        NULLS NOT DISTINCT
        """
    )
    op.execute("CREATE INDEX ix_samples_aliases ON samples USING gin (aliases)")
    op.execute(
        """
        CREATE UNIQUE INDEX uq_log_request ON logs(kind, (data->>'requestId'))
        WHERE kind IN ('nutrition','weights') AND data->>'requestId' IS NOT NULL
        """
    )
    op.create_table(
        "summaries",
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("zone", sa.Text(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("date", "zone"),
    )
    op.create_table(
        "nutrition_food",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=180), nullable=False),
        sa.Column("name", sa.String(length=240), nullable=False),
        sa.Column("brand", sa.String(length=240), nullable=True),
        sa.Column("basis", sa.String(length=24), server_default="per_100g", nullable=False),
        sa.Column("serving_g", sa.Float(), nullable=True),
        sa.Column("nutrients", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "source_id", name="nutrition_food_source_unique"),
    )
    op.create_index("ix_nutrition_food_name", "nutrition_food", ["name"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_nutrition_food_name", table_name="nutrition_food")
    op.drop_table("nutrition_food")
    op.drop_table("summaries")
    op.drop_index("uq_log_request", table_name="logs")
    op.drop_index("ix_samples_aliases", table_name="samples")
    op.drop_index("uq_sample_reading", table_name="samples")
    op.drop_index("ix_samples_start", table_name="samples")
    op.drop_index("ix_samples_end", table_name="samples")
    op.drop_table("samples")
    op.drop_index("ix_logs_kind", table_name="logs")
    op.drop_index("ix_logs_date", table_name="logs")
    op.drop_table("logs")
    op.drop_table("goals")
