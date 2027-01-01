"""How a strength workout went and what to lift next. Every number is worked out here; the AI only explains it."""

import re
from datetime import datetime, timedelta
from itertools import pairwise
from math import asin, cos, radians, sin, sqrt
from statistics import mean

from sqlalchemy import select

import db
import targets
from analytics import history, hours

# First match wins, so "leg curl" is not biceps and "upright row" is not back. The main muscle only.
MUSCLES = [(group, re.compile(pattern, re.IGNORECASE)) for group, pattern in (
    ("calves", r"calf|calves|tibialis"),
    ("hamstrings", r"romanian|stiff|leg curl|hamstring|glute.?ham|nordic|good morning"),
    ("abs", r"crunch|plank|leg raise|knee raise|russian|ab wheel|heel touch|sit.?up|mountain climber|pallof"),
    ("glutes", r"hip thrust|glute|hip abduction|sumo|cable kickback|swing|pull.?through"),
    ("quadriceps", r"squat|leg press|leg extension|lunge|step.?up"),
    ("shoulders", r"shoulder|overhead press|military|arnold|lateral raise|front raise|rear delt|reverse fly|face pull|upright row|shrug|(push|landmine|strict|\bz|seated dumbbell|standing (dumbbell|barbell)) press|(pike|handstand) push"),
    ("triceps", r"tricep|push.?down|skull|kickback|(jm|french) press|^(?=.*close.?grip).*(bench|press|push)"),
    ("biceps", r"curl"),
    ("back", r"\brow|\blats?\b|pull.?down|pull.?up|chin.?up|deadlift|back extension|rack pull|pullover|superman"),
    ("chest", r"bench|chest|fly|pec|push.?up|incline|decline|\bdips?\b|\bpress"),
)]
# Small, one-joint moves suit higher reps.
ISOLATION = re.compile(r"raise|fly|curl|extension|push.?down|kickback|crunch|face pull|pec deck|abduction|shrug", re.IGNORECASE)


MOVEMENT = re.compile(r"pull.?up|chin.?up|push.?up|push.?down|pull|row|curl|press|raise|fly|squat|extension|lunge|deadlift|crunch|kickback|thrust", re.IGNORECASE)


def muscle(name):
    return next((group for group, pattern in MUSCLES if pattern.search(name)), None)


def movement(name):
    """The muscle and the motion, so that two variants of one exercise count as the same. None if either is unknown."""
    group, motion = muscle(name), MOVEMENT.search(name)
    return (group, re.sub(r"[^a-z]", "", motion[0].lower())) if group and motion else None


def _working(exercise):
    return [lift for lift in exercise["sets"] if lift.get("setType") != "warm_up"]


def _straight(exercise):
    """Sets that can be compared with each other: no warm-ups or drop sets."""
    return [lift for lift in _working(exercise) if lift.get("setType") != "drop_set"]


def _reps(lift):
    """The weaker side decides."""
    return min(lift["reps"], lift["repsRight"]) if lift.get("repsRight") else lift["reps"]


def _best(exercise):
    # Epley, as in coach_tools. Past 12 reps it says little about strength, so those count as 12.
    return max(_straight(exercise), key=lambda lift: (lift["weight"] * (1 + min(_reps(lift), 12) / 30), _reps(lift)), default=None)


def _strength(lift):
    return lift["weight"] * (1 + min(_reps(lift), 12) / 30) or _reps(lift)


def _set(lift):
    return f"{lift['weight']:g} kg × {_reps(lift)}" if lift["weight"] else f"{_reps(lift)} reps"


def _next(exercise):
    """Add reps up to the top of the range on every set, then weight."""
    sets, name = _straight(exercise), exercise["name"]
    if not sets:
        return None
    side = " each side" if any(lift.get("repsRight") for lift in sets) else ""
    if not any(lift["weight"] for lift in sets):
        most = max(map(_reps, sets))
        if most >= 20:
            return f"{name}: add a little weight or a harder version. {most} reps is past the useful range."
        return f"{name}: aim for {most + 1} reps{side} or more."
    low, high = 8, 15 if ISOLATION.search(name) else 12
    handled = [lift["weight"] for lift in sets if _reps(lift) >= low]
    weight = max(handled) if handled else min(lift["weight"] for lift in sets)
    done = [_reps(lift) for lift in sets if lift["weight"] == weight]
    if weight and len(done) >= 2 and min(done) >= high:
        weight += 10 if weight >= 100 else 5 if weight >= 20 else 2.5
        return f"{name}: go up to about {weight:g} kg for {low} reps{side} or more."
    return f"{name}: {weight:g} kg for {low}–{high} reps{side}."


def _slips(exercise):
    """What went wrong between the sets of one exercise, if anything."""
    sets, name = _straight(exercise), exercise["name"]
    for before, after in pairwise(sets):
        if before["weight"] and after["weight"] >= 1.25 * before["weight"] and _reps(after) <= 0.6 * _reps(before):
            return f"{name}: {before['weight']:g} to {after['weight']:g} kg was a big jump. Reps fell from {_reps(before)} to {_reps(after)}."
    for weight in sorted({lift["weight"] for lift in sets}, reverse=True):
        same = [lift for lift in sets if lift["weight"] == weight]
        reps = [_reps(lift) for lift in same]
        if min(reps) <= 0.7 * reps[0]:
            rests = [lift["restSeconds"] for lift in same[:-1] if lift.get("restSeconds")]
            rest = round(mean(rests)) if rests else 0
            told = f" You rested about {rest // 60}:{rest % 60:02} between them." if rest else ""
            load = f" at {weight:g} kg" if weight else ""
            wanted = " Rest 2–3 minutes." if not ISOLATION.search(name) else " Rest at least 90 seconds."
            return f"{name}: reps fell from {reps[0]} to {min(reps)}{load}.{told}" + (wanted if not rest or rest < 120 else " Stop a rep or two before failure.")
    return None


def _count(workouts):
    """Working sets for each muscle."""
    result = {}
    for workout in workouts:
        for exercise in workout.get("exercises") or []:
            if group := muscle(exercise["name"]):
                result[group] = result.get(group, 0) + len(_working(exercise))
    return result


def strain(days):
    """How far the last day's sleep, HRV and resting heart rate are off this person's own normal: 0 is fine, 3 or more is bad.
    With the reasons in words. None when nothing was recorded."""
    day, before, lines, worn = days[-1], days[:-1], [], 0
    if all(day.get(key) is None for key in ("sleep", "hrv", "restingHeartRate")):
        return None, []

    def normal(key):
        values = [item[key] for item in before if item.get(key) is not None]
        return mean(values) if day.get(key) is not None and len(values) >= 4 else None

    if (usual := normal("hrv")) and day["hrv"] <= 0.85 * usual:
        worn += 1
        lines.append(f"HRV was {day['hrv']:.0f} ms, below your usual {usual:.0f}.")
    if (usual := normal("restingHeartRate")) and day["restingHeartRate"] >= usual + 4:
        worn += 1
        lines.append(f"Resting heart rate was {day['restingHeartRate']:.0f} bpm, above your usual {usual:.0f}.")
    if day.get("sleep") is not None and day["sleep"] < 420:
        worn += (day["sleep"] < 360) + (day["sleep"] < 300)
        lines.append(f"You slept {hours(day['sleep'])}. Aim for 7 to 8 hours.")
    return worn, lines


def _body(days, today):
    """Recovery and food on the day, against this person's own normal and target. Also whether they were worn down."""
    day = days[-1]
    worn, lines = strain(days)
    wanted = day.get("targets") or {}
    for key, label, unit in (("protein", "Protein", "g"), ("calories", "Calories", "kcal")):
        eaten, goal = day.get(key), wanted.get(key)
        if eaten is None or not goal:
            continue
        if day["date"] == today:
            if eaten < goal:
                lines.append(f"{label} so far: {eaten:,.0f} of {goal:,.0f} {unit}.")
        elif eaten < 0.9 * goal:
            lines.append(f"{label} came to {eaten:,.0f} of {goal:,.0f} {unit}.")
    if day["date"] != today and day.get("calories") is None:
        lines.append("No food was logged that day.")
    return lines, (worn or 0) >= 2


def analyse(workout, earlier, week, days, today):
    """Sections of ready-to-read lines. `earlier` is newest first; `week` is the 7 days up to and with this one."""
    exercises = [item for item in workout.get("exercises") or [] if item["sets"]]
    good, improve, compared = [], [], False
    for exercise in exercises:
        best = _best(exercise)
        past = [found for item in earlier for other in item.get("exercises") or []
                if other["name"].casefold() == exercise["name"].casefold() and (found := _best(other))
                # Reps with and without added weight cannot be compared.
                and best and bool(found["weight"]) == bool(best["weight"])]
        if past:
            compared = True
            now, last = _strength(best), _strength(past[0])
            if now > max(map(_strength, past)):
                good.append(f"{exercise['name']}: new best, {_set(best)}. Last time {_set(past[0])}.")
            elif now > last:
                good.append(f"{exercise['name']}: up from {_set(past[0])} to {_set(best)}.")
            elif now < 0.95 * last:
                improve.append(f"{exercise['name']}: down from {_set(past[0])} to {_set(best)}.")
        if slip := _slips(exercise):
            improve.append(slip)
    loaded = [(best, item["name"]) for item in exercises if (best := _best(item)) and best["weight"]]
    if loaded and not good:
        best, name = max(loaded, key=lambda pair: _strength(pair[0]))
        good.append(f"Heaviest work: {name}, {_set(best)}.")
    if exercises and not compared:
        good.append("First time these exercises are logged. Next time they are compared with today.")

    session, total = _count([workout]), _count(week)
    for group, sets in session.items():
        if sets > 10:
            improve.append(f"{sets} sets for {group} in one session is a lot. 6 to 10 good ones are usually enough.")
    if "quadriceps" in session and total["quadriceps"] >= 2 * total.get("hamstrings", 0):
        improve.append(f"Hamstrings got {total.get('hamstrings', 0)} sets this week against {total['quadriceps']} for quadriceps. Add Romanian deadlifts.")

    lines, worn = _body(days, today)
    steps = [text for exercise in exercises if (text := _next(exercise))]
    if any("–" in text for text in steps):
        steps.append("Add weight once every set reaches the higher number.")
    if worn:
        steps.insert(0, "You were more tired than usual. If that has not changed, take the next session easier.")
    volume = sum(lift["weight"] * (lift["reps"] + (lift.get("repsRight") or 0)) for item in exercises for lift in item["sets"])
    facts = [f"{sum(len(_working(item)) for item in exercises)} working sets"]
    if volume:
        facts.append(f"{volume:,.0f} kg lifted")
    if workout.get("duration"):
        facts.append(hours(workout["duration"]))
    return {"summary": " · ".join(facts), "sections": [{"title": title, "lines": found} for title, found in (
        ("Went well", good),
        ("To improve", improve),
        ("Next time", steps),
        ("Recovery and food", lines),
        ("Sets this week", [", ".join(f"{group} {sets}" for group, sets in sorted(total.items(), key=lambda pair: -pair[1]))] if total else []),
    ) if found]}


SPLITS = "Each kilometre"


def _pace(seconds):
    whole = round(seconds)
    return f"{whole // 60}:{whole % 60:02d} /km"


def _metres(one, other):
    lat, other_lat = radians(one[0]), radians(other[0])
    across = sin((other_lat - lat) / 2) ** 2 + cos(lat) * cos(other_lat) * sin(radians(other[1] - one[1]) / 2) ** 2
    return 2 * 6371000 * asin(sqrt(across))


def _splits(workout):
    """Pace and heart rate for each kilometre of a GPS track; the last may be shorter."""
    points = [point for point in workout.get("route") or [] if len(point) >= 3]
    legs = [(_metres(one, other), other) for one, other in pairwise(points)]
    tracked, recorded = sum(length for length, _ in legs), (workout.get("activityData") or {}).get("distanceKm")
    if tracked < 500 or not recorded:
        return []
    # The thinned track cuts corners; the recorded distance is the right one.
    scale, lines, began, start, gone, beats = float(recorded) * 1000 / tracked, [], points[0][2], 0, 0, []
    for index, (length, point) in enumerate(legs):
        gone += length * scale
        if len(point) >= 4 and point[3]:
            beats.append(point[3])
        if gone - start >= 1000 or (index == len(legs) - 1 and gone - start >= 200):
            part = gone - start
            name = f"Km {len(lines) + 1}" if part >= 1000 else f"Last {part:.0f} m"
            lines.append(f"{name}: {_pace((point[2] - began) / part * 1000)}" + (f" at {mean(beats):.0f} bpm" if beats else ""))
            began, start, beats = point[2], gone, []
    return lines


def _figures(workout):
    extra = workout.get("activityData") or {}
    minutes = workout.get("duration")
    pace = extra.get("averagePace")
    return [text for text in (
        f"{float(extra['distanceKm']):.2f} km" if extra.get("distanceKm") else "",
        hours(minutes) if minutes else "",
        f"{pace} /km" if pace else "",
        f"{extra['averageHeartRate']} bpm" if extra.get("averageHeartRate") else "",
        f"{extra['calories']} kcal" if extra.get("calories") else "",
    ) if text]


def _session(workout, earlier, week, days, today, age):
    """The same for a workout without exercises, such as a run: its figures beside the ones before it."""
    extra, kind = workout.get("activityData") or {}, workout.get("activityType") or "strength"
    same = [item for item in earlier if (item.get("activityType") or "strength") == kind and (item.get("duration") or 0) >= 5]
    effort, beats, top = [], extra.get("averageHeartRate"), extra.get("maxHeartRate")
    if beats:
        share = f", {100 * float(beats) / (220 - age):.0f}% of the maximum estimated from your age" if age else ""
        effort.append(f"Average heart rate {beats} bpm{share}." + (f" It peaked at {top} bpm." if top else ""))
    if extra.get("elevationM"):
        effort.append(f"Climbed {extra['elevationM']} m.")
    if kind == "strength":
        effort.append("Its exercises were not logged, so the sets cannot be reviewed.")
    before = [f"{item['date']}: {' · '.join(_figures(item))}" for item in same[:3]] if kind != "custom" else []
    if kind != "custom" and not before:
        before = ["This is the first one logged."]
    this_week = [item for item in week if (item.get("activityType") or "strength") == kind and (item.get("duration") or 0) >= 5]
    km = sum(float((item.get("activityData") or {}).get("distanceKm") or 0) for item in this_week)
    lines, _ = _body(days, today)
    return {"summary": " · ".join(_figures(workout)) or "No figures were recorded.", "sections": [{"title": title, "lines": found} for title, found in (
        ("Effort", effort),
        (SPLITS, _splits(workout)),
        ("Times before", before),
        ("Recovery and food", lines),
        ("The 7 days up to this", [f"{len(this_week)} of these" + (f", {km:.1f} km in all" if km else "") + "."] if kind != "custom" else []),
    ) if found]}


def for_workout(conn, row, tz):
    """The review of one stored workout. Needs the write lock, as daily totals are cached."""
    logs = db.logs.c
    others = conn.execute(select(logs.id, logs.date, logs.data).where(
        logs.kind == "workouts", logs.date <= row.date, logs.id != row.id,
    ).order_by(logs.date.desc(), logs.id.desc())).all()
    stored = conn.scalar(select(db.goals.c.data).where(db.goals.c.id == 1)) or {}
    known = (
        row.data,
        [item.data for item in others if item.date < row.date],
        [row.data, *(item.data for item in others if item.date > row.date - timedelta(days=7))],
        targets.per_day(conn, history(conn, row.date, tz, 15), stored),
        datetime.now(tz).date().isoformat(),
    )
    return analyse(*known) if row.data.get("exercises") else _session(*known, stored.get("age"))


def as_text(found):
    return "\n\n".join([found["summary"], *("\n".join([part["title"], *part["lines"]]) for part in found["sections"])])
