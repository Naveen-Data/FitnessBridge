import os
from datetime import UTC, timedelta
from pathlib import Path

import sqlalchemy as sa
from dotenv import load_dotenv
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
engine = sa.create_engine(url, hide_parameters=True, pool_pre_ping=True)
metadata = sa.MetaData()
samples = sa.Table(
    "samples",
    metadata,
    sa.Column("metric", sa.String(40), primary_key=True),
    sa.Column("uuid", sa.UUID, primary_key=True),
    sa.Column("start", sa.DateTime(timezone=True), nullable=False, index=True),
    sa.Column("end", sa.DateTime(timezone=True), nullable=False, index=True),
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("unit", sa.Text, nullable=False),
    sa.Column("value", sa.Float),
    sa.Column("stage", sa.Text),
    sa.Column("workout", sa.Text),
    sa.Column("aliases", ARRAY(sa.UUID), nullable=False, server_default="{}"),
    sa.CheckConstraint('"end" >= start', name="sample_order"),
)
reading_fields = ("metric", "start", "end", "source", "unit", "value", "stage", "workout")
sa.Index("ix_samples_aliases", samples.c.aliases, postgresql_using="gin")
sa.Index(
    "uq_sample_reading", *(samples.c[key] for key in reading_fields),
    unique=True, postgresql_nulls_not_distinct=True,
)
logs = sa.Table(
    "logs",
    metadata,
    sa.Column("id", sa.BigInteger, primary_key=True),
    sa.Column("kind", sa.String(20), nullable=False, index=True),
    sa.Column("date", sa.Date, nullable=False, index=True),
    sa.Column("data", JSONB, nullable=False),
)
sa.Index(
    "uq_log_request", logs.c.kind, logs.c.data["requestId"].astext, unique=True,
    postgresql_where=sa.and_(
        logs.c.kind.in_(["nutrition", "weights"]),
        logs.c.data["requestId"].astext.is_not(None),
    ),
)
goals = sa.Table(
    "goals",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("data", JSONB, nullable=False),
)
summaries = sa.Table(
    "summaries",
    metadata,
    sa.Column("date", sa.Date, primary_key=True),
    sa.Column("zone", sa.Text, primary_key=True),
    sa.Column("data", JSONB, nullable=False),
)
nutrition_content = sa.Table(
    "indian_food_nutrition_processed",
    metadata,
    sa.Column("Dish Name", sa.String),
    sa.Column("Calories (kcal)", sa.Float),
    sa.Column("Carbohydrates (g)", sa.Float),
    sa.Column("Protein (g)", sa.Float),
    sa.Column("Fats (g)", sa.Float),
    sa.Column("Free Sugar (g)", sa.Float),
    sa.Column("Fibre (g)", sa.Float),
    sa.Column("Sodium (mg)", sa.Float),
    sa.Column("Calcium (mg)", sa.Float),
    sa.Column("Iron (mg)", sa.Float),
    sa.Column("Vitamin C (mg)", sa.Float),
    sa.Column("Folate (µg)", sa.Float),
)
nutrition_food = sa.Table(
    "nutrition_food",
    metadata,
    sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
    sa.Column("provider", sa.String(32), nullable=False),
    sa.Column("source_id", sa.String(180), nullable=False),
    sa.Column("name", sa.String(240), nullable=False),
    sa.Column("brand", sa.String(240)),
    sa.Column("basis", sa.String(24), nullable=False, server_default="per_100g"),
    sa.Column("serving_g", sa.Float),
    sa.Column("nutrients", JSONB, nullable=False),
    sa.Column("data", JSONB, nullable=False),
    sa.UniqueConstraint("provider", "source_id", name="nutrition_food_source_unique"),
)
sa.Index("ix_nutrition_food_name", nutrition_food.c.name)


def session():
    with engine.begin() as conn:
        # Serialize summary reads and invalidation for this single-user database.
        lock(conn)
        yield conn


def _reading(row):
    return tuple(row.get(key) for key in reading_fields)


def forget(conn, spans):
    """Drop the cached days that readings over these (start, end) times can count towards."""
    days = set()
    for start, end in spans:
        # A day either side of the UTC date covers every time zone; sleep from 18:00 counts to the next day.
        day = start.astimezone(UTC).date() - timedelta(days=1)
        last = end.astimezone(UTC).date() + timedelta(days=2)
        while day <= last:
            days.add(day)
            day += timedelta(days=1)
    if days:
        conn.execute(summaries.delete().where(summaries.c.date.in_(days)))


def upsert_samples(conn, rows, deleted=()):
    # The caller holds the sync lock. One reading can have multiple HealthKit IDs.
    incoming = {(row["metric"], row["uuid"]): row for row in rows}
    deleted = set(deleted)
    affected = incoming.keys() | deleted
    deleted_in_batch = deleted & incoming.keys()
    removed = len(deleted_in_batch)
    changed = []
    for key in deleted:
        incoming.pop(key, None)

    for metric in {key[0] for key in affected}:
        ids = [uid for kind, uid in affected if kind == metric]
        existing = conn.execute(sa.select(samples).where(
            samples.c.metric == metric,
            sa.or_(samples.c.uuid.in_(ids), samples.c.aliases.overlap(ids)),
        )).mappings()
        replace, replaced = [], []
        for row in existing:
            remaining = []
            for uid in [row["uuid"], *row["aliases"]]:
                key = metric, uid
                if key in deleted:
                    if key not in deleted_in_batch:
                        removed += 1
                elif key not in incoming or _reading(incoming[key]) == _reading(row):
                    incoming.pop(key, None)
                    remaining.append(uid)
            if len(remaining) == 1 + len(row["aliases"]):
                continue
            replace.append(row["uuid"])
            replaced.append(row)
            for uid in remaining:
                incoming[metric, uid] = dict(row, uuid=uid)
        if replace:
            changed += [(row["start"], row["end"]) for row in replaced]
            conn.execute(samples.delete().where(
                samples.c.metric == metric, samples.c.uuid.in_(replace)
            ))

    changed += [(row["start"], row["end"]) for row in incoming.values()]
    forget(conn, changed)

    grouped = {}
    for row in incoming.values():
        key = _reading(row)
        if key in grouped:
            grouped[key]["aliases"].append(row["uuid"])
        else:
            grouped[key] = dict(zip(reading_fields, key), uuid=row["uuid"], aliases=[])
    if grouped:
        stmt = insert(samples).values(list(grouped.values()))
        conn.execute(stmt.on_conflict_do_update(
            index_elements=[samples.c[key] for key in reading_fields],
            set_={"aliases": sa.func.array_append(samples.c.aliases, stmt.excluded.uuid)
                  .op("||")(stmt.excluded.aliases)},
        ))
    return removed


def ingest_batch(conn, batch):
    rows = {s.uuid: s.model_dump() for s in batch.samples}
    removed = upsert_samples(
        conn, rows.values(), ((batch.metric, uid) for uid in batch.deletedIds)
    )
    return {"upserted": len(rows), "deleted": removed}


def lock(conn):
    conn.execute(sa.text("SELECT pg_advisory_xact_lock(7594044)"))
