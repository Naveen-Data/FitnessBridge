"""How someone has slept: last night, the last 7 nights against the 7 before, and the last 30. The numbers are worked
out here, so the AI coach only has to explain them."""

from datetime import timedelta
from statistics import mean, pstdev

from sqlalchemy import select

from analytics import history, hours, sleep_bounds, sleep_by_day
from db import samples

ENOUGH = 4  # nights, before an average is compared
NAP_GAP = timedelta(hours=2)  # awake this long, and what follows is another sleep
AMOUNTS = (("sleep", "asleep"), ("deep", "deep"), ("rem", "REM"), ("core", "light"), ("awake", "awake"))
BODY = (("hrv", "HRV", "ms"), ("restingHeartRate", "resting heart rate", "bpm"))


def _main_sleep(rows):
    """When the longest sleep of a night began and ended, so that a nap does not move bedtime."""
    blocks = []
    for row in sorted((row for row in rows if row.stage != "awake"), key=lambda row: row.start):
        if blocks and row.start - blocks[-1][1] < NAP_GAP:
            blocks[-1][1] = max(blocks[-1][1], row.end)
        else:
            blocks.append([row.start, row.end])
    return max(blocks, key=lambda block: block[1] - block[0], default=None)


def _clock(minutes):
    whole = (int(minutes + 0.5) + 18 * 60) % (24 * 60)
    return f"{whole // 60:02d}:{whole % 60:02d}"


def _nights(conn, last, tz):
    """The 30 nights up to and including one, oldest first. Times are minutes after 6 PM, when a night begins."""
    first = last - timedelta(days=29)
    rows = conn.execute(select(samples).where(
        samples.c.metric == "sleep", samples.c.start >= sleep_bounds(first, tz)[0], samples.c.start < sleep_bounds(last, tz)[1],
    ))
    slept, nights = dict(sleep_by_day(rows, tz)), []
    for day in history(conn, last, tz, 30):
        night = {"date": day["date"], "sleep": day.get("sleep"), **(day.get("stages") or {}), **{key: day.get(key) for key, *_ in BODY}}
        date = last - timedelta(days=29 - len(nights))
        if times := _main_sleep(slept.get(date, [])):
            for key, moment in zip(("bed", "up"), times, strict=True):
                local = moment.astimezone(tz)
                night[key] = (local.hour * 60 + local.minute - 18 * 60) % (24 * 60)
        nights.append(night)
    return nights


def _average(nights, key):
    values = [night[key] for night in nights if night.get(key) is not None]
    return mean(values) if values else None


def _words(night):
    """One night, or the averages of several, ready to read."""
    found = {label: hours(night[key]) for key, label in AMOUNTS if night.get(key) is not None}
    found |= {label: _clock(night[key]) for key, label in (("bed", "fell asleep"), ("up", "woke up")) if night.get(key) is not None}
    return found | {label: f"{night[key]:.0f} {unit}" for key, label, unit in BODY if night.get(key) is not None}


def _period(nights):
    slept = [night for night in nights if night["sleep"] is not None]
    average = {key: _average(slept, key) for key in (*(key for key, _ in AMOUNTS), "bed", "up", *(key for key, *_ in BODY))}
    found = {"nights recorded": f"{len(slept)} of {len(nights)}", **_words(average)}
    beds = [night["bed"] for night in slept if "bed" in night]
    if len(beds) >= ENOUGH:
        found["bedtime usually varies by"] = hours(pstdev(beds))
    return found, average, slept


def _findings(week, now, before, past):
    """What stands out in the last 7 nights."""
    lines = []
    if len(week) < ENOUGH:
        return [f"Only {len(week)} of the last 7 nights {'has' if len(week) == 1 else 'have'} a record, too few to compare."]
    short = sum(night["sleep"] < 420 for night in week)
    lines.append(f"{short} of {len(week)} nights were under 7h." if short else f"All {len(week)} nights reached 7h.")
    beds = [night["bed"] for night in week if "bed" in night]
    if len(beds) >= ENOUGH and pstdev(beds) >= 60:
        lines.append(f"Bedtime was irregular, from {_clock(min(beds))} to {_clock(max(beds))}.")
    if len(past) < ENOUGH:
        return [*lines, f"Only {len(past)} of the 7 nights before {'has' if len(past) == 1 else 'have'} a record, too few to compare with."]

    def change(key):
        return now[key] - before[key] if None not in (now[key], before[key]) else 0

    for key, least, words in (
        ("sleep", 15, "Slept {} {} a night than in the 7 nights before."), ("deep", 10, "Deep sleep was {} {} a night."),
        ("rem", 15, "REM sleep was {} {} a night."), ("awake", 10, "Time awake was {} {} a night."),
    ):
        if abs(moved := change(key)) >= least:
            lines.append(words.format(hours(abs(moved)), "more" if moved > 0 else "less"))
    for key, name in (("bed", "Fell asleep"), ("up", "Woke up")):
        if abs(moved := change(key)) >= 20:
            lines.append(f"{name} {hours(abs(moved))} {'later' if moved > 0 else 'earlier'} on average.")
    if before["hrv"] and abs(moved := change("hrv")) >= 0.1 * before["hrv"]:
        lines.append(f"HRV was {abs(moved):.0f} ms {'higher' if moved > 0 else 'lower'}.")
    if abs(moved := change("restingHeartRate")) >= 3:
        lines.append(f"Resting heart rate was {abs(moved):.0f} bpm {'higher' if moved > 0 else 'lower'}.")
    return lines if len(lines) > 1 else [*lines, "Little changed from the 7 nights before."]


def review(conn, last, tz):
    """Needs the write lock, as daily totals are cached."""
    nights = _nights(conn, last, tz)
    week, now, recorded = _period(nights[-7:])
    earlier, before, past = _period(nights[-14:-7])
    latest = nights[-1]
    return {
        "night": {"woke up on": latest["date"], **(_words(latest) if latest["sleep"] is not None else {"note": "No sleep was recorded."})},
        "last 7 nights, averages": week, "the 7 nights before, averages": earlier, "last 30 nights, averages": _period(nights)[0],
        "what stands out": _findings(recorded, now, before, past),
        "each night": {night["date"]: ", ".join(f"{key} {value}" for key, value in _words(night).items()) for night in nights[-14:] if night["sleep"] is not None},
    }
