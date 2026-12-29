"""Daily intake worked out from body weight, the goal and the day's workouts."""

from collections import defaultdict
from datetime import date

from sqlalchemy import select

from analytics import latest_weight
from db import logs

# kcal added to maintenance, and grams of protein per kg of body weight.
PLANS = {
    "lose_weight": (-500, 2.0),
    "maintain": (0, 1.6),
    "build_muscle": (250, 1.8),
    "gain_weight": (400, 1.6),
}
# Most a strength session may count for, in kcal per kg an hour. Bands read lifting high: the heart
# stays fast between sets. The Compendium of Physical Activities has 3.5 for 8-15 reps, 6 for vigorous.
# ponytail: one figure for everyone; raise or lower it if weight does not follow the goal.
STRENGTH_CAP = 5


def resting_energy(weight, height=None, age=None, sex=None):
    """Mifflin-St Jeor; a flat 24 kcal per kg until height, age and sex are all known."""
    if not (height and age and sex):
        return 24 * weight
    return 10 * weight + 6.25 * height - 5 * age + (5 if sex == "male" else -161)


def calculate(weight, goal_type, burned=0, target_weight=None, height=None, age=None, sex=None):
    """One day's intake: resting energy, everyday movement, what workouts burned, and the goal."""
    resting = resting_energy(weight, height, age, sex)
    maintenance = 1.2 * resting + burned
    change, protein_per_kg = PLANS[goal_type]
    calories = round(max(resting, maintenance + change) / 10) * 10
    # While losing, protein follows the weight being aimed for when that is lower.
    basis = min(weight, target_weight or weight) if goal_type == "lose_weight" else weight
    protein = round(protein_per_kg * basis)
    fat = round(calories * 0.25 / 9)
    return {"calories": calories, "protein": protein, "fat": fat,
            "carbs": max(0, round((calories - protein * 4 - fat * 9) / 4))}


def _intake(stored, weight, burned=0):
    return calculate(weight, stored["goalType"], burned, stored.get("targetWeight"),
                     stored.get("heightCm"), stored.get("age"), stored.get("sex"))


def apply(conn, stored):
    """Stored goals with the base intake filled in, once a goal type and a weight are known."""
    weight = latest_weight(conn)
    if stored.get("goalType") not in PLANS or not weight:
        return {**stored, "currentWeight": weight}
    return {**stored, **_intake(stored, weight), "currentWeight": weight}


def _burned(workout, weight, per_minute):
    """What one workout burned beyond resting, which the base already has."""
    calories = float((workout.get("activityData") or {}).get("calories") or 0)
    minutes = workout.get("duration") or 0
    if minutes and workout.get("activityType", "strength") == "strength":
        calories = min(calories, STRENGTH_CAP * weight * minutes / 60)
    return max(0, calories - per_minute * minutes)


def per_day(conn, days, stored):
    """Give each day the base intake plus what its workouts burned. Worked out on reading, never cached."""
    known = stored.get("goalType") in PLANS
    trained = defaultdict(list)
    if known and days:
        for row in conn.execute(select(logs.c.date, logs.c.data).where(
            logs.c.kind == "workouts",
            logs.c.date.between(date.fromisoformat(days[0]["date"]), date.fromisoformat(days[-1]["date"])))):
            trained[row.date.isoformat()].append(row.data)
    for day in days:
        day["targets"] = None
        if not known or not day.get("weight"):
            continue
        per_minute = resting_energy(day["weight"], stored.get("heightCm"), stored.get("age"), stored.get("sex")) / 1440
        burned = sum(_burned(item, day["weight"], per_minute) for item in trained[day["date"]])
        # The band's total for the day is the ceiling, so two records of one session cannot count twice.
        if day.get("activeCalories") is not None:
            burned = min(burned, day["activeCalories"])
        day["targets"] = _intake(stored, day["weight"], burned)
        # So the app can say why a goal went up.
        day["targets"]["workoutCalories"] = day["targets"]["calories"] - _intake(stored, day["weight"])["calories"]
    return days
