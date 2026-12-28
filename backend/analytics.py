from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from statistics import mean

from sqlalchemy import select

import zepp_status
from db import goals, logs, samples, summaries


def hours(minutes):
    whole = int(minutes + 0.5)  # halves go up, as in the app
    return f"{whole // 60}h {whole % 60}m"


def bounds(day, tz):
    start = datetime.combine(day, time.min, tz)
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


def intervals(rows, start, end):
    # Sweep interval boundaries. Prefer detailed sleep stages, then Zepp,
    # then a stable source. Concurrent sources never add twice.
    events = defaultdict(list)
    for r in rows:
        left, right = max(r.start, start), min(r.end, end)
        if left >= right or r.stage == "inBed":
            continue
        events[left].append((True, r))
        events[right].append((False, r))
    active = {}
    prev = start
    for now, changes in sorted(events.items()):
        if active:
            best = min(
                active.values(),
                key=lambda r: (
                    r.stage == "asleep",
                    "zepp" not in r.source.lower(),
                    r.source,
                    r.start,
                    r.uuid,
                ),
            )
            yield best, (now - prev).total_seconds()
        for entering, r in changes:
            if entering:
                active[r.uuid] = r
            else:
                active.pop(r.uuid)
        prev = now


def sleep_bounds(day, tz):
    end = datetime.combine(day, time(18), tz)
    return (end - timedelta(days=1)).astimezone(UTC), end.astimezone(UTC)


def sleep_by_day(rows, tz):
    now = datetime.now(UTC)
    grouped = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if row.metric != "sleep" or row.stage == "inBed" or not row.start < row.end <= now:
            continue
        local = row.start.astimezone(tz)
        day = local.date() + timedelta(days=int(local.hour >= 18))
        grouped[day][row.source].append(row)

    for day, sources in grouped.items():
        def rank(source, sources=sources):
            records = sources[source]
            start = min(r.start for r in records)
            end = max(r.end for r in records)
            coverage = sum(seconds for _, seconds in intervals(records, start, end))
            return (source != "Zepp Cloud", "zepp" not in source.lower(), -coverage, source.lower())

        yield day, sources[min(sources, key=rank)]


def aggregate(rows, start, end, day=None, tz=None, zepp_down=False):
    groups = defaultdict(list)
    for r in rows:
        groups[r.metric].append(r)
    data = {}
    for key in ("heartRate", "restingHeartRate", "weight", "oxygen", "hrv"):
        points = [r for r in groups[key] if start <= r.start < end]
        if points:
            source_counts = defaultdict(int)
            for point in points:
                source_counts[point.source] += 1
            def source_rank(source, metric=key, counts=source_counts):
                lowered = source.lower()
                strap = metric == "heartRate" and "helio" in lowered
                preferred = "health" in lowered or "apple" in lowered
                # While Zepp is failing its heart rate goes stale, so Apple Health goes first.
                # HRV and resting heart rate are one morning value and stay valid.
                stale = zepp_down and metric == "heartRate"
                return (not strap, (source == "Zepp Cloud") == stale, not preferred, -counts[source], source.lower())
            selected_source = min(source_counts, key=source_rank)
            points = [point for point in points if point.source == selected_source]
        if key == "hrv" and points:
            data[key] = round(mean(r.value for r in points), 2)
        else:
            data[key] = (
                max(points, key=lambda r: (r.start, r.uuid)).value if points else None
            )
    for key in ("steps", "activeCalories"):
        portions = [
            r.value * seconds / (r.end - r.start).total_seconds()
            for r, seconds in intervals(groups[key], start, end)
        ]
        portions.extend(r.value for r in groups[key] if start <= r.start == r.end < end)
        data[key] = round(sum(portions)) if portions else None
    if day is not None and tz is not None:
        sleep_rows = dict(sleep_by_day(groups["sleep"], tz)).get(day, [])
    else:
        sleep_rows = groups["sleep"]
    stages = defaultdict(float)
    sleep_start = min((row.start for row in sleep_rows), default=start)
    sleep_end = max((row.end for row in sleep_rows), default=end)
    for r, seconds in intervals(sleep_rows, sleep_start, sleep_end):
        stages[r.stage] += seconds / 60
    asleep = sum(minutes for stage, minutes in stages.items() if stage != "awake")
    data["sleep"] = round(asleep, 1) if asleep else None
    data["stages"] = {
        stage: round(stages[stage], 1) if stage in stages else None
        for stage in ("deep", "core", "rem", "asleep", "awake")
    }
    return data


def daily(conn, day, tz):
    cached = conn.scalar(
        select(summaries.c.data).where(
            summaries.c.date == day, summaries.c.zone == tz.key
        )
    )
    if cached and cached.pop("_sleepWindow", None) == "18-v3":
        return cached
    if cached:
        conn.execute(summaries.delete().where(summaries.c.date == day, summaries.c.zone == tz.key))
    start, end = bounds(day, tz)
    sleep_start, sleep_end = sleep_bounds(day, tz)
    rows = conn.execute(
        select(samples).where(
            ((samples.c.metric == "sleep") & (samples.c.start >= sleep_start) & (samples.c.start < sleep_end))
            | ((samples.c.metric != "sleep") & (samples.c.start < end) & (samples.c.end >= start))
        )
    )
    zepp_down = zepp_status.stale(conn, day, tz)
    data = aggregate(rows, start, end, day, tz, zepp_down)
    data["date"] = day.isoformat()
    items = conn.execute(
        select(logs).where(logs.c.date == day).order_by(logs.c.id)
    ).all()
    nutrition_items = [item for item in items if item.kind == "nutrition"]
    for key in ("calories", "protein", "carbs", "fat", "fiber"):
        values = [item.data[key] for item in nutrition_items if item.data.get(key) is not None]
        data[key] = round(sum(values), 1) if values else None
    micro_profiles = [item.data.get("micronutrients", {}) for item in nutrition_items]
    micro_keys = set.intersection(*(set(profile) for profile in micro_profiles)) if micro_profiles else set()
    data["micronutrients"] = {
        key: round(sum(profile[key] for profile in micro_profiles), 2)
        for key in micro_keys
    }
    volume = []
    for item in items:
        if item.kind == "zepp_steps":
            # A zero usually means the band has not synced: keep other sources.
            if data["steps"] is None or (item.data["steps"] and not zepp_down):
                data["steps"] = item.data["steps"]
                data["stepsSource"] = "zepp"
            if data["activeCalories"] is None or (item.data.get("calories") and not zepp_down):
                data["activeCalories"] = item.data.get("calories")
        if item.kind == "weights":
            data["weight"] = item.data["weight"]
        if item.kind == "workouts":
            volume.extend(
                s["weight"] * (s["reps"] + (s.get("repsRight") or 0))
                for e in item.data["exercises"]
                for s in e["sets"]
            )
    data["volume"] = round(sum(volume), 1) if volume else None
    goal_data = conn.scalar(select(goals.c.data).where(goals.c.id == 1)) or {}
    height = goal_data.get("heightCm")
    data["bmi"] = round(data["weight"] / (height / 100) ** 2, 1) if data.get("weight") and height else None
    facts = [
        f"{hours(data[key]) if key == 'sleep' else format(data[key], 'g')} {label}"
        for key, label in (
            ("steps", "steps"),
            ("sleep", "asleep"),
            ("calories", "kcal logged"),
            ("volume", "kg lifted"),
        )
        if data[key] is not None
    ]
    data["summary"] = (
        " · ".join(facts) or "Sync activity or log a meal or workout for a daily recap."
    )
    conn.execute(summaries.insert().values(date=day, zone=tz.key, data={**data, "_sleepWindow": "18-v3"}))
    return data


def latest_weight(conn, before=None):
    """The last weight logged or synced, optionally only from before a day and its start time."""
    query = select(logs.c.data).where(logs.c.kind == "weights")
    synced = select(samples.c.value).where(samples.c.metric == "weight")
    if before:
        query = query.where(logs.c.date < before[0])
        synced = synced.where(samples.c.start < before[1])
    logged = conn.scalar(query.order_by(logs.c.date.desc(), logs.c.id.desc()).limit(1))
    if logged:
        return logged["weight"]
    return conn.scalar(synced.order_by(samples.c.start.desc()).limit(1))


def history(conn, day, tz, days):
    result = [daily(conn, day - timedelta(days=i), tz) for i in reversed(range(days))]
    # Body weight holds until it is measured again. Done here, not in the cached day.
    first = day - timedelta(days=days - 1)
    weight = latest_weight(conn, (first, bounds(first, tz)[0]))
    height = (conn.scalar(select(goals.c.data).where(goals.c.id == 1)) or {}).get("heightCm")
    for item in result:
        if item.get("weight") is None:
            item["weight"] = weight
            item["bmi"] = round(weight / (height / 100) ** 2, 1) if weight and height else None
        weight = item["weight"]
    return result
