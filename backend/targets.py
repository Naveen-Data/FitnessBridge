"""Daily intake worked out from body weight, recent activity and the goal."""

from datetime import date, timedelta
from statistics import mean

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


def resting_energy(weight, height=None, age=None, sex=None):
    """Mifflin-St Jeor; a flat 24 kcal per kg until height, age and sex are all known."""
    if not (height and age and sex):
        return 24 * weight
    return 10 * weight + 6.25 * height - 5 * age + (5 if sex == "male" else -161)


def calculate(weight, goal_type, active=None, target_weight=None, height=None, age=None, sex=None):
    resting = resting_energy(weight, height, age, sex)
    maintenance = resting + (active if active is not None else 0.4 * resting)
    change, protein_per_kg = PLANS[goal_type]
    calories = round(max(resting, maintenance + change) / 10) * 10
    # While losing, protein follows the weight being aimed for when that is lower.
    basis = min(weight, target_weight or weight) if goal_type == "lose_weight" else weight
    protein = round(protein_per_kg * basis)
    fat = round(calories * 0.25 / 9)
    return {"calories": calories, "protein": protein, "fat": fat,
            "carbs": max(0, round((calories - protein * 4 - fat * 9) / 4))}


def apply(conn, stored, today=None):
    """Stored goals with the intake filled in, once a goal type and a weight are known."""
    weight = latest_weight(conn)
    if stored.get("goalType") not in PLANS or not weight:
        return {**stored, "currentWeight": weight}
    today = today or date.today()
    rows = conn.scalars(select(logs.c.data).where(
        logs.c.kind == "zepp_steps", logs.c.date < today, logs.c.date >= today - timedelta(days=14)))
    burned = [row["calories"] for row in rows if row.get("calories")]
    intake = calculate(weight, stored["goalType"], mean(burned) if burned else None, stored.get("targetWeight"),
                       stored.get("heightCm"), stored.get("age"), stored.get("sex"))
    return {**stored, **intake, "currentWeight": weight}
