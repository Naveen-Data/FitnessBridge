from datetime import date as Date
from datetime import datetime, timedelta

from sqlalchemy import select

import db

# Added from Zepp's time series, not part of any source record.
READINGS = ("steps", "stepDistanceKm", "stepCalories", "bandAverageHeartRate", "bandMaxHeartRate")


def _keep_readings(merged, previous):
    kept = {key: value for key, value in (previous.get("activityData") or {}).items() if key in READINGS}
    merged["activityData"] = {**kept, **merged["activityData"]}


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
    # Zepp can detect one session in pieces: its calories add up.
    pieces = {row.get("sourceId"): row for row in records if row.get("source") == "zepp"}
    if len(pieces) > 1:
        counted = []
        # Two detections of the same minutes are one detection: count it once.
        for row in pieces.values():
            if not any(_same_time(row, other) for other in counted):
                counted.append(row)
        total = sum((row.get("activityData") or {}).get("calories") or 0 for row in counted)
        if total:
            combined["activityData"]["calories"] = total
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


def _shared_time(data, other):
    """How long two timed records overlap; zero or less when they do not."""
    if not all(row.get("startedAt") and row.get("duration") for row in (data, other)):
        return timedelta(0)
    spans = []
    for row in (data, other):
        start = datetime.fromisoformat(row["startedAt"])
        spans.append((start, start + timedelta(minutes=row["duration"])))
    (start, end), (other_start, other_end) = spans
    return min(end, other_end) - max(start, other_start)


def _same_time(data, other):
    # Over a minute, so back-to-back sessions stay apart despite rounded times.
    return _shared_time(data, other) > timedelta(minutes=1)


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
                    _keep_readings(merged, existing)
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
        existing = row.data
        # Other dates only match on overlapping clock time: a workout across midnight.
        if row.date != item.date and not _same_time(data, existing):
            continue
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

    # A synced record touching two logged sessions goes to the one it shares most with.
    if len(candidates) > 1 and item.source != "fitnessbridge":
        best = max(candidates, key=lambda found: _shared_time(data, found[0].data))
        if _same_time(data, best[0].data):
            candidates = [best]

    # A logged session takes in every synced record from its time, so none is left over.
    overlapping = [found for found in candidates if _same_time(data, found[0].data)]
    if item.source == "fitnessbridge" and overlapping:
        row, records = overlapping[0]
        for other, more in overlapping[1:]:
            records = [*records, *more]
            conn.execute(db.logs.delete().where(db.logs.c.id == other.id))
            conn.execute(db.summaries.delete().where(db.summaries.c.date == other.date))
        candidates = [(row, records)]
    # Without times to compare, it joins the longest.
    elif len(candidates) > 1 and item.source == "fitnessbridge":
        candidates = [max(candidates, key=lambda found: found[0].data.get("duration") or 0)]

    if len(candidates) == 1:
        row, records = candidates[0]
        merged = _combine_workout_records([*records, data])
        _keep_readings(merged, row.data)
        if row.data.get("mergedWorkoutIds"):
            merged["mergedWorkoutIds"] = row.data["mergedWorkoutIds"]
            merged["exercises"] = row.data["exercises"]
        merged_date = Date.fromisoformat(merged["date"])
        conn.execute(db.logs.update().where(db.logs.c.id == row.id).values(date=merged_date, data=merged))
        conn.execute(db.summaries.delete().where(db.summaries.c.date.in_({row.date, merged_date})))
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


def _logged(data):
    return any(record.get("source") == "fitnessbridge" for record in data.get("sourceRecords") or _workout_sources(data))


def _is_duplicate(kept, other):
    """Whether two stored workouts are certainly one. Guesses are left to the Merge button."""
    both_logged = _logged(kept) and _logged(other)
    same_type = kept.get("activityType", "strength") == other.get("activityType", "strength")
    exercises, other_exercises = kept.get("exercises"), other.get("exercises")
    if _same_time(kept, other):
        # Two logged sessions with different sets are never thrown together.
        return not both_logged or (same_type and (not exercises or not other_exercises or exercises == other_exercises))
    # Saved twice without a time: identical sets on the same day.
    return bool(
        both_logged and same_type and exercises and exercises == other_exercises
        and kept.get("date") == other.get("date")
        and kept.get("activityData") == other.get("activityData")
        and not (kept.get("startedAt") and other.get("startedAt"))
    )


def remove_duplicates(conn):
    """Merge stored duplicates. Each removed row is kept as a "workout_backup"."""
    rows = conn.execute(select(db.logs).where(db.logs.c.kind == "workouts").order_by(db.logs.c.id)).all()
    kept, removed = {}, 0
    for row in sorted(rows, key=lambda r: (not _logged(r.data), r.id)):
        ident = next((ident for ident, data in kept.items() if _is_duplicate(data, row.data)), None)
        if ident is None:
            kept[row.id] = row.data
            continue
        data = kept[ident]
        merged = _combine_workout_records([
            record for item in (data, row.data) for record in item.get("sourceRecords") or _workout_sources(item)
        ])
        _keep_readings(merged, row.data)
        _keep_readings(merged, data)
        merged["exercises"] = data.get("exercises") or row.data.get("exercises") or []
        if data.get("mergedWorkoutIds") or row.data.get("mergedWorkoutIds"):
            merged["mergedWorkoutIds"] = [*data.get("mergedWorkoutIds", []), *row.data.get("mergedWorkoutIds", [])]
        kept[ident] = merged
        conn.execute(db.logs.insert().values(kind="workout_backup", date=row.date, data=row.data))
        conn.execute(db.logs.delete().where(db.logs.c.id == row.id))
        conn.execute(db.logs.update().where(db.logs.c.id == ident).values(
            date=Date.fromisoformat(merged["date"]), data=merged
        ))
        removed += 1
    if removed:
        conn.execute(db.summaries.delete())
    return removed
