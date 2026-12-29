import json
import logging
import os
from base64 import urlsafe_b64encode
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from zepp_export.client import ZeppClient
from zepp_export.exceptions import ZeppAPIError, ZeppAuthError, ZeppDecodeError

import db
import schemas as s
import server_log
import zepp_status
from analytics import sleep_bounds
from workouts import save_workout
from zepp_status import tracked

ZONE = ZoneInfo("Asia/Kolkata")
# Zepp sport codes; anything else is shown as a generic Zepp workout.
SPORTS = {1: ("Running", "running"), 9: ("Cycling", "cycling"), 52: ("Strength training", "strength")}


AUTH_FAILED = "Zepp sign-in failed: the auth token has likely expired. Paste a new one in Settings."


def _cipher():
    # Keeps the token unreadable in database backups. A new API_TOKEN means pasting it again.
    return Fernet(urlsafe_b64encode(sha256(b"zepp-login:" + os.environ["API_TOKEN"].encode()).digest()))


def _login():
    """The token and user ID saved from the app, else the ones the server was deployed with."""
    with db.engine.connect() as conn:
        saved = conn.scalar(db.logs.select().with_only_columns(db.logs.c.data).where(db.logs.c.kind == "zepp_login"))
    if saved:
        try:
            return tuple(json.loads(_cipher().decrypt(saved["login"])))
        except InvalidToken:
            server_log.note("The Zepp token saved from the app cannot be read; using the server's own", logging.WARNING)
    return os.getenv("ZEPP_TOKEN"), os.getenv("ZEPP_USER_ID")


class _LoggedClient(ZeppClient):
    def _request(self, method, path, *args, **kwargs):
        with server_log.outside("Zepp", path.replace(str(self.user_id), "{user}")):
            return super()._request(method, path, *args, **kwargs)


def _client(login=None):
    token, user = login or _login()
    if not token or not user:
        raise HTTPException(503, "Zepp is not signed in. Paste a token in Settings.")
    return _LoggedClient(token, user, os.getenv("ZEPP_BASE_URL", "https://api-mifit-us2.zepp.com"))


def save_login(token, user=None):
    """Keep a new token once Zepp accepts it, and bring today up to date. Returns the earlier days still to fetch."""
    login = token, user or _login()[1]
    if not login[1]:
        raise HTTPException(502, "Enter your Zepp user ID too.")
    today = datetime.now(ZONE).date()
    try:
        _client(login).get_steps(today.isoformat())
    except ZeppAuthError:
        raise HTTPException(502, "Zepp refused this token. Nothing was changed.") from None
    except (ZeppAPIError, ZeppDecodeError, OSError, ValueError):
        raise HTTPException(502, "Zepp did not answer, so the token was not saved. Try again.") from None
    with db.engine.begin() as conn:
        db.lock(conn)
        failing = [value for key, value in zepp_status.read(conn).items() if key in zepp_status.DAILY and value.get("error")]
        conn.execute(db.logs.delete().where(db.logs.c.kind == "zepp_login"))
        conn.execute(db.logs.insert().values(
            kind="zepp_login", date=today, data={"login": _cipher().encrypt(json.dumps(login).encode()).decode()},
        ))
    catch_up([today])
    if not failing:
        return []
    known = [datetime.fromisoformat(value["ok"]).astimezone(ZONE).date() for value in failing if value.get("ok")]
    first = max(min(known, default=date.min), today - timedelta(days=14))
    return [today - timedelta(days=back) for back in range(1, (today - first).days + 1)]


def catch_up(days):
    if not days:
        return
    for call in (
        *(lambda day=day: import_recovery(day, ZONE.key) for day in days),
        *(lambda day=day: import_steps(day) for day in days),
        lambda: import_chart_range(min(days), max(days)),
    ):
        try:
            call()
        except Exception as exc:  # each import notes its own failure in the status
            server_log.note("Zepp catch-up step failed", logging.WARNING, reason=getattr(exc, "detail", None), error=server_log.fault(exc))


def _replace_daily_log(conn, kind, day, data):
    conn.execute(db.logs.delete().where(db.logs.c.kind == kind, db.logs.c.date == day))
    if data:
        conn.execute(db.logs.insert().values(kind=kind, date=day, data=data))


@tracked("charts")
def import_chart_range(start: date, end: date):
    client = _client()
    failed = []

    def fetch(name, call):
        # One broken Zepp endpoint must not block the others.
        try:
            return call()
        except ZeppAuthError:
            raise HTTPException(502, AUTH_FAILED) from None
        except (ZeppAPIError, ZeppDecodeError, OSError, ValueError, KeyError):
            failed.append(name)
            return []

    span = client._date_to_ms(start.isoformat()), client._end_of_day_ms(end.isoformat())
    # Not client.get_training_load: it asks for all history and gets only the oldest 200 days.
    training = fetch("training load", lambda: client._fetch_events_v2("exertion", "algo_result", *span))
    weekly = fetch("weekly load", lambda: client._request(
        "GET", f"/v2/watch/users/{client.user_id}/WatchSportStatistics/SPORT_LOAD",
        params={"startDay": start.isoformat(), "endDay": end.isoformat(), "limit": 100},  # Zepp rejects 1000
    ).get("items", []))
    readiness = fetch("readiness", lambda: client._fetch_events_v2("readiness", "watch_score", *span))
    sports = fetch("workouts", lambda: client._request(
        "GET", "/v1/sport/run/history.json", params={"source": "run.mifit.huami.com"},
    )["data"]["summary"])
    stress = fetch("stress", lambda: client.get_stress(start.isoformat(), end.isoformat()))
    if len(failed) == 5:
        raise HTTPException(502, "Zepp chart request failed")

    stress_by_day = {}
    for record in stress:
        stamp = record.get("timestamp")
        if isinstance(stamp, (int, float)):
            record_day = datetime.fromtimestamp(stamp / 1000).date()
            if start <= record_day <= end:
                stress_by_day[record_day] = record
    load_by_day = {}
    for record in training:
        stamp = record.get("timestamp")
        if isinstance(stamp, (int, float)):
            record_day = datetime.fromtimestamp(stamp / 1000).date()
            if start <= record_day <= end:
                value = record.get("value") or {}
                load_by_day[record_day] = {key: value.get(key) for key in ("atl", "ctl", "tsb")}
    for record in weekly:
        try:
            record_day = date.fromisoformat(record["dayId"])
        except (KeyError, ValueError, TypeError):
            continue
        if start <= record_day <= end:
            load_by_day.setdefault(record_day, {}).update(
                weekly_load=record.get("wtlSum"),
                optimal_min=record.get("wtlSumOptimalMin"),
                optimal_max=record.get("wtlSumOptimalMax"),
            )
    recovery_rows = {}
    for record in sorted(readiness, key=lambda item: item.get("timestamp") or 0):
        stamp, values = record.get("timestamp"), record.get("value") or {}
        if not isinstance(stamp, (int, float)):
            continue
        measured = datetime.fromtimestamp(stamp / 1000).astimezone()
        if not start <= measured.date() <= end:
            continue
        for metric, key, unit in (("hrv", "sleepHRV", "ms"), ("restingHeartRate", "sleepRHR", "bpm")):
            value = values.get(key)
            # 255 is Zepp's "not measured".
            if type(value) is not int or not 0 < value < 255:
                continue
            recovery_rows[metric, measured.date()] = {
                "metric": metric,
                "uuid": uuid5(NAMESPACE_URL, f"zepp:{measured.date()}:{key}"),
                "start": measured,
                "end": measured,
                "source": "Zepp Cloud",
                "unit": unit,
                "value": value,
            }
    with db.engine.begin() as conn:
        db.lock(conn)
        for day, record in stress_by_day.items():
            _replace_daily_log(conn, "zepp_stress", day, record)
        for day, record in load_by_day.items():
            # Keep yesterday's figures if only one of the two load requests answered.
            previous = conn.execute(db.logs.select().where(
                db.logs.c.kind == "zepp_training_load", db.logs.c.date == day
            )).first()
            _replace_daily_log(conn, "zepp_training_load", day, {**(previous.data if previous else {}), **record})
        db.upsert_samples(conn, list(recovery_rows.values()))
        workouts = _import_workouts(conn, sports, start, end)
        conn.execute(db.summaries.delete())
    return {
        "stressDays": sum(bool(items) for items in stress_by_day.values()),
        "trainingLoadDays": len(load_by_day),
        "hrvDays": sum(metric == "hrv" for metric, _ in recovery_rows),
        "workouts": workouts,
        "failed": failed,
    }


def _import_workouts(conn, sports, start, end):
    # Import each session once, so later edits and deletions in FitnessBridge stick.
    seen = set()
    for row in conn.execute(db.logs.select().where(db.logs.c.kind.in_(["workouts", "zepp_deleted"]))):
        for record in row.data.get("sourceRecords") or [row.data]:
            if record.get("sourceId"):
                seen.add(record["sourceId"])
    added = 0
    for item in sports:
        try:
            track = str(item["trackid"])
            started = datetime.fromtimestamp(int(track)).astimezone()
            minutes = round(int(item["run_time"]) / 60)
            if track in seen or minutes < 1 or not start <= started.date() <= end:
                continue
            name, activity = SPORTS.get(item.get("type"), ("Zepp workout", "custom"))
            details = {"calories": round(float(item.get("calorie") or 0))}
            heart = round(float(item.get("avg_heart_rate") or 0))
            if heart > 0:
                details["averageHeartRate"] = heart
            workout = s.Workout(
                date=started.date(), startedAt=started, name=name, activityType=activity,
                source="zepp", sourceId=track, duration=minutes, activityData=details,
            )
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        save_workout(conn, workout)
        seen.add(track)
        added += 1
    return added


def _add_workout_readings(conn, day, stages):
    """Put what Zepp recorded while each workout of the day ran onto that workout."""
    midnight = datetime.combine(day, time(), ZONE)
    for row in conn.execute(db.logs.select().where(db.logs.c.kind == "workouts", db.logs.c.date == day)).all():
        if not row.data.get("startedAt") or not row.data.get("duration"):
            continue
        began = datetime.fromisoformat(row.data["startedAt"])
        ended = began + timedelta(minutes=row.data["duration"])
        start = (began - midnight).total_seconds() / 60
        end = start + row.data["duration"]
        steps = metres = calories = 0
        for stage in stages:
            first, last = stage["start_minute"], stage["end_minute"] + 1
            # ponytail: assumes even pacing within a stage; per-minute data if that is too coarse.
            share = max(0, min(end, last) - max(start, first)) / max(1, last - first)
            steps += stage["steps"] * share
            metres += stage["distance_meters"] * share
            calories += stage.get("calories", 0) * share
        activity = dict(row.data.get("activityData") or {})
        if round(steps):
            activity["steps"] = round(steps)
            if metres and not activity.get("distanceKm"):
                activity["stepDistanceKm"] = round(metres / 1000, 2)
            # Only when no Zepp workout gave a figure: these cover walking and running alone.
            if round(calories) and not activity.get("calories"):
                activity["stepCalories"] = round(calories)
        heart = [r.value for r in conn.execute(db.samples.select().where(
            db.samples.c.metric == "heartRate", db.samples.c.source == "Zepp Cloud",
            db.samples.c.start >= began, db.samples.c.start < ended,
        ))]
        if heart and not activity.get("averageHeartRate"):
            activity["bandAverageHeartRate"] = round(sum(heart) / len(heart))
            activity["bandMaxHeartRate"] = round(max(heart))
        if activity != (row.data.get("activityData") or {}):
            conn.execute(db.logs.update().where(db.logs.c.id == row.id).values(data={**row.data, "activityData": activity}))


@tracked("steps")
def import_steps(day: date):
    try:
        client = _client()
        result = client.get_steps(day.isoformat())
    except ZeppAuthError:
        raise HTTPException(502, AUTH_FAILED) from None
    except (ZeppAPIError, ZeppDecodeError, OSError, ValueError):
        raise HTTPException(502, "Zepp request failed") from None
    if not result:
        return {"imported": False}
    steps = result.get("total_steps")
    calories = result.get("calories")
    if type(steps) is not int or steps < 0 or result.get("date") != day.isoformat():
        raise HTTPException(502, "Invalid Zepp daily total")
    with db.engine.begin() as conn:
        db.lock(conn)
        conn.execute(
            db.logs.delete().where(
                db.logs.c.kind == "zepp_steps", db.logs.c.date == day
            )
        )
        conn.execute(
            db.logs.insert().values(kind="zepp_steps", date=day, data={"steps": steps, "calories": calories})
        )
        _add_workout_readings(conn, day, result.get("stages") or [])
        conn.execute(db.summaries.delete().where(db.summaries.c.date == day))
    return {"imported": True, "steps": steps}


@tracked("recovery")
def import_recovery(day: date, timezone: str = "UTC"):
    try:
        client = _client()
        readings = client.get_heart_rate(day.isoformat())
        sleep = client.get_sleep(day.isoformat()) or {}
    except ZeppAuthError:
        raise HTTPException(502, AUTH_FAILED) from None
    except (ZeppAPIError, ZeppDecodeError, OSError, ValueError):
        raise HTTPException(502, "Zepp request failed") from None

    tz = ZoneInfo(timezone)
    midnight = datetime.combine(day, time.min, tzinfo=tz)
    now = datetime.now(tz)
    heart_rows = []
    for reading in readings:
        minute, bpm = reading.get("minute"), reading.get("bpm")
        if (
            type(minute) is not int
            or not 0 <= minute < 1440
            or type(bpm) is not int
            or not 1 <= bpm <= 253
        ):
            continue
        start = midnight + timedelta(minutes=minute)
        if start > now:
            continue
        heart_rows.append(
            {
                "metric": "heartRate",
                "uuid": uuid5(NAMESPACE_URL, f"zepp:{day}:heartRate:{minute}"),
                "start": start,
                "end": start,
                "source": "Zepp Cloud",
                "unit": "bpm",
                "value": bpm,
            }
        )

    heart_rows = list({row["uuid"]: row for row in heart_rows}.values())
    sleep_rows = []
    sleep_start, sleep_end = sleep_bounds(day, tz)
    stages = sleep.get("stages") or sleep.get("nap_stages") or []
    try:
        # zepp-export timestamps are host-local, but stage minutes are
        # relative to the band record date, including offsets beyond 1440.
        wake = datetime.fromisoformat(sleep["end"]).astimezone(tz)
        onset = datetime.fromisoformat(sleep["start"]).astimezone(tz)
        source_day = date.fromisoformat(sleep["fetched_from"])
        if wake.date() != day or not onset < wake <= now or source_day not in (day, day - timedelta(days=1)):
            stages = []
        # A wake-day record can still encode stage offsets from the previous
        # midnight. Anchor the minute scale to the reported session onset.
        first = next(
            (s["start_minute"] for s in stages
             if type(s.get("start_minute")) is int and 0 <= s["start_minute"] < 4320),
            None,
        )
        origin = datetime.combine(source_day, time.min, tz)
        if first is not None:
            offset = onset - (origin + timedelta(minutes=first))
            origin += timedelta(days=round(offset / timedelta(days=1)))
    except (KeyError, ValueError, TypeError, OverflowError):
        stages = []
    for stage in stages:
        name = stage.get("stage")
        if name not in {"light", "deep", "rem", "awake"}:
            continue
        start_minute, end_minute = stage.get("start_minute"), stage.get("end_minute")
        if (
            type(start_minute) is not int
            or type(end_minute) is not int
            or start_minute < 0
            or end_minute < start_minute
        ):
            continue
        # Zepp's stop minute is inclusive: a 10..12 stage lasts three minutes.
        end_minute += 1
        if end_minute > 4320:
            continue
        start = origin + timedelta(minutes=start_minute)
        end = origin + timedelta(minutes=end_minute)
        if not sleep_start <= start < end <= min(sleep_end, now):
            continue
        if start < onset - timedelta(minutes=1) or end > wake + timedelta(minutes=1):
            continue
        sleep_rows.append(
            {
                "metric": "sleep",
                "uuid": uuid5(NAMESPACE_URL, f"zepp:{day}:sleep:{start.isoformat()}:{name}"),
                "start": start,
                "end": end,
                "source": "Zepp Cloud",
                "unit": "min",
                "value": (end - start).total_seconds() / 60,
                "stage": {"light": "core"}.get(name, name),
            }
        )

    with db.engine.begin() as conn:
        db.lock(conn)
        db.upsert_samples(conn, heart_rows)
        if sleep_rows:
            sleep_rows = list({row["start"]: row for row in sleep_rows}.values())
            # A revised night moves stage boundaries, so replace every Zepp row around
            # this session. The margin covers an earlier wake; nothing ending before onset is
            # touched, so a nap just before bed survives.
            margin = timedelta(hours=1)
            conn.execute(
                db.samples.delete().where(
                    db.samples.c.metric == "sleep",
                    db.samples.c.source == "Zepp Cloud",
                    db.samples.c.start < wake + margin,
                    db.samples.c.end > onset,
                )
            )
            db.upsert_samples(conn, sleep_rows)
        conn.execute(db.summaries.delete())
    return {"heartRateSamples": len(heart_rows), "sleepStages": len(sleep_rows)}
