import json
import logging
import os
import queue
import secrets
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date as Date
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Path,
    Request,
)
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as AnyHTTPException

import ai
import body
import capture
import db
import mcp_server
import nutrition as nutrition_service
import plans
import reviews
import schemas as s
import server_log
import targets as intake
import zepp_status
from analytics import bounds, daily, history, sleep_bounds, sleep_by_day
from orchestrator import OFF_TOPIC, converse, figures, orchestrate, report
from workouts import (
    _combine_workout_records,
    _keep_readings,
    _same_time,
    _workout_sources,
    save_workout,
)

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
server_log.start("api")
# No public description of the API: it is a map for bots.
app = FastAPI(title="FitnessBridge", lifespan=lifespan, openapi_url=None)
# The whole food and workout history goes to the app on each load; it compresses to a fraction.
app.add_middleware(GZipMiddleware, minimum_size=1000)
# Inside CORS, so the web app can read a refusal.
app.add_middleware(mcp_server.BearerAuthASGI, api_token=token, open_paths=("/health",))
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
app.add_middleware(server_log.RequestLog)


@app.exception_handler(RequestValidationError)
def invalid(request: Request, exc: RequestValidationError):
    # Which fields and what was wrong with them, never what they held.
    request.scope["log"]["invalid"] = [f"{'.'.join(map(str, x['loc']))}: {x['type']}" for x in exc.errors()[:10]]
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Invalid request",
            "fields": [x["loc"] for x in exc.errors()[:10]],
        },
    )


@app.exception_handler(AnyHTTPException)
async def refused(request: Request, exc: AnyHTTPException):
    request.scope["log"]["reason"] = exc.detail
    if exc.status_code == 502:
        # Cloudflare puts its own page in place of a 502, and with it goes the reason meant for the user.
        exc = AnyHTTPException(424, exc.detail, exc.headers)
    return await http_exception_handler(request, exc)


@app.exception_handler(SQLAlchemyError)
def unavailable(request: Request, exc: SQLAlchemyError):
    request.scope["log"]["error"] = server_log.fault(exc)
    return JSONResponse(status_code=503, content={"detail": "Database unavailable"})


def authorize(authorization: str = Header(default="")):
    if not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Authentication required")


api = APIRouter(prefix="/api/v1", dependencies=[Depends(authorize)])
connection = Depends(db.session, scope="function")


healthy_until = 0.0


@app.get("/health")
def health():
    # Open to anyone, so the database hears of it at most every 5 seconds.
    global healthy_until
    if time.monotonic() >= healthy_until:
        with db.engine.connect() as conn:
            conn.execute(select(db.goals).limit(1))
        healthy_until = time.monotonic() + 5
    return {"status": "ok"}


@api.post("/sync")
def sync(batch: s.Batch, conn=connection):
    result = db.ingest_batch(conn, batch)
    server_log.note("phone sync", metric=batch.metric, **result)
    return result


@api.get("/daily")
def today(date: Date | None = None, timeZone: s.Zone = "UTC", conn=connection):
    tz = ZoneInfo(timeZone)
    return daily(conn, date or datetime.now(tz).date(), tz)


def _stored_goals(conn):
    return conn.scalar(select(db.goals.c.data)) or s.Goals().model_dump()


@api.get("/trends")
def trends(
    days: int = 7, date: Date | None = None, timeZone: s.Zone = "UTC", conn=connection
):
    if days not in (7, 30):
        raise HTTPException(422, "Choose 7 or 30 days")
    tz = ZoneInfo(timeZone)
    return intake.per_day(conn, history(conn, date or datetime.now(tz).date(), tz, days), _stored_goals(conn))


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


@api.get("/nutrition/barcode/{code}")
def barcode_food(code: Annotated[str, Path(pattern=r"^\d{8,14}$")]):
    return nutrition_service.by_barcode(code)


@api.post("/nutrition/label")
def label(item: s.Label):
    try:
        return nutrition_service.read_label(item.photos)
    except ai.AIError as exc:
        raise HTTPException(502, str(exc)) from None


@api.post("/nutrition/spoken")
def spoken(item: s.Spoken):
    try:
        return nutrition_service.spoken(item.text, [food.model_dump(exclude_none=True) for food in item.usual])
    except ai.AIError as exc:
        raise HTTPException(502, str(exc)) from None


@api.post("/capture")
def capture_entry(item: s.Capture):
    try:
        return capture.read(
            item.text, item.photos, [food.model_dump(exclude_none=True) for food in item.usual], item.exercises, item.expect,
            datetime.now(ZoneInfo(item.timeZone)).strftime("%A %Y-%m-%d %H:%M"), item.scans,
        )
    except ai.AIError as exc:
        raise HTTPException(502, str(exc)) from None


@api.post("/nutrition/foods")
def custom_nutrition_food(item: s.CustomNutritionFood, conn=connection):
    return nutrition_service.save_custom(conn, item)


@api.post("/weights")
def weights(item: s.Weight, conn=connection):
    return save(conn, "weights", item)


@api.post("/workouts")
def workouts(item: s.Workout, background: BackgroundTasks, conn=connection):
    found = save_workout(conn, item)
    background.add_task(reviews.after_workout, found["id"])
    return found


@api.put("/workouts/{workout_id}")
def update_workout(workout_id: int, item: s.Workout, background: BackgroundTasks, conn=connection):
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
    _keep_readings(merged, existing.data)
    if existing.data.get("mergedWorkoutIds"):
        merged["mergedWorkoutIds"] = existing.data["mergedWorkoutIds"]
    conn.execute(
        db.logs.update()
        .where(db.logs.c.kind == "workouts", db.logs.c.id == workout_id)
        .values(date=item.date, data=merged)
    )
    conn.execute(db.summaries.delete().where(db.summaries.c.date.in_({existing.date, item.date})))
    background.add_task(reviews.after_workout, workout_id)
    return {"id": workout_id, **merged, "editable": True}


@api.get("/workouts/{workout_id}/review")
def review_workout(workout_id: int, timeZone: s.Zone = "UTC", explain: bool = False):
    found = reviews.workout(workout_id, timeZone, explain)
    if found is None:
        raise HTTPException(404, "Workout not found")
    return found


@api.get("/days/{day}/{kind}")
def coach_day(day: Date, kind: Literal["plan", "food"], timeZone: s.Zone = "UTC", create: bool = False):
    """The coach's plan for a morning, or review of a day's food. Without `create` only what is already written."""
    try:
        if kind == "plan":
            review, notice = reviews.morning(day, timeZone, create)
            return {"review": review, "notice": notice}
        return {"review": reviews.food(day, timeZone, create), "notice": None}
    except ai.AIError as exc:
        return {"review": None, "notice": str(exc)}


@api.post("/workouts/merge")
def merge_workouts(item: s.WorkoutMerge, background: BackgroundTasks, conn=connection):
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
    # Zepp's unnamed sport arrives as "custom", so it can join any one activity.
    activity_types = {row.data.get("activityType", "strength") for row in rows} - {"custom"}
    if len(activity_types) > 1:
        raise HTTPException(422, "Workouts must have the same activity type")
    # Only copies of one session merge. A record without a time cannot be compared.
    timed = [row.data for row in rows if row.data.get("startedAt") and row.data.get("duration")]
    group, rest = timed[:1], timed[1:]
    while rest:
        found = next((data for data in rest if any(_same_time(data, other) for other in group)), None)
        if found is None:
            raise HTTPException(422, "These are separate sessions: their times do not overlap.")
        group.append(found)
        rest.remove(found)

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
    background.add_task(reviews.after_workout, keep.id)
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
    # Remember deleted Zepp sessions so the next sync does not bring them back.
    for record in row.data.get("sourceRecords") or [row.data]:
        if record.get("source") == "zepp" and record.get("sourceId"):
            conn.execute(db.logs.insert().values(
                kind="zepp_deleted", date=row.date, data={"sourceId": record["sourceId"]}
            ))
    conn.execute(db.logs.delete().where(db.logs.c.id == workout_id))
    reviews.forget(conn, f"workout:{workout_id}")
    conn.execute(db.summaries.delete().where(db.summaries.c.date == row.date))
    return {"deleted": workout_id}


@api.get("/goals")
def targets(conn=connection):
    return intake.apply(conn, _stored_goals(conn))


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


def coach_data(timeZone):
    tz = ZoneInfo(timeZone)
    with db.engine.begin() as conn:
        db.lock(conn)
        data = intake.per_day(conn, history(conn, datetime.now(tz).date(), tz, 14), _stored_goals(conn))
        return data, targets(conn)


def _saved(item, title, reply):
    """Keep a question and its answer under the conversation it belongs to."""
    if item.chatId:
        with db.engine.begin() as conn:
            conn.execute(db.logs.insert().values(
                kind="chat", date=datetime.now(ZoneInfo(item.timeZone)).date(),
                data={"chat": str(item.chatId), "title": title, "reply": reply},
            ))
    return reply


@api.post("/reports")
def reports(item: s.Report):
    title = "Weekly review" if item.period == "weekly" else "Daily report"
    return _saved(item, title, report(*coach_data(item.timeZone), item.period))


@api.post("/chat")
def chat(item: s.Chat):
    return _saved(item, item.message, _answer(item))


@api.post("/chat/stream")
def chat_stream(item: s.Chat):
    """The same answer as /chat as server-sent events: the words as they are written, then the whole reply."""
    events = queue.Queue()

    def work():
        # Finishes and saves the answer even if the app stops listening.
        try:
            reply = _answer(item, lambda text: events.put({"delta": text}))
            events.put({"reply": _saved(item, item.message, reply)})
        except Exception as exc:
            server_log.note("Chat stream failed", logging.ERROR, error=server_log.fault(exc))
            events.put({"error": "The server could not answer. Try again."})
        events.put(None)

    threading.Thread(target=server_log.carry(work), daemon=True).start()
    return StreamingResponse(
        (f"data: {json.dumps(event)}\n\n" for event in iter(events.get, None)),
        media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@api.post("/body/read")
def read_body(item: s.Label):
    """The values on a photographed body composition sheet, to be checked before saving."""
    try:
        return body.read(item.photos)
    except ai.AIError as exc:
        raise HTTPException(502, str(exc)) from None


@api.get("/body")
def body_scans(conn=connection):
    return body.compared(body.scans(conn))


@api.post("/body")
def save_body(item: s.BodyScan, conn=connection):
    body.save(conn, item)
    return body.compared(body.scans(conn))


@api.delete("/body/{day}")
def delete_body(day: Date, conn=connection):
    if not body.delete(conn, day):
        raise HTTPException(404, "Scan not found")
    reviews.forget(conn, f"body:{day}")
    return body.compared(body.scans(conn))


@api.get("/body/{day}/review")
def review_body(day: Date, timeZone: s.Zone = "UTC", create: bool = False):
    """The coach on one scan against the ones before. Without `create` only what is already written."""
    try:
        return {"review": reviews.scan(day, timeZone, create), "notice": None}
    except ai.AIError as exc:
        return {"review": None, "notice": str(exc)}


@api.get("/plans/latest")
def plan_latest(timeZone: s.Zone = "UTC"):
    return plans.latest(timeZone)


@api.get("/plans/approved")
def plan_approved(timeZone: s.Zone = "UTC"):
    return plans.current(timeZone)


@api.post("/plans")
def plan_start(item: s.PlanRequest):
    if not ai.enabled():
        raise HTTPException(409, "AI is not set up on the server.")
    return plans.start(item.request, item.training, item.timeZone)


@api.post("/plans/{plan_id}/decision")
def plan_decision(plan_id: int, item: s.PlanDecision):
    found = plans.decide(plan_id, item.approve, item.change)
    if not found:
        raise HTTPException(409, "That plan is no longer waiting. Refresh and try again.")
    return found


@api.get("/chats")
def chats(conn=connection):
    """Every saved conversation, the last used first, named after its first question."""
    found = {}
    # ponytail: reads one short line per question ever asked; group in SQL if that reaches many thousands
    for row in conn.execute(select(
        db.logs.c.date, db.logs.c.data["chat"].astext.label("id"), db.logs.c.data["title"].astext.label("title"),
    ).where(db.logs.c.kind == "chat").order_by(db.logs.c.id.desc())):
        found.setdefault(row.id, {"id": row.id, "date": row.date, "questions": 0})
        found[row.id]["title"] = row.title
        found[row.id]["questions"] += 1
    return list(found.values())


def _one_chat(ident):
    return db.logs.c.kind == "chat", db.logs.c.data["chat"].astext == str(ident)


@api.get("/chats/{ident}")
def one_chat(ident: UUID, conn=connection):
    """The newest question first, as the app shows them."""
    rows = conn.scalars(select(db.logs.c.data).where(*_one_chat(ident)).order_by(db.logs.c.id.desc())).all()
    if not rows:
        raise HTTPException(404, "Chat not found")
    return [{"title": row["title"], "reply": row["reply"]} for row in rows]


@api.delete("/chats/{ident}")
def delete_chat(ident: UUID, conn=connection):
    if not conn.execute(db.logs.delete().where(*_one_chat(ident))).rowcount:
        raise HTTPException(404, "Chat not found")
    return {"id": ident, "deleted": True}


def _answer(item, on_text=None):
    notice = None
    if ai.enabled():
        try:
            reply = converse(item.message, item.history, item.timeZone, on_text)
            # The app's own numbers, not the model's, so a chart can never disagree with the data.
            if reply["text"].strip() == OFF_TOPIC:
                return reply  # nothing to chart under a refusal
            return reply | figures(*coach_data(item.timeZone), item.message)
        except ai.AIError as exc:
            notice = str(exc)
    result = orchestrate(*coach_data(item.timeZone), "daily", item.message)
    return {**result, "advice": notice, "text": f"{notice}\n\n{result['text']}"} if notice else result


def _same_session(start, end, other_start, other_end):
    shared = min(end, other_end) - max(start, other_start)
    # Half of the longer one, so a short session never hides a long one.
    return shared > max(end - start, other_end - other_start) / 2


def _absorb_apple_copies(items, apple):
    # A hand-logged workout has no start time, so it takes the longest Apple
    # session of the same day and type instead of showing beside it.
    for item in list(items):
        if item.get("startedAt") or set(item.get("sources") or [item.get("source", "fitnessbridge")]) != {"fitnessbridge"}:
            continue
        matches = [
            found for found in apple
            if found[0] == item.get("activityType", "strength") and found[1]["date"] == item["date"]
        ]
        if not matches:
            continue
        best = max(matches, key=lambda found: found[1]["duration"])
        apple.remove(best)
        items.remove(best[1])
        item["sources"] = ["fitnessbridge", "apple_health"]
        item["duration"] = item.get("duration") or best[1]["duration"]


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
        zepp_spans = []
        apple = []
        if kind == "workouts":
            for item in items:
                for record in item.get("sourceRecords") or [item]:
                    if record.get("source") == "apple_health" and record.get("sourceId"):
                        known_ids.add(record["sourceId"].lower())
                    timed = record.get("startedAt") and record.get("duration")
                    if record.get("source") == "zepp" and record.get("startedAt") or timed and record.get("source") == "fitnessbridge":
                        began = datetime.fromisoformat(record["startedAt"])
                        zepp_spans.append((began, began + timedelta(minutes=record.get("duration") or 0)))
                    if record.get("startedAt") and record.get("source") != "zepp":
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
                # Zepp and Apple name sports differently, so match them on time alone.
                if any(_same_session(r.start, r.end, began, ended) for began, ended in zepp_spans):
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
                apple.append((activity, data))
            else:
                data["weight"] = r.value
            items.append(data)
        if kind == "workouts":
            _absorb_apple_copies(items, apple)
    return sorted(items, key=lambda r: r["date"], reverse=True)


@api.get("/zepp/status")
def zepp_health(conn=connection):
    return zepp_status.summary(conn)


@api.post("/zepp/sync")
def sync_zepp(date: Date):
    from zepp_sync import import_steps

    return import_steps(date)


@api.post("/zepp/recovery")
def sync_zepp_recovery(date: Date, timeZone: s.Zone = "UTC"):
    from zepp_sync import import_recovery

    return import_recovery(date, timeZone)


@api.put("/zepp/login")
def zepp_login(item: s.ZeppLogin, background: BackgroundTasks):
    from zepp_sync import catch_up, save_login

    missed = save_login(item.token, item.userId)
    background.add_task(catch_up, missed)
    return {"daysToFetch": len(missed)}


@api.get("/ai/usage")
def ai_usage():
    return ai.usage()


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
            return (source != "Zepp Cloud", not preferred, -len(sources[source]), source.lower())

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
    source: Annotated[str, Field(min_length=1, max_length=512)] = "Helio Bluetooth"
    unit: str
    value: Annotated[float, Field(ge=0, le=10000)]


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
    return {"upserted": len(rows)}


app.include_router(api)
app.mount("/", mcp_app)
mcp_mount = app.routes[-1]
