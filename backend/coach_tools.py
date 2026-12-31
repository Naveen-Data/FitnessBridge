"""What the AI coach and MCP clients can look up. Read-only, and in the app's own corrected numbers."""

from datetime import date
from statistics import mean
from zoneinfo import ZoneInfo

from sqlalchemy import select

import db
import sleep_review
import targets
import workout_review
from analytics import history

MAX_DAYS = 366
DAY_FIELDS = (
    "steps", "activeCalories", "sleep", "hrv", "restingHeartRate", "weight",
    "calories", "protein", "carbs", "fat", "fiber", "volume",
)


def _range(start_date, end_date):
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if start > end:
        raise ValueError("start_date must be on or before end_date")
    if (end - start).days >= MAX_DAYS:
        raise ValueError(f"Ask for at most {MAX_DAYS} days")
    return start, end


def _goals(conn):
    return conn.scalar(select(db.goals.c.data).where(db.goals.c.id == 1)) or {}


def _logs(kind, start, end):
    with db.engine.connect() as conn:
        return conn.execute(
            select(db.logs.c.date, db.logs.c.data)
            .where(db.logs.c.kind == kind, db.logs.c.date.between(start, end))
            .order_by(db.logs.c.date, db.logs.c.id)
        ).all()


def _known(values):
    return {key: value for key, value in values.items() if value not in (None, "", [], {})}


def get_days(start_date: str, end_date: str, time_zone: str = "UTC") -> dict:
    """Daily totals: steps, active calories, sleep, HRV, resting heart rate, weight, food, targets and kg lifted.

    More than 31 days come back as averages per week. A missing value was not recorded; it is not zero.
    """
    start, end = _range(start_date, end_date)
    tz = ZoneInfo(time_zone)
    with db.engine.begin() as conn:
        db.lock(conn)
        days = targets.per_day(conn, history(conn, end, tz, (end - start).days + 1), _goals(conn))
    rows = []
    for day in days:
        row = {key: day.get(key) for key in DAY_FIELDS}
        row["calorieTarget"] = (day["targets"] or {}).get("calories")
        row["proteinTarget"] = (day["targets"] or {}).get("protein")
        rows.append({"date": day["date"], **_known(row)})
    units = "sleep in minutes; activeCalories, calories in kcal; protein, carbs, fat, fiber in g; hrv in ms; restingHeartRate in bpm; weight, volume in kg"
    if len(rows) <= 31:
        return {"units": units, "days": rows}
    weeks = []
    for index in range(0, len(rows), 7):
        part = rows[index:index + 7]
        week = {"from": part[0]["date"], "to": part[-1]["date"]}
        for key in (*DAY_FIELDS, "calorieTarget", "proteinTarget"):
            values = [row[key] for row in part if key in row]
            if values:
                week[key] = round(mean(values), 1)
                week[key + "Days"] = len(values)
        weeks.append(week)
    return {"units": units, "note": "Averages over the days recorded; <name>Days is how many.", "weeks": weeks}


def _set_text(lift):
    reps = f"{lift['reps']}" + (f"/{lift['repsRight']}" if lift.get("repsRight") is not None else "")
    kind = "" if lift.get("setType", "normal") == "normal" else " " + lift["setType"].replace("_", " ")
    return f"{reps}x{lift['weight']:g}kg{kind}"


def get_workouts(start_date: str, end_date: str) -> list[dict]:
    """Workouts with type, minutes, calories, distance, heart rate and the exercises done."""
    result = []
    for row in _logs("workouts", *_range(start_date, end_date)):
        data = row.data
        extra = data.get("activityData") or {}
        result.append(_known({
            "date": row.date.isoformat(), "name": data.get("name"), "type": data.get("activityType"),
            "minutes": data.get("duration"), "exercises": [item["name"] for item in data.get("exercises") or []],
            **{key: extra.get(key) for key in ("calories", "distanceKm", "averagePace", "averageHeartRate")},
            "notes": data.get("notes"),
        }))
    return result[-200:]


def get_workout_review(workout_date: str, time_zone: str = "UTC") -> list[dict]:
    """How the workouts of one day went. Strength: drop-off between sets, change since last time, sets per muscle this
    week, and the weight and reps to use next for each exercise. Others, such as runs: effort, pace and heart rate for
    each kilometre, and the times before. Both with recovery and food that day."""
    day = date.fromisoformat(workout_date)
    with db.engine.begin() as conn:
        db.lock(conn)
        rows = conn.execute(select(db.logs).where(db.logs.c.kind == "workouts", db.logs.c.date == day).order_by(db.logs.c.id)).all()
        reviews = [(row, workout_review.for_workout(conn, row, ZoneInfo(time_zone))) for row in rows]
    return [{"workout": row.data.get("name"), **found} for row, found in reviews if found]


def get_sleep_review(night_date: str, time_zone: str = "UTC") -> dict:
    """How the user slept up to one night, named by the day they woke up: sleep stages, when they fell asleep and woke,
    the last 7 nights against the 7 before, the last 30, HRV and resting heart rate, and what stands out."""
    last = date.fromisoformat(night_date)
    with db.engine.begin() as conn:
        db.lock(conn)
        return sleep_review.review(conn, last, ZoneInfo(time_zone))


def get_exercise_history(exercise: str, start_date: str, end_date: str) -> dict:
    """Every set of one exercise by day, written reps x kg, with the estimated one-rep max.

    Without a match it lists the exercise names that were logged.
    """
    wanted, names, sessions = exercise.strip().casefold(), set(), []
    for row in _logs("workouts", *_range(start_date, end_date)):
        for item in row.data.get("exercises") or []:
            names.add(item["name"])
            if not wanted or wanted not in item["name"].casefold():
                continue
            working = [lift for lift in item["sets"] if lift.get("setType") != "warm_up"] or item["sets"]
            # Epley. Past 12 reps it says little about strength.
            best = max((lift["weight"] * (1 + lift["reps"] / 30) for lift in working if lift["reps"] <= 12), default=None)
            sessions.append(_known({
                "date": row.date.isoformat(), "exercise": item["name"],
                "sets": ", ".join(_set_text(lift) for lift in item["sets"]),
                "estimatedOneRepMaxKg": round(best, 1) if best else None,
            }))
    return {"sessions": sessions[-100:]} if sessions else {"sessions": [], "loggedExercises": sorted(names)}


def get_food_log(start_date: str, end_date: str) -> list[dict]:
    """Meals eaten, with the foods in them and their calories and macros."""
    return [
        _known({
            "date": row.date.isoformat(), "meal": row.data.get("mealType"), "name": row.data.get("name"),
            "foods": [f"{item['name']} {item['quantity']:g} g" for item in row.data.get("ingredients") or []],
            **{key: row.data.get(key) for key in ("calories", "protein", "carbs", "fat", "fiber")},
            "notes": row.data.get("notes"),
        })
        for row in _logs("nutrition", *_range(start_date, end_date))
    ][-200:]


def get_profile() -> dict:
    """The goal, body details, and the daily intake for a day without a workout."""
    with db.engine.connect() as conn:
        return _known(targets.apply(conn, _goals(conn)))


def get_plan(time_zone: str = "UTC") -> dict:
    """The approved training week, day by day, with exercises, sets and weights. Today is already made to fit last night:
    a level (easier, light or rest) says it was made lighter, reasons say why, and full is the session as first planned."""
    import plans  # it looks things up here itself

    return plans.current(time_zone) or {"note": "No week has been planned and approved yet."}


def get_body_scans() -> list[dict]:
    """Every body composition scan, such as InBody, oldest first: weight, skeletal muscle and fat mass in kg, body fat in
    percent, visceral fat level and lean kg of each limb. Changes under half a kilo or one point may be only water."""
    import body  # it looks things up here itself

    with db.engine.connect() as conn:
        return [{"date": scan["date"].isoformat(), **scan["values"]} for scan in body.scans(conn)]


FUNCTIONS = (get_plan, get_body_scans, get_days, get_sleep_review, get_workouts, get_workout_review, get_exercise_history, get_food_log, get_profile)


def for_coach(time_zone):
    """The same functions described for the AI, with the time zone already settled."""
    dates = {
        "start_date": {"type": "string", "description": "YYYY-MM-DD"},
        "end_date": {"type": "string", "description": "YYYY-MM-DD, included"},
    }
    fields = {
        "get_days": dates, "get_workouts": dates, "get_food_log": dates, "get_profile": {}, "get_plan": {}, "get_body_scans": {},
        "get_sleep_review": {"night_date": {"type": "string", "description": "YYYY-MM-DD, the day of waking up; today for last night"}},
        "get_workout_review": {"workout_date": {"type": "string", "description": "YYYY-MM-DD; get_workouts lists the days"}},
        "get_exercise_history": {
            "exercise": {"type": "string", "description": "Part of the name, such as 'bench'. Empty lists all names."},
            **dates,
        },
    }

    def days(start_date, end_date):
        return get_days(start_date, end_date, time_zone)

    def reviewed(workout_date):
        return get_workout_review(workout_date, time_zone)

    def slept(night_date):
        return get_sleep_review(night_date, time_zone)

    def planned():
        return get_plan(time_zone)

    in_zone = {"get_plan": planned, "get_days": days, "get_sleep_review": slept, "get_workout_review": reviewed}

    return {
        function.__name__: ({
            "type": "function", "name": function.__name__, "description": function.__doc__, "strict": True,
            "parameters": {
                "type": "object", "properties": fields[function.__name__],
                "required": list(fields[function.__name__]), "additionalProperties": False,
            },
        }, in_zone.get(function.__name__, function))
        for function in FUNCTIONS
    }
