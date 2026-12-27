import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date as Date
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

import db
import mcp_server
import nutrition as nutrition_service
import schemas as s
from analytics import bounds, daily, history, sleep_bounds, sleep_by_day
from orchestrator import orchestrate

token = os.environ["API_TOKEN"]
if len(token) < 32:
    raise RuntimeError("API_TOKEN must contain at least 32 characters")

mcp_app = mcp_server.create_mcp_app(token)
mcp_instance = mcp_app.mcp_server
mcp_mount = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    global mcp_app, mcp_instance
    # The SDK session manager is single-use, so build a fresh one for each host
    # lifespan (TestClient and process restarts both re-enter this context).
    mcp_app = mcp_server.create_mcp_app(token)
    mcp_instance = mcp_app.mcp_server
    mcp_mount.app = mcp_app
    async with mcp_instance.session_manager.run():
        yield


allowed_origins = [
    value.strip()
    for value in os.getenv(
        "MCP_ALLOWED_ORIGINS",
        "http://localhost:8081,http://127.0.0.1:8081",
    ).split(",")
    if value.strip()
]
app = FastAPI(title="FitnessBridge", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_methods=["DELETE", "GET", "POST", "PUT"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Mcp-Session-Id",
        "Mcp-Protocol-Version",
        "Last-Event-ID",
    ],
    expose_headers=["Mcp-Session-Id", "Mcp-Protocol-Version"],
)


@app.exception_handler(RequestValidationError)
def invalid(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Invalid request",
            "fields": [x["loc"] for x in exc.errors()[:10]],
        },
    )


@app.exception_handler(SQLAlchemyError)
def unavailable(request: Request, exc: SQLAlchemyError):
    return JSONResponse(status_code=503, content={"detail": "Database unavailable"})


def authorize(authorization: str = Header(default="")):
    if not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Authentication required")


api = APIRouter(prefix="/api/v1", dependencies=[Depends(authorize)])
connection = Depends(db.session, scope="function")


@app.get("/health")
def health():
    with db.engine.connect() as conn:
        conn.execute(select(db.goals).limit(1))
    return {"status": "ok"}


@api.post("/sync")
def sync(batch: s.Batch, conn=connection):
    return db.ingest_batch(conn, batch)


@api.get("/daily")
def today(date: Date | None = None, timeZone: s.Zone = "UTC", conn=connection):
    tz = ZoneInfo(timeZone)
    return daily(conn, date or datetime.now(tz).date(), tz)


@api.get("/trends")
def trends(
    days: int = 7, date: Date | None = None, timeZone: s.Zone = "UTC", conn=connection
):
    if days not in (7, 30):
        raise HTTPException(422, "Choose 7 or 30 days")
    tz = ZoneInfo(timeZone)
    return history(conn, date or datetime.now(tz).date(), tz, days)


def save(conn, kind, item):
    data = item.model_dump(mode="json")
    # db.session holds the transaction lock across the lookup and insert.
    if item.requestId:
        previous = conn.execute(
            select(db.logs).where(
                db.logs.c.kind == kind,
                db.logs.c.data["requestId"].astext == item.requestId,
            )
        ).first()
        if previous:
            return {"id": previous.id, **previous.data}
    ident = conn.scalar(
        db.logs.insert()
        .values(kind=kind, date=item.date, data=data)
        .returning(db.logs.c.id)
    )
    conn.execute(db.summaries.delete().where(db.summaries.c.date == item.date))
    return {"id": ident, **data}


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
    for field in ("duration", "split", "workoutDay", "muscleGroups", "notes"):
        if combined.get(field) in (None, "", []):
            combined[field] = next(
                (row.get(field) for row in records if row.get(field) not in (None, "", [])),
                combined.get(field),
            )
    return combined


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
        if existing.get("activityType", "strength") != item.activityType:
            continue
        records = existing.get("sourceRecords") or _workout_sources(existing)
        existing_sources = {record.get("source", "fitnessbridge") for record in records}
        # Never guess across repeated sessions of the same activity. A merge is
        # possible only when the existing session came from another source.
        if item.startedAt and existing.get("startedAt"):
            delta = item.startedAt - datetime.fromisoformat(existing["startedAt"])
            if abs(delta) > timedelta(minutes=10):
                continue
        if item.source not in existing_sources:
            candidates.append((row, records))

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


def _nutrition_data(item):
    data = item.model_dump(mode="json")
    profiles = [
        ingredient.nutrientsPer100g
        for ingredient in item.ingredients
        if ingredient.nutrientsPer100g is not None
    ]
    if profiles and len(profiles) == len(item.ingredients):
        profile_fields = {
            "calories": "caloriesKcal",
            "protein": "proteinG",
            "carbs": "carbsG",
            "fat": "fatG",
            "fiber": "fiberG",
        }
        for field, profile_field in profile_fields.items():
            if data[field] is None and all(
                getattr(profile, profile_field) is not None for profile in profiles
            ):
                data[field] = round(
                    sum(
                        ingredient.quantity
                        * getattr(ingredient.nutrientsPer100g, profile_field)
                        / 100
                        for ingredient in item.ingredients
                    ),
                    2,
                )
        micro_keys = set.intersection(*(
            set(profile.micronutrients) for profile in profiles
        ))
        data["micronutrients"] = {
            key: round(sum(
                ingredient.quantity
                * ingredient.nutrientsPer100g.micronutrients[key]
                / 100
                for ingredient in item.ingredients
            ), 2)
            for key in micro_keys
        }
    return data


@api.post("/nutrition")
def nutrition(item: s.Food, conn=connection):
    calculated = s.Food.model_validate(_nutrition_data(item))
    return save(conn, "nutrition", calculated)


@api.put("/nutrition/{ident}")
def update_nutrition(ident: int, item: s.Food, conn=connection):
    existing = conn.execute(
        select(db.logs).where(db.logs.c.id == ident, db.logs.c.kind == "nutrition")
    ).first()
    if existing is None:
        raise HTTPException(404, "Meal not found")
    data = s.Food.model_validate(_nutrition_data(item)).model_dump(mode="json")
    data["requestId"] = existing.data.get("requestId")
    conn.execute(
        db.logs.update()
        .where(db.logs.c.id == ident, db.logs.c.kind == "nutrition")
        .values(date=item.date, data=data)
    )
    conn.execute(db.summaries.delete().where(db.summaries.c.date.in_({existing.date, item.date})))
    return {"id": ident, **data}


@api.delete("/nutrition/{ident}")
def delete_nutrition(ident: int, conn=connection):
    existing = conn.execute(
        select(db.logs).where(db.logs.c.id == ident, db.logs.c.kind == "nutrition")
    ).first()
    if existing is None:
        raise HTTPException(404, "Meal not found")
    conn.execute(
        db.logs.delete().where(db.logs.c.id == ident, db.logs.c.kind == "nutrition")
    )
    conn.execute(db.summaries.delete().where(db.summaries.c.date == existing.date))
    return {"id": ident, "deleted": True}


@api.get("/nutrition/search")
def nutrition_search(q: str):
    return nutrition_service.search(q)


@api.post("/nutrition/foods")
def custom_nutrition_food(item: s.CustomNutritionFood, conn=connection):
    return nutrition_service.save_custom(conn, item)


@api.post("/weights")
def weights(item: s.Weight, conn=connection):
    return save(conn, "weights", item)


@api.post("/workouts")
def workouts(item: s.Workout, conn=connection):
    return save_workout(conn, item)


@api.put("/workouts/{workout_id}")
def update_workout(workout_id: int, item: s.Workout, conn=connection):
    existing = conn.execute(
        select(db.logs).where(
            db.logs.c.kind == "workouts", db.logs.c.id == workout_id
        )
    ).first()
    if existing is None:
        raise HTTPException(404, "Workout not found")
    records = existing.data.get("sourceRecords") or _workout_sources(existing.data)
    data = item.model_dump(mode="json")
    manual_index = next(
        (index for index, record in enumerate(records) if record.get("source") == "fitnessbridge"),
        None,
    )
    if manual_index is None:
        records.append(data)
    else:
        data["requestId"] = records[manual_index].get("requestId")
        data["sourceId"] = records[manual_index].get("sourceId") or data.get("sourceId")
        data["startedAt"] = data.get("startedAt") or records[manual_index].get("startedAt")
        records[manual_index] = data
    merged = _combine_workout_records(records)
    if existing.data.get("mergedWorkoutIds"):
        merged["mergedWorkoutIds"] = existing.data["mergedWorkoutIds"]
    conn.execute(
        db.logs.update()
        .where(db.logs.c.kind == "workouts", db.logs.c.id == workout_id)
        .values(date=item.date, data=merged)
    )
    conn.execute(db.summaries.delete().where(db.summaries.c.date.in_({existing.date, item.date})))
    return {"id": workout_id, **merged, "editable": True}


@api.post("/workouts/merge")
def merge_workouts(item: s.WorkoutMerge, conn=connection):
    ids = list(dict.fromkeys(item.ids))
    if len(ids) < 2:
        raise HTTPException(422, "Select at least two different workouts")
    rows = conn.execute(
        select(db.logs).where(
            db.logs.c.kind == "workouts", db.logs.c.id.in_(ids)
        ).order_by(db.logs.c.id)
    ).all()
    if len(rows) != len(ids):
        raise HTTPException(404, "One or more workouts were not found")
    dates = {row.date for row in rows}
    if len(dates) != 1:
        raise HTTPException(422, "Workouts must be from the same date")
    activity_types = {row.data.get("activityType", "strength") for row in rows}
    if len(activity_types) != 1:
        raise HTTPException(422, "Workouts must have the same activity type")

    source_records = [
        record
        for row in rows
        for record in (row.data.get("sourceRecords") or _workout_sources(row.data))
    ]
    merged = _combine_workout_records(source_records)
    exercise_rows = [exercise for row in rows for exercise in row.data.get("exercises", [])]
    merged["exercises"] = exercise_rows
    merged["mergedWorkoutIds"] = list(
        dict.fromkeys(
            ident
            for row in rows
            for ident in [*row.data.get("mergedWorkoutIds", []), row.id]
        )
    )
    keep = rows[0]
    conn.execute(
        db.logs.update().where(db.logs.c.id == keep.id).values(data=merged)
    )
    conn.execute(
        db.logs.delete().where(
            db.logs.c.kind == "workouts", db.logs.c.id.in_(ids), db.logs.c.id != keep.id
        )
    )
    conn.execute(db.summaries.delete().where(db.summaries.c.date == keep.date))
    return {"id": keep.id, **merged, "editable": True}


@api.delete("/workouts/{workout_id}")
def delete_workout(workout_id: int, conn=connection):
    row = conn.execute(
        select(db.logs).where(
            db.logs.c.kind == "workouts", db.logs.c.id == workout_id
        )
    ).first()
    if row is None:
        raise HTTPException(404, "Workout not found")
    conn.execute(db.logs.delete().where(db.logs.c.id == workout_id))
    conn.execute(db.summaries.delete().where(db.summaries.c.date == row.date))
    return {"deleted": workout_id}


@api.get("/goals")
def targets(conn=connection):
    return conn.scalar(select(db.goals.c.data)) or s.Goals().model_dump()


@api.put("/goals")
def update(item: s.Goals, conn=connection):
    data = item.model_dump()
    conn.execute(
        db.insert(db.goals)
        .values(id=1, data=data)
        .on_conflict_do_update(index_elements=["id"], set_={"data": data})
    )
    conn.execute(db.summaries.delete())
    return data


def coach_data(timeZone, period, message=""):
    tz = ZoneInfo(timeZone)
    with db.engine.begin() as conn:
        db.lock(conn)
        data = history(conn, datetime.now(tz).date(), tz, 14)
        goals = targets(conn)
    return orchestrate(data, goals, period, message)


@api.post("/reports")
def reports(item: s.Report):
    return coach_data(item.timeZone, item.period)


@api.post("/chat")
def chat(item: s.Chat):
    return coach_data(item.timeZone, "daily", item.message)


@api.get("/{kind}")
def entries(
    kind: Literal["nutrition", "workouts", "weights"],
    date: Date | None = None,
    timeZone: s.Zone = "UTC",
    conn=connection,
):
    query = select(db.logs).where(db.logs.c.kind == kind)
    if date:
        query = query.where(db.logs.c.date == date)
    items = [
        {"id": r.id, **r.data}
        for r in conn.execute(query.order_by(db.logs.c.id.desc()))
    ]
    if kind == "workouts":
        for item in items:
            item["editable"] = True
    if kind != "nutrition":
        tz = ZoneInfo(timeZone)
        query = select(db.samples).where(db.samples.c.metric == kind[:-1])
        if date:
            start, end = bounds(date, tz)
            query = query.where(db.samples.c.start >= start, db.samples.c.start < end)
        known_ids = set()
        sessions = {}
        if kind == "workouts":
            for item in items:
                for record in item.get("sourceRecords") or [item]:
                    if record.get("source") == "apple_health" and record.get("sourceId"):
                        known_ids.add(record["sourceId"].lower())
                    if record.get("startedAt"):
                        key = (item["date"], record.get("activityType", "strength"))
                        sessions.setdefault(key, []).append(
                            (datetime.fromisoformat(record["startedAt"]), None, None)
                        )
        for r in conn.execute(query.order_by(db.samples.c.start.desc(), db.samples.c.uuid)):
            data = {
                "id": str(r.uuid),
                "date": r.start.astimezone(tz).date().isoformat(),
            }
            if kind == "workouts":
                activity = (r.workout or "").strip().lower()
                if activity == "strength training":
                    activity = "strength"
                if data["id"] in known_ids or any(str(uid) in known_ids for uid in r.aliases):
                    continue
                candidates = sessions.setdefault((data["date"], activity), [])
                if activity and any(
                    source != r.source and abs(start - r.start) <= timedelta(minutes=10)
                    and (end is None or (start < r.end and r.start < end))
                    for start, end, source in candidates
                ):
                    continue
                candidates.append((r.start, r.end, r.source))
                data.update(
                    name=r.workout or "Health workout",
                    duration=round((r.end - r.start).total_seconds() / 60, 1),
                    exercises=[],
                    source="apple_health",
                    sources=["apple_health"],
                    editable=False,
                )
            else:
                data["weight"] = r.value
            items.append(data)
    return sorted(items, key=lambda r: r["date"], reverse=True)


@api.post("/zepp/sync")
def sync_zepp(date: Date):
    from zepp_sync import import_steps

    return import_steps(date)


@api.post("/zepp/recovery")
def sync_zepp_recovery(date: Date, timeZone: s.Zone = "UTC"):
    from zepp_sync import import_recovery

    return import_recovery(date, timeZone)


@api.get("/zepp/charts")
def zepp_charts(fromDate: Date, toDate: Date, conn=connection):
    if toDate < fromDate or (toDate - fromDate).days > 730:
        raise HTTPException(422, "Choose a date range of at most 730 days")
    rows = conn.execute(
        select(db.logs).where(
            db.logs.c.kind.in_(["zepp_stress", "zepp_training_load"]),
            db.logs.c.date >= fromDate,
            db.logs.c.date <= toDate,
        ).order_by(db.logs.c.date)
    )
    return [{"kind": row.kind, "date": row.date.isoformat(), **row.data} for row in rows]


@api.get("/charts/physiology")
def physiology(fromDate: Date, toDate: Date, timeZone: s.Zone = "UTC", conn=connection):
    if toDate < fromDate or (toDate - fromDate).days > 730:
        raise HTTPException(422, "Choose a date range of at most 730 days")
    tz = ZoneInfo(timeZone)
    start, _ = bounds(fromDate, tz)
    _, end = bounds(toDate, tz)
    sleep_start, _ = sleep_bounds(fromDate, tz)
    _, sleep_end = sleep_bounds(toDate, tz)
    sample = db.samples.c
    rows = conn.execute(
        select(db.samples).where(
            ((sample.metric == "sleep") & (sample.start >= sleep_start) & (sample.start < sleep_end))
            | (sample.metric.in_(["hrv", "restingHeartRate"]) & (sample.start >= start) & (sample.start < end))
        ).order_by(sample.start)
    ).all()
    groups = {}
    for row in rows:
        if row.metric != "sleep":
            key = (row.metric, row.start.astimezone(tz).date())
            groups.setdefault(key, {}).setdefault(row.source, []).append(row)
    selected = list(sleep_by_day(rows, tz))
    for (_, day), sources in groups.items():
        def rank(source, sources=sources):
            preferred = "apple" in source.lower() or "health" in source.lower()
            return (not preferred, -len(sources[source]), source.lower())

        selected.append((day, sources[min(sources, key=rank)]))
    points = [
        {
            "metric": row.metric,
            "date": day.isoformat(),
            "start": row.start.isoformat(),
            "end": row.end.isoformat(),
            "value": row.value,
            "stage": row.stage,
        }
        for day, records in selected
        for row in records
    ]
    return sorted(points, key=lambda point: point["start"])


class BluetoothSample(s.Model):
    uuid: UUID
    metric: Literal["heartRate", "hrv"]
    start: s.AwareDatetime
    end: s.AwareDatetime
    source: str = "Helio Bluetooth"
    unit: str
    value: float


@api.post("/bluetooth/samples")
def ingest_bluetooth(samples: list[BluetoothSample]):
    if len(samples) > 500:
        raise HTTPException(422, "Maximum 500 samples per request")
    rows = {}
    for item in samples:
        expected = "bpm" if item.metric == "heartRate" else "ms"
        if item.unit != expected or item.end < item.start:
            raise HTTPException(422, "Invalid Bluetooth sample")
        rows[item.metric, item.uuid] = item.model_dump()
    with db.engine.begin() as conn:
        db.lock(conn)
        if rows:
            db.upsert_samples(conn, list(rows.values()))
            conn.execute(db.summaries.delete())
    return {"upserted": len(rows)}


app.include_router(api)
app.mount("/", mcp_app)
mcp_mount = app.routes[-1]
