"""Remember whether Zepp is answering, so the app can warn and fall back to Apple Health."""
from datetime import UTC, date, datetime
from functools import wraps

from fastapi import HTTPException

import ai
import db

# Heart rate, sleep and steps drive the daily figures; a chart-only failure only warns.
DAILY = ("recovery", "steps")


def read(conn):
    row = conn.execute(db.logs.select().where(db.logs.c.kind == "zepp_status")).first()
    return dict(row.data) if row else {}


def note(operation, error=None):
    with db.engine.begin() as conn:
        db.lock(conn)
        status = read(conn)
        previous = status.get(operation, {})
        now = datetime.now(UTC).isoformat(timespec="seconds")  # Swift parses no fractions
        current = {"error": error, "since": previous.get("since") or now} if error else {"ok": now}
        if error:
            current["ok"] = previous.get("ok")
        status[operation] = current
        conn.execute(db.logs.delete().where(db.logs.c.kind == "zepp_status"))
        conn.execute(db.logs.insert().values(kind="zepp_status", date=date.today(), data=status))
        if bool(previous.get("error")) != bool(error):
            conn.execute(db.summaries.delete())  # source priority just changed


def summary(conn):
    failed = [value for value in read(conn).values() if value.get("error")]
    first = min(failed, key=lambda value: value["since"]) if failed else None
    return {
        "routes": True,  # this server accepts GPS routes on workouts
        "splits": True,  # and time, heart rate and climb on each point
        "sides": True,  # and separate right-side reps on a set
        "portions": True,  # and a portion size on a food
        "profile": True,  # and age and sex with the goals
        "barcodes": True,  # and looks up and saves foods by barcode
        "ai": ai.enabled(),  # and reads label photos and answers with a conversation
        "spoken": ai.enabled(),  # and turns a spoken sentence into foods
        "capture": ai.enabled(),  # and reads a meal or a workout from speech or photos
        "chats": True,  # and saves conversations with the coach
        "plans": True,  # and drafts a training week that waits for approval
        "review": True,  # and reviews a finished strength workout
        "daily": True,  # and any other workout, a day's food, and plans each morning
        "body": True,  # and keeps and compares body composition scans
        "captureScans": True,  # also when the coach is shown one
        "login": True,  # and takes a new Zepp token from the app
        "ok": not failed,
        "message": first["error"] if first else None,
        "since": first["since"] if first else None,
    }


def stale(conn, day, tz):
    """True when Zepp's daily data for this day may be missing or frozen."""
    for operation, value in read(conn).items():
        if operation in DAILY and value.get("error"):
            last = value.get("ok")
            if not last or day >= datetime.fromisoformat(last).astimezone(tz).date():
                return True
    return False


def tracked(operation):
    def decorate(function):
        @wraps(function)
        def run(*args, **kwargs):
            try:
                result = function(*args, **kwargs)
            except HTTPException as exc:
                note(operation, exc.detail)
                raise
            except Exception:
                note(operation, "Zepp did not respond in time.")
                raise
            missed = result.get("failed")
            note(operation, f"Zepp could not return: {', '.join(missed)}." if missed else None)
            return result

        return run

    return decorate
