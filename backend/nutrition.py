import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

import db

USDA_URL = "https://api.nal.usda.gov/fdc/v1/foods/search"
OFF_URL = "https://search.openfoodfacts.org/search"
USER_AGENT = "FitnessBridge/0.1 (nutrition lookup)"


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _profile(**values):
    nutrients = {
        "caloriesKcal": values.get("caloriesKcal"),
        "proteinG": values.get("proteinG"),
        "carbsG": values.get("carbsG"),
        "fatG": values.get("fatG"),
        "fiberG": values.get("fiberG"),
    }
    nutrients["micronutrients"] = {
        key: value
        for key, value in values.items()
        if key not in nutrients and value is not None
    }
    return nutrients


def _usda_profile(food):
    values = {}
    ids = {
        1008: "caloriesKcal",
        2047: "caloriesKcal",
        1003: "proteinG",
        1005: "carbsG",
        1004: "fatG",
        1079: "fiberG",
        1093: "sodiumMg",
        1087: "calciumMg",
        1089: "ironMg",
        1162: "vitaminCMg",
        1177: "folateMcg",
    }
    for nutrient in food.get("foodNutrients", []):
        key = ids.get(nutrient.get("nutrientId"))
        value = _number(nutrient.get("value"))
        if key and value is not None:
            values[key] = value

    # FDC search results are already per 100 g, branded foods included.
    unit = str(food.get("servingSizeUnit") or "").lower()
    serving_g = _number(food.get("servingSize")) if unit in {"g", "grm", "gram", "grams"} else None
    return _profile(**values), serving_g, "per_100g"


def search_usda(query, api_key):
    response = httpx.post(
        USDA_URL,
        params={"api_key": api_key},
        json={"query": query, "pageSize": 8},
        headers={"User-Agent": USER_AGENT},
        timeout=8,
    )
    response.raise_for_status()
    foods = response.json().get("foods", [])
    results = []
    for food in foods:
        name = str(food.get("description") or "").strip()
        source_id = str(food.get("fdcId") or "")
        profile, serving_g, basis = _usda_profile(food)
        if not name or not source_id:
            continue
        results.append({
            "provider": "usda",
            "sourceId": source_id,
            "name": name,
            "brand": food.get("brandOwner") or food.get("brandName"),
            "basis": basis,
            "servingG": serving_g,
            "nutrients": profile,
            "data": {"dataType": food.get("dataType")},
        })
    return results


def _off_profile(nutrients):
    values = {
        "caloriesKcal": _number(nutrients.get("energy-kcal_100g")),
        "proteinG": _number(nutrients.get("proteins_100g")),
        "carbsG": _number(nutrients.get("carbohydrates_100g")),
        "fatG": _number(nutrients.get("fat_100g")),
        "fiberG": _number(nutrients.get("fiber_100g")),
    }
    # Open Food Facts reports every mass in grams.
    micros = {}
    for key, field, scale in (
        ("sodiumMg", "sodium_100g", 1000),
        ("calciumMg", "calcium_100g", 1000),
        ("ironMg", "iron_100g", 1000),
        ("vitaminCMg", "vitamin-c_100g", 1000),
        ("folateMcg", "folates_100g", 1_000_000),
    ):
        grams = _number(nutrients.get(field))
        micros[key] = round(grams * scale, 4) if grams is not None else None
    return _profile(**values, **micros)


def search_open_food_facts(query):
    contact = os.getenv("OPENFOODFACTS_CONTACT_EMAIL", "").strip()
    user_agent = f"FitnessBridge/0.1 ({contact})" if contact else USER_AGENT
    params = {
        "page_size": 8,
        "fields": "code,product_name,brands,nutriments,serving_size,serving_quantity",
        "langs": "en",
    }

    def request(search_query):
        response = httpx.get(
            OFF_URL,
            params={**params, "q": search_query},
            headers={"User-Agent": user_agent},
            timeout=8,
        )
        response.raise_for_status()
        return response.json().get("hits", [])

    hits = request(query)
    if not hits:
        # Search-a-licious supports Lucene fuzzy terms. Try these only after an
        # exact search misses, so ordinary searches keep their precise ranking.
        terms = list(dict.fromkeys(re.findall(r"[^\W_]+", query, flags=re.UNICODE)))
        if len(terms) > 1:
            hits = request(" OR ".join(f"{term}~" for term in terms))
    results = []
    for product in hits:
        name = str(product.get("product_name") or "").strip()
        source_id = str(product.get("code") or "").strip()
        nutrients = product.get("nutriments") or {}
        profile = _off_profile(nutrients)
        if not name or not source_id or not any(
            profile.get(key) is not None
            for key in ("caloriesKcal", "proteinG", "carbsG", "fatG")
        ):
            continue
        results.append({
            "provider": "open_food_facts",
            "sourceId": source_id,
            "name": name,
            "brand": _brand(product.get("brands")),
            "basis": "per_100g",
            "servingG": _number(product.get("serving_quantity")),
            "nutrients": profile,
            "data": {"servingSize": product.get("serving_size")},
        })
    return results


def _brand(value):
    """Open Food Facts sends brands as a list; earlier rows saved it as "{a,b}"."""
    if not value:
        return None
    if isinstance(value, str):
        value = value.strip("{}").replace('"', "").split(",")
    return ", ".join(re.sub(r"^[a-z]{2}:", "", str(part).strip()) for part in value)[:240] or None


def _serialize(row):
    return {
        "id": row.id,
        "provider": row.provider,
        "sourceId": row.source_id,
        "name": row.name,
        "brand": _brand(row.brand),
        "basis": row.basis,
        "servingG": row.serving_g,
        "nutrients": row.nutrients,
    }


def _search_local(conn, query):
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    rows = conn.execute(
        select(db.nutrition_content).where(
            db.nutrition_content.c["Dish Name"].ilike(pattern, escape="\\")
        ).order_by(func.length(db.nutrition_content.c["Dish Name"])).limit(10)
    ).mappings()
    results = []
    for index, row in enumerate(rows):
        name = row["Dish Name"]
        profile = _profile(
            caloriesKcal=_number(row["Calories (kcal)"]),
            proteinG=_number(row["Protein (g)"]),
            carbsG=_number(row["Carbohydrates (g)"]),
            fatG=_number(row["Fats (g)"]),
            fiberG=_number(row["Fibre (g)"]),
            sodiumMg=_number(row["Sodium (mg)"]),
            calciumMg=_number(row["Calcium (mg)"]),
            ironMg=_number(row["Iron (mg)"]),
            vitaminCMg=_number(row["Vitamin C (mg)"]),
            folateMcg=_number(row["Folate (µg)"]),
        )
        results.append({
            "id": f"indb:{index}:{name}",
            "provider": "indb",
            "sourceId": name,
            "name": name,
            "brand": None,
            "basis": "per_100g",
            "servingG": 100,
            "nutrients": profile,
        })
    return results


def _search_cached(conn, query):
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        select(db.nutrition_food)
        .where(db.nutrition_food.c.name.ilike(f"%{escaped}%", escape="\\"))
        .order_by(db.nutrition_food.c.id.desc())
        .limit(8)
    )
    return [_serialize(row) for row in rows]


def _cache(conn, result):
    stmt = insert(db.nutrition_food).values(
        provider=result["provider"],
        source_id=result["sourceId"],
        name=result["name"],
        brand=result.get("brand"),
        basis=result.get("basis", "per_100g"),
        serving_g=result.get("servingG"),
        nutrients=result["nutrients"],
        data=result.get("data") or {},
    )
    ident = conn.scalar(
        stmt.on_conflict_do_update(
            constraint="nutrition_food_source_unique",
            set_={
                "name": stmt.excluded.name,
                "brand": stmt.excluded.brand,
                "basis": stmt.excluded.basis,
                "serving_g": stmt.excluded.serving_g,
                "nutrients": stmt.excluded.nutrients,
                "data": stmt.excluded.data,
            },
        ).returning(db.nutrition_food.c.id)
    )
    return {"id": ident, **{key: result.get(key) for key in (
        "provider", "sourceId", "name", "brand", "basis", "servingG", "nutrients"
    )}}


def search(query):
    query = re.sub(r"\s+", " ", query).strip()
    if len(query) < 2 or len(query) > 100:
        return []
    with db.engine.connect() as conn:
        local = _search_local(conn, query)
        cached = _search_cached(conn, query)
        # One word such as "egg" is in many dish names without being any of them: ask the databases too.
        if (local and " " in query) or any(item["provider"] != "custom" for item in cached):
            return [*local, *cached]

    api_key = os.getenv("USDA_FDC_API_KEY") or os.getenv("USDA_API_KEY")
    providers = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        tasks = [executor.submit(search_open_food_facts, query)]
        if api_key:
            tasks.append(executor.submit(search_usda, query, api_key))
        for task in tasks:
            try:
                providers.extend(task.result())
            except (httpx.HTTPError, ValueError, KeyError):
                continue
    unique = {}
    for result in providers:
        unique[(result["provider"], result["sourceId"])] = result
    with db.engine.begin() as conn:
        return [*local, *cached, *(_cache(conn, result) for result in unique.values())]


def save_custom(conn, item):
    source_id = sha256(
        f"{item.name.casefold()}|{(item.brand or '').casefold()}".encode()
    ).hexdigest()
    return _cache(conn, {
        "provider": "custom",
        "sourceId": source_id,
        "name": item.name,
        "brand": item.brand,
        "basis": "per_100g",
        "servingG": item.servingG or 100,
        "nutrients": item.nutrientsPer100g.model_dump(mode="json"),
        "data": {},
    })
