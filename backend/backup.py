"""A daily copy of what Zepp cannot give back, in a private OCI Object Storage bucket.

Off until OCI_BACKUP_BUCKET is set. The server signs in as itself and only needs to create objects, so nobody who
gets into it can read or delete older copies. The saved Zepp login is left out.

To restore, download a copy in the Oracle console and give it to a server whose database has nothing typed in yet:

    docker exec -i fitnessbridge-api-1 python backup.py restore 90 < copy.json.gz

The number is how many past days to fetch from Zepp again afterwards.
"""

import gzip
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta

import sqlalchemy as sa

import db

# Anything not listed is kept, so a new kind of entry is never forgotten.
SKIPPED = ("zepp_steps", "zepp_stress", "zepp_training_load", "zepp_status", "zepp_login", "ai_usage")
KEPT = (
    (db.logs, db.logs.c.kind.not_in(SKIPPED)),
    (db.goals, sa.true()),
    (db.nutrition_food, sa.true()),
    (db.nutrition_content, sa.true()),
    (db.samples, db.samples.c.metric.in_(["weight", "workout"])),  # Apple Health's; Zepp covers the rest
)


def make():
    """The copy as gzipped JSON, and how many rows of each table it holds."""
    with db.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        tables = {
            table.name: list(conn.scalars(sa.select(sa.func.to_jsonb(sa.literal_column(f'"{table.name}"'))).select_from(table).where(kept)))
            for table, kept in KEPT if sa.inspect(conn).has_table(table.name)  # the Indian foods were loaded by hand
        }
    text = json.dumps({"made": datetime.now(UTC).isoformat(), "tables": tables}, ensure_ascii=False)
    return gzip.compress(text.encode()), {name: len(rows) for name, rows in tables.items()}


def upload():
    """Store today's copy. Returns its row counts, or None when backups are off."""
    bucket = os.getenv("OCI_BACKUP_BUCKET")
    if not bucket:
        return None
    import oci  # slow to load, and only needed when this is on

    copy, counts = make()
    client = oci.object_storage.ObjectStorageClient(
        {}, signer=oci.auth.signers.InstancePrincipalsSecurityTokenSigner(), timeout=(10, 60),
    )
    # A new name each time: the server may not replace a copy.
    name = datetime.now(UTC).strftime("%Y-%m-%dT%H%M%SZ.json.gz")
    client.put_object(client.get_namespace().data, bucket, name, copy, content_type="application/gzip")
    return counts


def restore(copy):
    """Put a copy back, all of it or nothing. Refuses when something typed in would be lost."""
    tables = json.loads(gzip.decompress(copy))["tables"]
    counts = {}
    with db.engine.begin() as conn:
        db.lock(conn)
        typed = conn.scalar(sa.select(sa.func.count()).select_from(db.logs).where(sa.or_(
            db.logs.c.kind.in_(["nutrition", "weights", "chat", "body_scan"]),
            sa.and_(db.logs.c.kind == "workouts", sa.cast(db.logs.c.data, sa.Text).contains('"fitnessbridge"')),
        )))
        if typed or conn.scalar(sa.select(sa.func.count()).select_from(db.goals)):
            raise SystemExit("This database already has entries or goals of its own. Nothing was changed.")
        for table, kept in KEPT:
            if table.name not in tables:
                continue
            table.create(conn, checkfirst=True)
            # A new server may have fetched Zepp's workouts already; the copy has them too.
            conn.execute(table.delete().where(kept))
            # New row numbers: the old ones may be taken by Zepp's rows.
            columns = [column.name for column in table.c if not (column.name == "id" and table is not db.goals)]
            names = ", ".join(f'"{name}"' for name in columns)
            order = ' ORDER BY "id"' if "id" in table.c else ""
            counts[table.name] = conn.execute(
                sa.text(f'INSERT INTO "{table.name}" ({names}) SELECT {names} FROM jsonb_populate_recordset(NULL::"{table.name}", CAST(:rows AS jsonb)){order}'),
                {"rows": json.dumps(tables[table.name], ensure_ascii=False)},
            ).rowcount
        conn.execute(db.summaries.delete())
    return counts


if __name__ == "__main__":
    if sys.argv[1:2] != ["restore"]:
        raise SystemExit(__doc__)
    print("Restored:", restore(sys.stdin.buffer.read()))
    from zepp_sync import catch_up

    days = [date.today() - timedelta(days=back) for back in range(int((sys.argv[2:] or ["0"])[0]))]
    for at in range(0, len(days), 30):
        catch_up(days[at:at + 30])
        print(f"Zepp asked for {min(at + 30, len(days))} of {len(days)} days")
