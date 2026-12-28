import os
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from zepp_export.client import ZeppClient
from zepp_export.exceptions import ZeppAPIError, ZeppAuthError, ZeppDecodeError

import db
from analytics import sleep_bounds


def _replace_daily_log(conn, kind, day, data):
    conn.execute(db.logs.delete().where(db.logs.c.kind == kind, db.logs.c.date == day))
    if data:
        conn.execute(db.logs.insert().values(kind=kind, date=day, data=data))


def import_chart_range(start: date, end: date):
    token, user = os.getenv("ZEPP_TOKEN"), os.getenv("ZEPP_USER_ID")
    if not token or not user:
        raise HTTPException(503, "Zepp credentials missing")
    try:
        client = ZeppClient(token, user, os.getenv("ZEPP_BASE_URL", "https://api-mifit-us2.zepp.com"))
        training = client.get_training_load(start.isoformat(), end.isoformat())
        stress = client.get_stress(start.isoformat(), end.isoformat())
    except ZeppAuthError:
        raise HTTPException(502, "Check Zepp credentials") from None
    except (ZeppAPIError, ZeppDecodeError, OSError, ValueError):
        raise HTTPException(502, "Zepp chart request failed") from None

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
                load_by_day[record_day] = record
    with db.engine.begin() as conn:
        db.lock(conn)
        for day, record in stress_by_day.items():
            _replace_daily_log(conn, "zepp_stress", day, record)
        for day, record in load_by_day.items():
            _replace_daily_log(conn, "zepp_training_load", day, record)
        conn.execute(db.summaries.delete())
    return {"stressDays": sum(bool(items) for items in stress_by_day.values()), "trainingLoadDays": len(load_by_day)}


def import_steps(day: date):
    token = os.getenv("ZEPP_TOKEN")
    user = os.getenv("ZEPP_USER_ID")
    if not token or not user:
        raise HTTPException(503, "Zepp credentials missing")
    try:
        client = ZeppClient(token, user, os.getenv("ZEPP_BASE_URL", "https://api-mifit-us2.zepp.com"))
        result = client.get_steps(day.isoformat())
    except ZeppAuthError:
        raise HTTPException(502, "Check Zepp credentials") from None
    except (ZeppAPIError, ZeppDecodeError, OSError, ValueError):
        raise HTTPException(502, "Zepp request failed") from None
    if not result:
        return {"imported": False}
    steps = result.get("total_steps")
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
            db.logs.insert().values(kind="zepp_steps", date=day, data={"steps": steps})
        )
        conn.execute(db.summaries.delete().where(db.summaries.c.date == day))
    return {"imported": True, "steps": steps}


def import_recovery(day: date, timezone: str = "UTC"):
    token, user = os.getenv("ZEPP_TOKEN"), os.getenv("ZEPP_USER_ID")
    if not token or not user:
        raise HTTPException(503, "Zepp credentials missing")
    try:
        client = ZeppClient(token, user, os.getenv("ZEPP_BASE_URL", "https://api-mifit-us2.zepp.com"))
        readings = client.get_heart_rate(day.isoformat())
        sleep = client.get_sleep(day.isoformat()) or {}
    except ZeppAuthError:
        raise HTTPException(502, "Check Zepp credentials") from None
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
                "uuid": __import__("uuid").uuid5(
                    __import__("uuid").NAMESPACE_URL, f"zepp:{day}:heartRate:{minute}"
                ),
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
                "uuid": __import__("uuid").uuid5(
                    __import__("uuid").NAMESPACE_URL,
                    f"zepp:{day}:sleep:{start.isoformat()}:{name}",
                ),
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
            # Remove only stale Zepp rows whose actual UUID belongs to the
            # requested wake session. The 6 PM window also contains the prior
            # night's sessions, which must remain intact.
            session_ids = [row["uuid"] for row in sleep_rows]
            conn.execute(
                db.samples.delete().where(
                    db.samples.c.metric == "sleep",
                    db.samples.c.source == "Zepp Cloud",
                    db.samples.c.start >= sleep_start,
                    db.samples.c.start < sleep_end,
                    db.samples.c.uuid.in_(session_ids),
                )
            )
            db.upsert_samples(conn, sleep_rows)
        conn.execute(db.summaries.delete())
    return {"heartRateSamples": len(heart_rows), "sleepStages": len(sleep_rows)}
