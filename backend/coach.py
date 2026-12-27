import os
from statistics import mean

import httpx

sections = {
    "recovery": (
        ("sleep", "min asleep"),
        ("hrv", "ms HRV"),
        ("restingHeartRate", "bpm resting"),
    ),
    "nutrition": (
        ("calories", "kcal logged"),
        ("protein", "g protein"),
        ("carbs", "g carbs"),
        ("fat", "g fat"),
    ),
    "training": (
        ("steps", "steps"),
        ("activeCalories", "estimated active kcal"),
        ("volume", "kg lifted"),
    ),
    "weight": (("weight", "kg body weight"),),
}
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


def report(days, goals, period, message="", topic=None):
    prompt = message.lower()
    window = 7 if period == "weekly" or "week" in prompt else 1
    topics = [topic] if topic in sections else [
        key for key, words in keywords.items() if any(w in prompt for w in words)
    ] or list(sections)
    lines = [
        "Weekly averages per recorded day" if window == 7 else "Today’s recorded values"
    ]
    missing = []
    for selected_topic in topics:
        facts = []
        for key, label in sections[selected_topic]:
            values = [r[key] for r in days[-window:] if r[key] is not None]
            baseline = [
                r[key] for r in days[-window - 7 : -window] if r[key] is not None
            ]
            if not values:
                missing.append(label)
                continue
            current = mean(values)
            info = f"{round(current, 1):g} {label}"
            if window == 7:
                info += f" ({len(values)}/7 days)"
            if len(baseline) >= 4 and (window == 1 or len(values) >= 4):
                info += f", previous baseline {round(mean(baseline), 1):g}"
            else:
                info += ", insufficient baseline"
            if goals.get(key):
                info += f", goal {goals[key]:g}"
            facts.append(info)
        if facts:
            lines.append(". ".join(facts) + ".")
            if selected_topic == "training":
                lines.append(
                    "Compare the same lifts before adding load. Progress only if form and recovery feel good."
                )
            elif selected_topic == "nutrition":
                lines.append(
                    "Check for unlogged meals before adjusting your lean-bulk intake."
                )
            elif selected_topic == "weight":
                lines.append("Use weekly weight averages to assess your lean bulk.")
            else:
                lines.append(
                    "Check how you feel before using recovery estimates to plan intensity."
                )
    if missing:
        lines.append("No records for " + ", ".join(missing) + ".")
    if len(lines) == 2 and missing:
        lines.append("Sync or log data before drawing conclusions.")
    return "\n".join(lines)


def answer(summary, system_prompt=None, question=""):
    if os.getenv("COACH_EXTERNAL") != "true":
        return {"text": summary}
    try:
        url = os.environ["COACH_URL"]
        if not url.startswith("https://"):
            raise ValueError()
        response = httpx.post(
            url,
            timeout=12,
            headers={"Authorization": "Bearer " + os.environ["COACH_KEY"]},
            json={
                "model": os.environ["COACH_MODEL"],
                "messages": [
                    {
                        "role": "system",
                        "content": system_prompt or "Briefly explain these lean-bulk facts and optionally suggest conservative next steps. Use only supplied facts. Never diagnose or prescribe. Wearable data is approximate. Mention missing data.",
                    },
                    {
                        "role": "user",
                        "content": f"Question: {question}\n\nFitnessBridge facts:\n{summary}"
                        if question
                        else summary,
                    },
                ],
            },
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        if isinstance(content, str) and content.strip():
            return {"text": content}
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        pass
    return {"text": "External coach unavailable. Local analysis follows.\n" + summary}
