from datetime import date as Date
from datetime import datetime, timedelta

from sqlalchemy import select

import db


def _workout_sources(data):
    return [{**data, "source": data.get("source", "fitnessbridge")}]


def _combine_workout_records(records):
    # FitnessBridge contains the user's editable session and exercise details, so
    # prefer it for the display fields while retaining each source's full payload.
    primary = next((row for row in records if row.get("source") == "fitnessbridge"), records[0])
    combined = dict(primary)
    sources = list(dict.fromkeys(row.get("source", "fitnessbridge") for row in records))
    combined["sources"] = sources
    combined["sourceRecords"] = records
    combined["activityData"] = {
        key: value
        for row in records
        for key, value in (row.get("activityData") or {}).items()
        if value is not None and value != ""
    }
    exercise_record = next(
        (row for row in records if row.get("source") == "fitnessbridge" and row.get("exercises")),
        next((row for row in records if row.get("exercises")), None),
    )
    combined["exercises"] = exercise_record.get("exercises", []) if exercise_record else []
    for field in ("startedAt", "route", "duration", "split", "workoutDay", "muscleGroups", "notes"):
        if combined.get(field) in (None, "", []):
            combined[field] = next(
                (row.get(field) for row in records if row.get(field) not in (None, "", [])),
                combined.get(field),
            )
    return combined


def _same_time(data, other):
    """Two timed records share more than half of the shorter one."""
    if not all(row.get("startedAt") and row.get("duration") for row in (data, other)):
        return False
    spans = []
    for row in (data, other):
        start = datetime.fromisoformat(row["startedAt"])
        spans.append((start, start + timedelta(minutes=row["duration"])))
    (start, end), (other_start, other_end) = spans
    return min(end, other_end) - max(start, other_start) > min(end - start, other_end - other_start) / 2


def save_workout(conn, item):
    data = item.model_dump(mode="json")
    rows = conn.execute(
        select(db.logs).where(
            db.logs.c.kind == "workouts"
        ).order_by(db.logs.c.id)
    ).all()

    # A stable source identity makes retries update the same source record.
    if item.sourceId or item.requestId:
        for row in rows:
            existing = row.data
            records = existing.get("sourceRecords") or _workout_sources(existing)
            for index, record in enumerate(records):
                if item.requestId and record.get("requestId") == item.requestId:
                    return {"id": row.id, **existing, "editable": True}
                if item.sourceId and record.get("source") == item.source and record.get("sourceId") == item.sourceId:
                    records[index] = data
                    merged = _combine_workout_records(records)
                    if existing.get("mergedWorkoutIds"):
                        merged["mergedWorkoutIds"] = existing["mergedWorkoutIds"]
                        merged["exercises"] = existing["exercises"]
                    merged_date = Date.fromisoformat(merged["date"])
                    conn.execute(
                        db.logs.update().where(db.logs.c.id == row.id).values(
                            date=merged_date, data=merged
                        )
                    )
                    conn.execute(
                        db.summaries.delete().where(
                            db.summaries.c.date.in_({row.date, merged_date})
                        )
                    )
                    return {"id": row.id, **merged, "editable": True}

    candidates = []
    for row in rows:
        if row.date != item.date:
            continue
        existing = row.data
        records = existing.get("sourceRecords") or _workout_sources(existing)
        existing_sources = {record.get("source", "fitnessbridge") for record in records}
        # A logged session and a synced one at the same time are the same workout,
        # whatever sport Zepp called it.
        logged = item.source == "fitnessbridge"
        if logged != ("fitnessbridge" in existing_sources) and _same_time(data, existing):
            candidates.append((row, records))
            continue
        if existing.get("activityType", "strength") != item.activityType:
            continue
        # Never guess across repeated sessions of the same activity. A merge is
        # possible only when the existing session came from another source.
        if item.startedAt and existing.get("startedAt"):
            delta = item.startedAt - datetime.fromisoformat(existing["startedAt"])
            if abs(delta) > timedelta(minutes=10):
                continue
        if item.source not in existing_sources:
            candidates.append((row, records))

    # A logged session matching several synced ones joins the longest.
    if len(candidates) > 1 and item.source == "fitnessbridge":
        candidates = [max(candidates, key=lambda found: found[0].data.get("duration") or 0)]

    if len(candidates) == 1:
        row, records = candidates[0]
        merged = _combine_workout_records([*records, data])
        if row.data.get("mergedWorkoutIds"):
            merged["mergedWorkoutIds"] = row.data["mergedWorkoutIds"]
            merged["exercises"] = row.data["exercises"]
        conn.execute(db.logs.update().where(db.logs.c.id == row.id).values(data=merged))
        ident = row.id
    else:
        records = [data]
        merged = _combine_workout_records(records)
        ident = conn.scalar(
            db.logs.insert()
            .values(kind="workouts", date=item.date, data=merged)
            .returning(db.logs.c.id)
        )

    conn.execute(db.summaries.delete().where(db.summaries.c.date == item.date))
    return {"id": ident, **merged, "editable": True}
