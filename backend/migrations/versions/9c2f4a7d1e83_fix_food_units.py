"""Correct saved Open Food Facts micronutrients and USDA branded values.

Open Food Facts grams were stored as milligrams or micrograms, and USDA branded
values that were already per 100 g were scaled again by the serving size.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "9c2f4a7d1e83"
down_revision: str | None = "4b7653aa3b36"
branch_labels: str | None = None
depends_on: str | None = None

OFF_SCALE = {"calciumMg": 1000, "ironMg": 1000, "vitaminCMg": 1000, "folateMcg": 1_000_000}
MACROS = {"calories": "caloriesKcal", "protein": "proteinG", "carbs": "carbsG", "fat": "fatG", "fiber": "fiberG"}

foods = sa.table(
    "nutrition_food", sa.column("id", sa.BigInteger), sa.column("provider", sa.String),
    sa.column("source_id", sa.String), sa.column("serving_g", sa.Float),
    sa.column("nutrients", postgresql.JSONB), sa.column("data", postgresql.JSONB),
)
logs = sa.table(
    "logs", sa.column("id", sa.BigInteger), sa.column("kind", sa.String), sa.column("data", postgresql.JSONB),
)
summaries = sa.table("summaries", sa.column("date", sa.Date))


def corrected(profile, provider, branded_serving):
    """The right per-100 g profile for one stored under the old rules."""
    micros = dict(profile.get("micronutrients") or {})
    if provider == "open_food_facts":
        micros = {key: round(value * OFF_SCALE.get(key, 1), 4) for key, value in micros.items()}
        return {**profile, "micronutrients": micros}
    if provider == "usda" and branded_serving:
        undo = branded_serving / 100
        fixed = {key: None if profile.get(key) is None else round(profile[key] * undo, 4) for key in MACROS.values()}
        return {**profile, **fixed, "micronutrients": {key: round(value * undo, 4) for key, value in micros.items()}}
    return profile


def fix(conn):
    servings = {}
    for row in conn.execute(sa.select(foods).where(foods.c.provider.in_(["usda", "open_food_facts"]))).all():
        serving = row.serving_g if row.provider == "usda" and (row.data or {}).get("dataType") == "Branded" else None
        servings[row.provider, row.source_id] = serving
        fixed = corrected(row.nutrients, row.provider, serving)
        if fixed != row.nutrients:
            conn.execute(foods.update().where(foods.c.id == row.id).values(nutrients=fixed))

    for row in conn.execute(sa.select(logs).where(logs.c.kind == "nutrition")).all():
        ingredients, changed = [], False
        for item in row.data.get("ingredients") or []:
            profile = item.get("nutrientsPer100g")
            if profile:
                source = item.get("source")
                fixed = corrected(profile, source, servings.get((source, item.get("sourceId"))))
                changed = changed or fixed != profile
                item = {**item, "nutrientsPer100g": fixed}
            ingredients.append(item)
        if not changed:
            continue
        data = {**row.data, "ingredients": ingredients}
        profiles = [item.get("nutrientsPer100g") for item in ingredients]
        if all(profiles):
            for field, key in MACROS.items():
                if all(profile.get(key) is not None for profile in profiles):
                    data[field] = round(sum(i["quantity"] * i["nutrientsPer100g"][key] / 100 for i in ingredients), 2)
            shared = set.intersection(*(set(profile.get("micronutrients") or {}) for profile in profiles))
            data["micronutrients"] = {
                key: round(sum(i["quantity"] * i["nutrientsPer100g"]["micronutrients"][key] / 100 for i in ingredients), 2)
                for key in shared
            }
        conn.execute(logs.update().where(logs.c.id == row.id).values(data=data))
    conn.execute(summaries.delete())


def upgrade() -> None:
    fix(op.get_bind())


def downgrade() -> None:
    # The wrong values are not worth restoring; the deploy script's dump keeps them.
    pass
