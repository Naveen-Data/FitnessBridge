from statistics import mean

import ai
from analytics import hours

# Metric, label, unit.
sections = {
    "recovery": (
        ("sleep", "Sleep", ""),
        ("hrv", "HRV", "ms"),
        ("restingHeartRate", "Resting heart rate", "bpm"),
    ),
    "nutrition": (
        ("calories", "Calories", "kcal"),
        ("protein", "Protein", "g"),
        ("carbs", "Carbs", "g"),
        ("fat", "Fat", "g"),
    ),
    "training": (
        ("steps", "Steps", ""),
        ("activeCalories", "Active calories", "kcal"),
        ("volume", "Weight lifted", "kg"),
    ),
    "weight": (("weight", "Body weight", "kg"),),
}
# These grow through the day, so a day in progress is not compared with full ones.
GROWING = {"calories", "protein", "carbs", "fat", "steps", "activeCalories", "volume"}
keywords = {
    "nutrition": (
        "meal",
        "calor",
        "nutrition",
        "food",
        "protein",
        "macro",
        "fat",
        "carb",
    ),
    "recovery": ("sleep", "tired", "hrv", "rest", "recover", "heart"),
    "training": (
        "gym",
        "train",
        "workout",
        "lift",
        "steps",
        "exercise",
        "activity",
        "volume",
    ),
    "weight": ("weight", "gain", "bulk"),
}


def amount(key, value, unit=""):
    if key == "sleep":
        return hours(value)
    number = f"{value:,.1f}".removesuffix(".0") if key == "weight" else f"{int(value + 0.5):,}"  # halves go up, as in the app
    return f"{number} {unit}".strip()


def review(days, goals, period, topics):
    """One section per topic, with every number ready to show."""
    weekly = period == "weekly"
    window = 7 if weekly else 1
    current, before = days[-window:], days[-window - 7 : -window]
    result = []
    for topic in topics:
        rows, missing = [], []
        for key, label, unit in sections[topic]:
            recorded = [day for day in current if day.get(key) is not None]
            if not recorded:
                missing.append(label if label == "HRV" else label.lower())
                continue
            value = mean(day[key] for day in recorded)
            row = {"key": key, "label": label, "value": amount(key, value, unit), "days": len(recorded)}
            row["trend"] = [day.get(key) for day in days[-7:]]  # the app draws these as small bars
            earlier = [day[key] for day in before if day.get(key) is not None]
            if len(earlier) >= 4 and (len(recorded) >= 4 if weekly else key not in GROWING):
                change = value - mean(earlier)
                size = amount(key, abs(change), unit)
                row["change"] = "same" if size == amount(key, 0, unit) else ("↑ " if change > 0 else "↓ ") + size.removeprefix("0h ")
            # Each day has its own target, so the average is held against the same days.
            wanted = [(day.get("targets") or goals).get(key) for day in recorded]
            if all(wanted):
                row |= {"goal": amount(key, mean(wanted), unit), "share": round(value / mean(wanted), 3)}
            rows.append(row)
        section = {"title": topic.capitalize(), "rows": rows, "days": max((row["days"] for row in rows), default=0)}
        notes = []
        if missing:
            notes.append("No records for " + ", ".join(missing) + ".")
        if topic == "nutrition" and weekly and 0 < section["days"] < 5:
            notes.append("Log more days for a truer average.")
        if notes:
            section["note"] = " ".join(notes)
        result.append(section)
    return result


def caption(period):
    if period == "weekly":
        return "Daily averages for the last 7 days. Arrows compare with the 7 days before."
    return "Today so far. Arrows compare with your average for the last 7 days."


def as_text(found, period):
    """The same review as plain lines, for the AI coach and older apps."""
    blocks = [caption(period)]
    for section in found:
        lines = [section["title"] + (f" ({section['days']} of 7 days)" if period == "weekly" and section["days"] else "")]
        for row in section["rows"]:
            line = f"{row['label']}: {row['value']}"
            if "goal" in row:
                line += f" of {row['goal']}"
            if "change" in row:
                line += f" ({row['change']})"
            if period == "weekly" and row["days"] != section["days"]:
                line += f", {row['days']} of 7 days"
            lines.append(line)
        if "note" in section:
            lines.append(section["note"])
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def comment(summary):
    """A short AI remark on a report, or what went wrong. None while AI is off."""
    if not ai.enabled():
        return None
    try:
        return ai.ask(
            "You are the coach in a fitness app. In two or three short sentences, say what stands out in these "
            "numbers and give one practical suggestion. The numbers are shown below your text, so do not list them. "
            "Use only what is given. An unlogged day is not a day without food. Do not diagnose. Plain text, no markdown.",
            [{"role": "user", "content": summary}],
            name="Report comment",
        )
    except ai.AIError as exc:
        return str(exc)
