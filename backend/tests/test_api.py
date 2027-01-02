import asyncio
import importlib.util
import json
from time import sleep
from contextlib import contextmanager
import logging
import logging.handlers
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import OperationalError

import backup
import coach_tools
import db
import log_sender
import main
import mcp_server
import nutrition
import orchestrator
import plans
import reviews
import server_log
import workout_review
import zepp_sync


@pytest.fixture
def client(monkeypatch):
    schema = "test_" + uuid4().hex
    engine = create_engine(db.url, connect_args={"options": f"-c search_path={schema}"})
    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        db.metadata.create_all(engine)
        monkeypatch.setattr(db, "engine", engine)
        monkeypatch.delenv("COACH_KEY", raising=False)
        with TestClient(
            main.app,
            base_url="http://test/api/v1/",
            headers={"Authorization": "Bearer " + main.token},
        ) as client:
            yield client
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        engine.dispose()


day = "2026-03-08"


def sample(source="Zepp", **attrs):
    return dict(
        uuid=str(uuid4()),
        source=source,
        start=day + "T00:00:00-05:00",
        end=day + "T04:00:00-04:00",
        **attrs,
    )


def sync(client, metric, samples, deleted=None):
    return client.post(
        "sync",
        json={
            "metric": metric,
            "samples": samples,
            "deletedIds": deleted or [],
            "timeZone": "America/New_York",
        },
    )


def daily(client):
    return client.get(
        "daily", params={"date": day, "timeZone": "America/New_York"}
    ).json()


def test_auth_and_validation(client):
    assert client.get("daily", headers={"Authorization": "bad"}).status_code == 401
    assert client.get("daily?timeZone=bad").status_code == 422
    bad = sample(metric="steps", unit="kg", value=123)
    result = sync(client, "steps", [bad])
    assert result.status_code == 422 and bad["uuid"] not in result.text


def test_coach_review_covers_the_topics_asked_about():
    def titles(message):
        return [section["title"] for section in orchestrator.orchestrate([], {}, "daily", message)["sections"]]

    assert titles("How was my sleep?") == ["Recovery"]
    assert titles("food and workout") == ["Nutrition", "Training"]
    assert titles("How am I doing?") == ["Recovery", "Nutrition", "Training", "Weight"]
    days = [{"sleep": 10}, {"sleep": 20}]
    assert "Sleep: 0h 20m" in orchestrator.orchestrate(days, {}, "daily", "sleep")["text"]
    assert "Sleep: 0h 15m" in orchestrator.orchestrate(days, {}, "daily", "sleep last week")["text"]


def fake_ai(monkeypatch, *outputs):
    """Answer each AI request with the next output, and return the requests made."""
    sent, waiting = [], list(outputs)

    def post(url, **kwargs):
        sent.append(json.loads(json.dumps(kwargs["json"])))
        output = waiting.pop(0) if len(waiting) > 1 else waiting[0]
        request = httpx.Request("POST", url)
        if isinstance(output, int):
            return httpx.Response(output, request=request)
        return httpx.Response(200, request=request, json={
            "status": "completed", "output": output, "usage": {"total_tokens": 1000},
        })

    monkeypatch.setenv("COACH_KEY", "test")
    monkeypatch.setattr("ai.httpx.post", post)
    return sent


def said(text):
    return [{"type": "message", "content": [{"type": "output_text", "text": text}]}]


def called(name, **arguments):
    return [
        {"type": "reasoning", "id": "rs_1", "summary": []},
        {"type": "function_call", "call_id": "call_1", "name": name, "arguments": json.dumps(arguments)},
    ]


def bench(client, date, weight):
    body = {
        "date": date, "name": "Push", "startedAt": date + "T10:00:00Z", "duration": 60,
        "exercises": [{"name": "Bench press", "sets": [{"reps": 10, "weight": 40, "setType": "warm_up"}, {"reps": 6, "weight": weight}]}],
    }
    assert client.post("workouts", json=body).status_code == 200


def test_coach_looks_up_data_and_remembers_the_conversation(client, monkeypatch):
    bench(client, "2026-04-01", 60)
    bench(client, "2026-04-08", 65)
    lookup = called("get_exercise_history", exercise="bench", start_date="2026-04-01", end_date="2026-04-30")
    sent = fake_ai(monkeypatch, lookup, said("Up 5 kg."))
    history = [{"question": "Hi", "answer": "Hello"}]
    reply = client.post("chat", json={"message": "Is my bench improving?", "history": history}).json()
    assert reply == {"text": "Up 5 kg.", "advice": "Up 5 kg.", "sections": []}
    assert [item["content"] for item in sent[0]["input"]] == ["Hi", "Hello", "Is my bench improving?"]
    # The second request carries the reasoning and the call back, with what the tool found.
    assert [item.get("type") for item in sent[1]["input"][3:]] == ["reasoning", "function_call", "function_call_output"]
    sessions = json.loads(sent[1]["input"][-1]["output"])["sessions"]
    assert [item["estimatedOneRepMaxKg"] for item in sessions] == [72, 78]
    # Both requests count towards the day's allowance.
    assert client.get("ai/usage").json() == {"tokens": 2000, "limit": 200_000}
    # At the limit nothing more is sent, and the plain review answers instead.
    monkeypatch.setattr("ai.DAILY_TOKENS", 2000)
    reply = client.post("chat", json={"message": "sleep"}).json()
    assert len(sent) == 2 and "limit" in reply["advice"] and reply["sections"]
    assert sessions[0]["sets"] == "10x40kg warm up, 6x60kg"


def test_coach_survives_bad_tool_calls_and_never_loops_forever(client, monkeypatch):
    sent = fake_ai(monkeypatch, called("get_days", start_date="soon", end_date="2026-04-01"))
    reply = client.post("chat", json={"message": "sleep"}).json()
    assert len(sent) == 6 and sent[-1]["tool_choice"] == "none"
    assert "error" in json.loads(sent[1]["input"][-1]["output"])
    # The app's own numbers still arrive when the AI cannot answer.
    assert "too long" in reply["advice"] and reply["sections"][0]["title"] == "Recovery"
    fake_ai(monkeypatch, 429)
    assert "limit" in client.post("reports", json={"period": "weekly"}).json()["advice"]


def test_ai_questions_are_logged_without_photos_and_never_break_an_answer(client, monkeypatch):
    logged = []
    # Send at once instead of in the background, so the test can look.
    monkeypatch.setattr("ai_log.threading.Thread", lambda target, args, daemon: type("Now", (), {"start": lambda self: target(*args)})())

    def with_langfuse(status):
        ask = httpx.post  # the stand-in for OpenAI

        def post(url, **kwargs):
            if "langfuse" not in url:
                return ask(url, **kwargs)
            logged.append(kwargs)
            return httpx.Response(status, request=httpx.Request("POST", url))
        monkeypatch.setattr("ai_log.httpx.post", post)

    def steps():
        found = logged[-1]["json"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        return [(span, {item["key"].removeprefix("langfuse.observation."): item["value"]["stringValue"] for item in span["attributes"]}) for span in found]

    fake_ai(monkeypatch, called("get_days", start_date="2026-04-01", end_date="2026-04-02"), said("Sleep more."))
    with_langfuse(200)
    client.post("chat", json={"message": "sleep"})
    assert not logged  # nothing leaves until it is set up
    monkeypatch.setenv("LANGFUSE_PROJECT_ID", "project")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-secret")

    fake_ai(monkeypatch, called("get_days", start_date="2026-04-01", end_date="2026-04-02"), said("Sleep more."))
    with_langfuse(200)
    assert client.post("chat", json={"message": "sleep"}).json()["advice"] == "Sleep more."
    assert [facts["type"] for _, facts in steps()] == ["generation", "tool", "generation", "agent"]
    first, tool, second, root = steps()
    assert root[1]["input"] == "sleep" and root[1]["output"] == "Sleep more."
    assert all(span["parentSpanId"] == root[0]["spanId"] for span, _ in (first, tool, second)) and "parentSpanId" not in root[0]
    assert "2026-04-01" in tool[1]["input"] and json.loads(tool[1]["output"])["days"][0] == {"date": "2026-04-01"}
    # Each request is logged as it was when sent, not as the list became later.
    assert "function_call_output" not in first[1]["input"] and "function_call_output" in second[1]["input"]
    assert json.loads(first[1]["usage_details"]) == {"total": 1000}
    assert "sk-lf-secret" not in json.dumps(logged[-1]["json"])

    # An AI failure is recorded, and Langfuse being down changes nothing.
    fake_ai(monkeypatch, 429)
    with_langfuse(500)
    assert "used up" in client.post("chat", json={"message": "sleep"}).json()["advice"]
    assert steps()[-1][0]["status"]["code"] == 2 and "used up" in steps()[-1][0]["status"]["message"]
    client.post("nutrition/label", json={"photos": ["data:image/jpeg;base64," + "A" * 4096]})
    assert "[photo, 3 KB]" in steps()[0][1]["input"] and "AAAA" not in json.dumps(logged[-1]["json"])


def test_coach_tools_use_corrected_days_and_shorten_long_ranges(client):
    client.post("weights", json={"date": "2026-04-01", "weight": 80, "requestId": "w"})
    client.post("nutrition", json={"date": "2026-04-02", "name": "Lunch", "mealType": "lunch", "calories": 700})
    tools = main.mcp_app.tools
    days = tools["get_days"]("2026-04-01", "2026-04-03")["days"]
    assert days[1] == {"date": "2026-04-02", "weight": 80, "calories": 700}
    weeks = tools["get_days"]("2026-04-01", "2026-05-31")["weeks"]
    assert (len(weeks), weeks[0]["calories"], weeks[0]["caloriesDays"]) == (9, 700, 1)
    assert tools["get_food_log"]("2026-04-01", "2026-04-03") == [
        {"date": "2026-04-02", "meal": "lunch", "name": "Lunch", "calories": 700}
    ]
    assert tools["get_exercise_history"]("squat", "2026-04-01", "2026-04-03") == {"sessions": [], "loggedExercises": []}
    with pytest.raises(ValueError, match="366"):
        tools["get_days"]("2024-01-01", "2026-04-03")


def test_barcode_finds_own_food_then_open_food_facts(client, monkeypatch):
    asked = []
    product = {"code": "8901058000290", "product_name": "Noodles", "brands": "Maggi", "nutriments": {"energy-kcal_100g": 384, "sugars_100g": 2.5}}

    def get(url, **kwargs):
        asked.append(url)
        known = "8901058000290" in url
        return httpx.Response(200 if known else 404, request=httpx.Request("GET", url), json={"product": product} if known else {})

    monkeypatch.setattr(nutrition.httpx, "get", get)
    assert client.get("nutrition/barcode/8901058000290").json()["food"]["name"] == "Noodles"
    assert client.get("nutrition/barcode/8901058000290").json()["food"]["brand"] == "Maggi"
    assert len(asked) == 1
    # A row from before sugar was kept is fetched again; without an answer the saved one still serves.
    old = {"nutrients": {"caloriesKcal": 384, "micronutrients": {}}, "data": {}}
    with db.engine.begin() as conn:
        conn.execute(db.nutrition_food.update().values(old))
    code, product["code"] = product["code"], ""
    assert client.get("nutrition/barcode/8901058000290").json()["food"]["name"] == "Noodles"
    product["code"] = code
    assert client.get("nutrition/barcode/8901058000290").json()["food"]["nutrients"]["micronutrients"] == {"sugarG": 2.5}
    assert client.get("nutrition/barcode/0012345678905").json() == {"sourceId": "barcode:12345678905", "food": None}
    body = {"name": "Oat bar", "brand": "Local", "nutrientsPer100g": {"caloriesKcal": 400}, "servingG": 40}
    client.post("nutrition/foods", json=body)
    client.post("nutrition/foods", json={**body, "barcode": "0012345678905"})
    with db.engine.connect() as conn:  # the copy without a barcode is replaced
        assert conn.scalar(select(func.count()).where(db.nutrition_food.c.name == "Oat bar")) == 1
    client.post("nutrition/foods", json={**body, "name": "My noodles", "barcode": "8901058000290"})
    # The same packet read without its leading zeros, and the user's own values before the public ones.
    assert client.get("nutrition/barcode/12345678905").json()["food"]["name"] == "Oat bar"
    assert client.get("nutrition/barcode/8901058000290").json()["food"]["name"] == "My noodles"
    assert client.get("nutrition/barcode/abc").status_code == 422


def test_spoken_food_uses_known_values_only(client, monkeypatch):
    for name, kcal in (("Dal tadka", 110), ("Dal makhani", 150)):
        client.post("nutrition/foods", json={"name": name, "nutrientsPer100g": {"caloriesKcal": kcal}})
    monkeypatch.setattr(nutrition, "search_open_food_facts", lambda query: [])
    monkeypatch.delenv("USDA_FDC_API_KEY", raising=False)
    monkeypatch.delenv("USDA_API_KEY", raising=False)
    body = {"text": "two rotis dal and a zorblax", "usual": [{"name": "Roti", "servingG": 40, "servingName": "roti"}]}
    heard = {"foods": [
        {"said": "two rotis", "search": "roti", "grams": 80, "usual": 0},
        {"said": "dal", "search": "dal", "grams": 200, "usual": 7},
        {"said": "a zorblax", "search": "zorblax", "grams": -5, "usual": None},
    ]}
    sent = fake_ai(monkeypatch, said(json.dumps(heard)), said(json.dumps({"picks": [{"food": 1, "choice": 1}, {"food": 2, "choice": 9}]})))
    roti, dal, unknown = client.post("nutrition/spoken", json=body).json()["foods"]
    assert (roti["usual"], roti["grams"], roti["food"]) == (0, 80, None)
    offered = json.loads(sent[1]["input"][0]["content"][0]["text"])
    assert [item["food"] for item in offered] == [1]
    assert (dal["usual"], dal["food"]["name"]) == (None, offered[0]["candidates"][1]["name"])
    assert [food["name"] for food in dal["others"]] == [offered[0]["candidates"][0]["name"]]
    assert (unknown["food"], unknown["grams"], unknown["others"]) == (None, None, [])
    fake_ai(monkeypatch, said(json.dumps({"foods": []})))
    nothing = client.post("nutrition/spoken", json=body)
    assert nothing.status_code == 424 and "No food was found" in nothing.json()["detail"]
    assert client.post("nutrition/spoken", json={"text": "x" * 601}).status_code == 422


def test_capture_reads_a_workout_a_meal_or_a_question(client, monkeypatch):
    photo = "data:image/jpeg;base64,AAAA"
    nothing = {"kind": "unclear", "daysAgo": 0, "mealType": None, "foods": [], "workout": {"activityType": None, "exercises": []}}
    lift = {"count": 3, "reps": 10, "repsRight": None, "weightKg": 60, "setType": "normal"}
    session = {**nothing, "kind": "workout", "daysAgo": 1, "workout": {
        "activityType": "strength", "startTime": "18:30", "durationMin": 55, "distanceKm": None, "maxHeartRate": 900,
        "exercises": [{"name": "Bench press", "sets": [lift, {**lift, "count": 1, "reps": None, "weightKg": -4, "setType": "odd"}]}, {"name": "", "sets": []}],
    }}
    sent = fake_ai(monkeypatch, said(json.dumps(session)))
    found = client.post("capture", json={"text": "bench", "photos": [photo], "exercises": ["Bench press"], "expect": "workout"}).json()
    assert found == {"kind": "workout", "daysAgo": 1, "workout": {
        "activityType": "strength", "startTime": "18:30", "measures": {"durationMin": 55},
        "exercises": [{"name": "Bench press", "sets": [{"reps": 10, "weight": 60, "setType": "normal"}] * 3 + [{"reps": None, "weight": None, "setType": "normal"}]}],
    }}
    content = sent[0]["input"][0]["content"]
    assert content[0]["image_url"] == photo and json.loads(content[1]["text"])["exercises"] == ["Bench press"]
    assert client.get("workouts").json() == []  # nothing is saved before the user has checked it

    meal = {**nothing, "kind": "food", "mealType": "lunch", "foods": [{"said": "two rotis", "search": "roti", "grams": 80, "usual": 0}]}
    fake_ai(monkeypatch, said(json.dumps(meal)))
    body = {"text": "two rotis", "usual": [{"name": "Roti", "servingG": 40}]}
    found = client.post("capture", json=body).json()
    assert (found["kind"], found["mealType"], found["foods"][0]["usual"], found["foods"][0]["grams"]) == ("food", "lunch", 0, 80)
    assert client.post("capture", json={**body, "expect": "workout"}).status_code == 424

    fake_ai(monkeypatch, said(json.dumps({**nothing, "kind": "question"})))
    assert client.post("capture", json={"text": "how did I sleep"}).json() == {"kind": "question", "daysAgo": 0}
    assert client.post("capture", json={"photos": [photo]}).status_code == 424
    assert client.post("capture", json={}).status_code == 422

    fake_ai(monkeypatch, said(json.dumps({**nothing, "kind": "body_scan"})))
    assert client.post("capture", json={"photos": [photo], "scans": True}).json() == {"kind": "body_scan", "daysAgo": 0}
    assert "under Trends" in client.post("capture", json={"photos": [photo]}).json()["detail"]


def test_label_photo_gives_values_to_check(client, monkeypatch):
    photo = {"photos": ["data:image/jpeg;base64,AAAA"]}
    assert client.post("nutrition/label", json=photo).status_code == 424
    label = {
        "readable": True, "name": "Oat bar", "brand": "Local", "per": "100", "servingG": 40,
        "calories": 400, "protein": 10, "carbs": 60, "fat": 13, "fiber": None,
        "sugar": 21, "saturatedFat": 0, "sodium": None,
        "barcode": "3 017620 422003",
    }
    sent = fake_ai(monkeypatch, said(json.dumps(label)))
    found = client.post("nutrition/label", json=photo).json()
    assert (found["name"], found["per"], found["servingG"], found["warnings"]) == ("Oat bar", "100", 40, [])
    assert found["barcode"] == "3017620422003"
    assert found["micronutrients"] == {"sugarG": 21, "saturatedFatG": 0}
    assert sent[0]["input"][0]["content"][0]["image_url"] == photo["photos"][0]
    fake_ai(monkeypatch, said(json.dumps({**label, "calories": 1670, "barcode": "3017620422008"})))
    doubtful = client.post("nutrition/label", json=photo).json()
    assert "397 kcal" in doubtful["warnings"][0] and doubtful["barcode"] is None
    # Both columns: the serving comes from its own field, else from comparing them.
    whey = {**label, "calories": 390, "protein": 78, "carbs": 8, "fat": 5, "servingName": "scoop",
            "servingCalories": 129, "servingProtein": 25.7, "servingCarbs": 2.6, "servingFat": 1.7}
    for printed, size, warning in ((33, 33, None), (None, 33, "worked out"), (60, 60, "about 33 g, not 60 g")):
        fake_ai(monkeypatch, said(json.dumps({**whey, "servingG": printed})))
        both = client.post("nutrition/label", json=photo).json()
        assert (both["servingG"], both["servingName"], both["per"], both["calories"]) == (size, "scoop", "100", 390)
        assert warning in both["warnings"][0] if warning else both["warnings"] == []
    fake_ai(monkeypatch, said(json.dumps({**label, "servingG": None})))
    assert "serving size was not found" in client.post("nutrition/label", json=photo).json()["warnings"][0]
    fake_ai(monkeypatch, said(json.dumps({**label, "readable": False})))
    failed = client.post("nutrition/label", json=photo)
    assert failed.status_code == 424 and "try again" in failed.json()["detail"]
    assert client.post("nutrition/label", json={"photos": ["https://example.com/a.jpg"]}).status_code == 422


def test_ai_answers_carry_figures_only_for_a_named_topic():
    days = [{"sleep": 400}] * 14
    shown = orchestrator.figures(days, {}, "How did I sleep?")
    assert [part["title"] for part in shown["sections"]] == ["Recovery"] and shown["weekly"]
    assert not orchestrator.figures(days, {}, "Sleep today?")["weekly"]
    assert orchestrator.figures(days, {}, "Hello") == {}


def test_weekly_review_uses_each_days_target_and_compares_weeks():
    def one(sleep, calories=None, target=None):
        return {"sleep": sleep, "calories": calories, "targets": target and {"calories": target}}

    days = [one(445)] * 7 + [one(410)] * 5 + [one(410, 2000, 2000), one(None, 2400, 3000)]
    recovery, nutrition = orchestrator.review(days, {}, "weekly", ["recovery", "nutrition"])
    assert recovery["rows"] == [{"key": "sleep", "label": "Sleep", "value": "6h 50m", "days": 6, "change": "↓ 35m", "trend": [410] * 6 + [None]}]
    assert recovery["note"] == "No records for HRV, resting heart rate."
    assert nutrition["rows"] == [
        {"key": "calories", "label": "Calories", "value": "2,200 kcal", "days": 2, "goal": "2,500 kcal", "share": 0.88,
         "trend": [None] * 5 + [2000, 2400]}
    ]
    assert orchestrator.review([one(90.5, 76.5)], {}, "daily", ["recovery"])[0]["rows"][0]["value"] == "1h 31m"
    # A day in progress is not held against full days.
    today = orchestrator.review([one(445, 2500)] * 8, {}, "daily", ["nutrition"])[0]["rows"][0]
    assert "change" not in today


def test_mcp_validation_is_bounded_and_allowlisted(monkeypatch):
    with pytest.raises(ValueError, match="ISO format"):
        mcp_server._date_window("bad", day)
    with pytest.raises(ValueError, match="on or before"):
        mcp_server._date_window("2026-03-09", day)
    with pytest.raises(ValueError, match="31 days"):
        mcp_server._date_window("2026-01-01", "2026-02-01")
    with pytest.raises(ValueError, match="IANA"):
        mcp_server._zone("not/a-zone")
    with pytest.raises(ValueError, match="limit"):
        mcp_server._limit(501, mcp_server.MAX_SAMPLE_LIMIT)

    def unexpected_connect():
        raise AssertionError("Invalid MCP arguments should fail before database access")

    monkeypatch.setattr(db, "engine", type("Engine", (), {"connect": unexpected_connect})())
    tools = main.mcp_app.tools
    with pytest.raises(ValueError, match="Unknown metric"):
        tools["get_metric_samples"]("private_table", day, day)
    with pytest.raises(ValueError, match="Unknown log kind"):
        tools["get_logged_entries"]("custom", day, day)


def test_mcp_tools_are_read_only_and_mounted_with_lifespan(client):
    metric_id = uuid4()
    with db.engine.begin() as conn:
        conn.execute(db.samples.insert().values(
            metric="hrv",
            uuid=metric_id,
            start=datetime.fromisoformat("2026-03-08T12:00:00+00:00"),
            end=datetime.fromisoformat("2026-03-08T12:00:00+00:00"),
            source="test",
            unit="ms",
            value=72.0,
        ))
        conn.execute(db.logs.insert().values(
            kind="nutrition", date=day, data={"name": "Lunch", "calories": 500}
        ))
        conn.execute(db.goals.insert().values(id=1, data={"protein": 120}))

    with db.engine.connect() as conn:
        before = {
            "samples": conn.scalar(select(func.count()).select_from(db.samples)),
            "logs": conn.scalar(select(func.count()).select_from(db.logs)),
            "goals": conn.scalar(select(func.count()).select_from(db.goals)),
        }
    tools = main.mcp_app.tools
    samples = tools["get_metric_samples"]("hrv", day, day, "UTC", 10)
    logs = tools["get_logged_entries"]("nutrition", day, day, 10)
    assert samples[0]["value"] == 72.0
    assert logs[0]["data"]["name"] == "Lunch"
    assert tools["get_goals"]() == {"protein": 120}
    with db.engine.connect() as conn:
        after = {
            "samples": conn.scalar(select(func.count()).select_from(db.samples)),
            "logs": conn.scalar(select(func.count()).select_from(db.logs)),
            "goals": conn.scalar(select(func.count()).select_from(db.goals)),
        }
    assert after == before

    unauthorized = client.get("http://test/mcp", headers={"Authorization": ""})
    assert unauthorized.status_code == 401
    authorized = client.get("http://test/mcp")
    assert authorized.status_code == 400


def test_sync_retry_overlap_and_invalidation(client):
    assert daily(client)["steps"] is None
    rows = [
        sample(source, metric="steps", unit="count", value=n)
        for source, n in [("Zepp", 100), ("Phone", 80)]
    ]
    for _ in range(2):
        assert sync(client, "steps", rows).json()["upserted"] == 2
    assert daily(client)["steps"] == 100
    rows[0]["value"] = 200
    sync(client, "steps", rows)
    assert daily(client)["steps"] == 200
    for _ in range(2):
        sync(client, "steps", [], [rows[0]["uuid"]])
        assert daily(client)["steps"] == 80


def test_only_days_touched_by_new_readings_are_recomputed(client):
    def cached():
        with db.engine.connect() as conn:
            return {str(row.date) for row in conn.execute(db.summaries.select())}

    rows = [sample(metric="steps", unit="count", value=5)]
    sync(client, "steps", rows)
    client.get("trends", params={"days": 30, "date": "2026-03-20", "timeZone": "America/New_York"})
    before = cached()
    assert day in before and "2026-03-20" in before
    sync(client, "steps", rows)  # nothing new
    assert cached() == before
    sync(client, "steps", [sample("Phone", metric="steps", unit="count", value=9)])
    assert cached() == before - {"2026-03-07", day, "2026-03-09", "2026-03-10"}


def test_sleep_dst(client):
    rows = [
        sample(metric="sleep", unit="min", stage=stage)
        for stage in ("inBed", "asleep", "deep")
    ]
    sync(client, "sleep", rows)
    assert daily(client)["sleep"] == 180
    assert daily(client)["stages"]["deep"] == 180


def test_sleep_prefers_one_zepp_source(client):
    zepp = sample("Zepp Cloud", metric="sleep", unit="min", stage="deep")
    health = sample("com.huami.watch", metric="sleep", unit="min", stage="deep")
    health["end"] = day + "T06:00:00-04:00"
    sync(client, "sleep", [zepp, health])
    result = daily(client)
    assert result["sleep"] == result["stages"]["deep"]
    assert result["sleep"] == 180


def test_physiology_returns_timestamped_samples(client):
    row = sample("com.huami.watch", metric="hrv", unit="ms", value=71.5)
    sync(client, "hrv", [row])
    response = client.get(
        "charts/physiology",
        params={"fromDate": day, "toDate": day, "timeZone": "America/New_York"},
    )
    assert response.status_code == 200, response.text
    assert len(response.json()) == 1
    assert response.json()[0]["metric"] == "hrv"
    assert response.json()[0]["value"] == 71.5


def test_logs(client):
    assert daily(client)["volume"] is None
    for key, body in {
        "nutrition": {
            "name": "Dinner",
            "calories": 700,
            "protein": 40,
            "carbs": 80,
            "fat": 20,
        },
        "weights": {"weight": 70},
        "workouts": {
            "name": "Lower",
            "exercises": [{"name": "Squat", "sets": [{"reps": 5, "weight": 60}]}],
        },
    }.items():
        result = client.post(key, json={"date": day, **body})
        assert result.status_code == 200
        assert client.get(key).json() == [result.json()]
    data = daily(client)
    assert (data["weight"], data["volume"], data["protein"]) == (70, 300, 40)
    assert len(client.get("trends?days=30").json()) == 30
    assert client.put("goals", json={"protein": 150}).status_code == 200
    assert client.get("goals").json()["protein"] == 150
    assert (
        "No records" in client.post("reports", json={"period": "weekly"}).json()["text"]
    )
    assert "HRV" in client.post("chat", json={"message": "sleep"}).json()["text"]


def test_nutrition_search_uses_indian_content_before_providers(client, monkeypatch):
    with db.engine.begin() as conn:
        conn.execute(db.nutrition_content.insert().values({
            "Dish Name": "Test masala dal",
            "Calories (kcal)": 120,
            "Carbohydrates (g)": 18,
            "Protein (g)": 7,
            "Fats (g)": 2,
            "Free Sugar (g)": 0,
            "Fibre (g)": 5,
            "Sodium (mg)": 200,
            "Calcium (mg)": 30,
            "Iron (mg)": 1.2,
            "Vitamin C (mg)": 2,
            "Folate (µg)": 20,
        }))

    def unexpected(*args):
        raise AssertionError("Provider should not be called for a local match")

    monkeypatch.setattr(main.nutrition_service, "search_usda", unexpected)
    monkeypatch.setattr(main.nutrition_service, "search_open_food_facts", unexpected)
    response = client.get("nutrition/search", params={"q": "masala dal"})
    assert response.status_code == 200, response.text
    assert response.json()[0]["provider"] == "indb"
    assert response.json()[0]["nutrients"]["proteinG"] == 7


def test_nutrition_provider_results_are_cached(client, monkeypatch):
    calls = []

    def provider(query):
        calls.append(query)
        return [{
            "provider": "open_food_facts",
            "sourceId": "12345",
            "name": "Example oat drink",
            "brand": "Example",
            "basis": "per_100g",
            "servingG": 200,
            "nutrients": {"caloriesKcal": 45, "proteinG": 1, "carbsG": 7, "fatG": 1, "fiberG": 0.5, "micronutrients": {}},
            "data": {},
        }]

    monkeypatch.delenv("USDA_FDC_API_KEY", raising=False)
    monkeypatch.setattr(main.nutrition_service, "search_open_food_facts", provider)
    first = client.get("nutrition/search", params={"q": "example oat drink"})
    second = client.get("nutrition/search", params={"q": "example oat drink"})
    assert first.status_code == second.status_code == 200
    assert first.json()[0]["id"] == second.json()[0]["id"]
    assert len(calls) == 1
    with db.engine.connect() as conn:
        assert conn.scalar(text("select count(*) from nutrition_food")) == 1


def test_food_search_shows_eaten_foods_first(client, monkeypatch):
    calls = []

    def provider(query):
        calls.append(query)
        return [{"provider": "open_food_facts", "sourceId": f"{query}-{n}", "name": name, "brand": None, "basis": "per_100g",
                 "servingG": None, "nutrients": {"caloriesKcal": 60, "micronutrients": {}}, "data": {}}
                for n, name in enumerate(names)]

    monkeypatch.delenv("USDA_FDC_API_KEY", raising=False)
    monkeypatch.delenv("USDA_API_KEY", raising=False)
    monkeypatch.setattr(nutrition, "_answered", set())
    monkeypatch.setattr(nutrition, "search_open_food_facts", provider)

    def search(query):
        return [food["name"] for food in client.get("nutrition/search", params={"q": query}).json()]

    names = ["Classic Curd"]
    assert search("classic curd") == names
    eaten = {"date": day, "name": "Lunch", "mealType": "lunch", "ingredients": [{
        "name": "Classic Curd", "quantity": 150, "preparation": "as entered", "source": "open_food_facts", "sourceId": "classic curd-0",
        "nutrientsPer100g": {"caloriesKcal": 60}}]}
    assert client.post("nutrition", json=eaten).status_code == 200
    # A meal typed in as plain calories has no foods.
    assert client.post("nutrition", json={"date": day, "name": "Snack", "mealType": "snack", "calories": 100}).status_code == 200

    # Typing "curd" saves more foods than are shown.
    names = [f"Curd {n}" for n in range(8)]
    search("cur")
    found = search("curd")
    assert found[0] == "Classic Curd" and len(found) == len(set(found)) + 8  # the same names from two searches
    assert search("curd classic")[0] == "Classic Curd"

    # Saved results answer the next search, without asking again.
    calls.clear()
    assert search("Curd")[0] == "Classic Curd" and not calls


def test_meal_macros_are_calculated_from_per_100g_ingredients(client):
    response = client.post("nutrition", json={
        "date": day,
        "name": "Oats and milk",
        "mealType": "breakfast",
        "ingredients": [{
            "name": "Oats",
            "quantity": 50,
            "preparation": "cooked",
            "source": "usda",
            "sourceId": "fdc-oats",
            "nutrientsPer100g": {
                "caloriesKcal": 380,
                "proteinG": 13,
                "carbsG": 68,
                "fatG": 7,
                "fiberG": 10,
                "micronutrients": {"ironMg": 4},
            },
        }],
    })
    assert response.status_code == 200, response.text
    assert response.json()["calories"] == 190
    assert response.json()["protein"] == 6.5
    assert response.json()["carbs"] == 34
    assert response.json()["micronutrients"] == {"ironMg": 2}
    assert daily(client)["fiber"] == 5
    assert daily(client)["micronutrients"] == {"ironMg": 2}


def test_custom_nutrition_food_is_saved_and_searchable(client):
    created = client.post("nutrition/foods", json={
        "name": "Homemade paneer",
        "nutrientsPer100g": {
            "caloriesKcal": 265,
            "proteinG": 18,
            "carbsG": 2,
            "fatG": 20,
            "fiberG": 0,
        },
    })
    assert created.status_code == 200, created.text
    results = client.get("nutrition/search", params={"q": "homemade paneer"})
    assert results.status_code == 200, results.text
    assert results.json()[0]["provider"] == "custom"
    assert results.json()[0]["nutrients"]["proteinG"] == 18


def test_activity_specific_workout_data_and_legacy_strength(client):
    strength = client.post("workouts", json={
        "date": day,
        "name": "Push day",
        "activityType": "strength",
        "split": "3 Days Split",
        "workoutDay": "Push",
        "muscleGroups": ["Chest", "Triceps", "Abs"],
        "exercises": [{"name": "Bench press", "sets": [{"reps": 5, "weight": 60, "setType": "warm_up"}]}],
    })
    assert strength.status_code == 200, strength.text
    assert strength.json()["muscleGroups"] == ["Chest", "Triceps", "Abs"]
    assert strength.json()["exercises"][0]["sets"][0]["setType"] == "warm_up"

    run = client.post("workouts", json={
        "date": day,
        "name": "Easy run",
        "activityType": "running",
        "activityData": {"runType": "Outdoor", "distanceKm": 5.2, "durationMin": 31},
    })
    assert run.status_code == 200, run.text
    assert run.json()["activityData"]["distanceKm"] == 5.2
    assert client.get("workouts").json()[0]["activityType"] == "running"

    assert client.post("workouts", json={"date": day, "name": "Bad", "activityType": "yoga"}).status_code == 422


def test_workout_sources_merge_and_retries_are_idempotent(client):
    manual = {
        "date": day,
        "name": "Running #1",
        "source": "fitnessbridge",
        "sourceId": "manual-session-1",
        "activityType": "running",
        "activityData": {"distanceKm": 5.2},
    }
    first = client.post("workouts", json=manual)
    assert first.status_code == 200, first.text

    zepp = {
        "date": day,
        "name": "Outdoor Run",
        "source": "zepp",
        "sourceId": "zepp-activity-42",
        "activityType": "running",
        "activityData": {"durationMin": 31, "averageHeartRate": 144},
    }
    merged = client.post("workouts", json=zepp)
    assert merged.status_code == 200, merged.text
    assert merged.json()["id"] == first.json()["id"]
    assert merged.json()["sources"] == ["fitnessbridge", "zepp"]
    assert merged.json()["name"] == "Running #1"
    assert merged.json()["activityData"] == {
        "distanceKm": 5.2,
        "durationMin": 31,
        "averageHeartRate": 144,
    }

    retried = client.post("workouts", json=zepp)
    assert retried.status_code == 200, retried.text
    items = client.get("workouts", params={"date": day}).json()
    assert len(items) == 1
    assert items[0]["id"] == first.json()["id"]
    assert len(items[0]["sourceRecords"]) == 2


def test_workout_sources_do_not_guess_between_multiple_same_day_sessions(client):
    for ident in ("manual-1", "manual-2"):
        result = client.post("workouts", json={
            "date": day,
            "name": ident,
            "source": "fitnessbridge",
            "sourceId": ident,
            "activityType": "running",
        })
        assert result.status_code == 200, result.text
    imported = client.post("workouts", json={
        "date": day,
        "name": "Zepp run",
        "source": "zepp",
        "sourceId": "zepp-ambiguous",
        "activityType": "running",
    })
    assert imported.status_code == 200, imported.text
    assert len(client.get("workouts", params={"date": day}).json()) == 3


def test_workouts_can_be_manually_merged_and_deleted(client):
    first = client.post("workouts", json={
        "date": day,
        "name": "Strength #1",
        "sourceId": "manual-strength-1",
        "activityType": "strength",
        "exercises": [{"name": "Bench press", "sets": [{"reps": 8, "weight": 50}]}],
    }).json()
    second = client.post("workouts", json={
        "date": day,
        "name": "Strength #2",
        "sourceId": "manual-strength-2",
        "activityType": "strength",
        "exercises": [{"name": "Squat", "sets": [{"reps": 5, "weight": 80}]}],
    }).json()

    merged = client.post("workouts/merge", json={"ids": [first["id"], second["id"]]})
    assert merged.status_code == 200, merged.text
    assert [exercise["name"] for exercise in merged.json()["exercises"]] == ["Bench press", "Squat"]
    assert len(client.get("workouts", params={"date": day}).json()) == 1

    other_type = client.post("workouts", json={
        "date": day,
        "name": "Run #1",
        "activityType": "running",
    }).json()
    mixed = client.post("workouts/merge", json={"ids": [merged.json()["id"], other_type["id"]]})
    assert mixed.status_code == 422

    deleted = client.delete(f"workouts/{merged.json()['id']}")
    assert deleted.status_code == 200, deleted.text
    assert [row["id"] for row in client.get("workouts", params={"date": day}).json()] == [other_type["id"]]


def test_zepp_replay(client, monkeypatch):
    from zepp_export.client import ZeppClient

    monkeypatch.setenv("ZEPP_TOKEN", "test")
    monkeypatch.setenv("ZEPP_USER_ID", "test")
    totals = iter([10, 20, None])
    monkeypatch.setattr(
        ZeppClient,
        "get_steps",
        lambda self, date: (
            {"date": date, "total_steps": n} if (n := next(totals)) is not None else {}
        ),
    )
    for expected in (10, 20, 20):
        assert client.post("zepp/sync", params={"date": day}).status_code == 200
        assert client.get("daily", params={"date": day}).json()["steps"] == expected


def test_zepp_sleep_stop_minute_is_inclusive(client, monkeypatch):
    from zepp_export.client import ZeppClient

    monkeypatch.setenv("ZEPP_TOKEN", "test")
    monkeypatch.setenv("ZEPP_USER_ID", "test")
    monkeypatch.setattr(ZeppClient, "get_heart_rate", lambda self, date: [])
    stages = [(1500, 1559, "light"), (1560, 1560, "deep"), (1561, 1569, "awake"), (1570, 1579, "rem")]
    monkeypatch.setattr(ZeppClient, "get_sleep", lambda self, date: {
        "start": day + "T01:00:00+00:00",
        "end": day + "T02:20:00+00:00",
        "fetched_from": day,
        "stages": [{"start_minute": a, "end_minute": b, "stage": c} for a, b, c in stages],
    })
    assert client.post("zepp/recovery", params={"date": day}).status_code == 200
    assert client.get("daily", params={"date": day}).json()["sleep"] == 71


def test_zepp_range_imports_hrv_load_and_workouts_once(client, monkeypatch):
    from zepp_export.client import ZeppClient

    monkeypatch.setenv("ZEPP_TOKEN", "test")
    monkeypatch.setenv("ZEPP_USER_ID", "test")
    stamp = int(datetime.fromisoformat(day + "T12:00:00+00:00").timestamp())

    def events(self, kind, sub, start, end, limit=200):
        value = {"sleepHRV": 57, "sleepRHR": 60} if kind == "readiness" else {"atl": 50, "ctl": 36, "tsb": -14}
        return [{"timestamp": stamp * 1000, "value": value}]

    def request(self, method, path, **kwargs):
        if "SPORT_LOAD" in path:
            return {"items": [{"dayId": day, "wtlSum": 289}]}
        session = {"trackid": str(stamp), "run_time": "3341", "calorie": "397.0", "avg_heart_rate": "118.0", "type": 52}
        return {"data": {"summary": [session]}}

    monkeypatch.setattr(ZeppClient, "_fetch_events_v2", events)
    monkeypatch.setattr(ZeppClient, "_request", request)
    monkeypatch.setattr(ZeppClient, "get_stress", lambda self, a, b: [])
    monkeypatch.setattr(ZeppClient, "get_steps", lambda self, d: {"date": d, "total_steps": 5347, "calories": 593})

    sync(client, "hrv", [sample("com.apple.health", metric="hrv", unit="ms", value=40)])
    sync(client, "restingHeartRate", [sample("com.apple.health", metric="restingHeartRate", unit="bpm", value=48)])
    sync(client, "heartRate", [sample("com.apple.health", metric="heartRate", unit="bpm", value=99)])
    with db.engine.begin() as conn:
        db.upsert_samples(conn, [{
            "metric": "heartRate", "uuid": uuid4(), "source": "Zepp Cloud", "unit": "bpm", "value": 70,
            "start": datetime.fromisoformat(day + "T12:00:00+00:00"), "end": datetime.fromisoformat(day + "T12:00:00+00:00"),
        }])
    import zepp_sync

    first = zepp_sync.import_chart_range(date.fromisoformat(day), date.fromisoformat(day))
    assert (first["hrvDays"], first["workouts"]) == (1, 1)
    assert client.post("zepp/sync", params={"date": day}).status_code == 200
    data = client.get("daily", params={"date": day}).json()
    assert (data["hrv"], data["steps"], data["activeCalories"]) == (57, 5347, 593)
    assert (data["restingHeartRate"], data["heartRate"]) == (60, 70)
    load = client.get("zepp/charts", params={"fromDate": day, "toDate": day}).json()[0]
    assert (load["atl"], load["weekly_load"]) == (50, 289)

    [workout] = client.get("workouts").json()
    assert (workout["duration"], workout["activityData"]["calories"]) == (56, 397)
    assert client.delete(f"workouts/{workout['id']}").status_code == 200

    def broken(self, kind, sub, start, end, limit=200):
        raise ValueError(kind)

    monkeypatch.setattr(ZeppClient, "_fetch_events_v2", broken)
    partial = zepp_sync.import_chart_range(date.fromisoformat(day), date.fromisoformat(day))
    assert partial["failed"] == ["training load", "readiness"]
    load = client.get("zepp/charts", params={"fromDate": day, "toDate": day}).json()[0]
    assert load["atl"] == 50
    assert zepp_sync.import_chart_range(date.fromisoformat(day), date.fromisoformat(day))["workouts"] == 0


def test_cross_source_workouts_show_once(client):
    import zepp_sync

    def zepp(on, hour, minutes, kind):
        started = datetime.fromisoformat(f"{on}T{hour:02}:00:00+00:00")
        session = {"trackid": str(int(started.timestamp())), "run_time": str(minutes * 60), "type": kind}
        with db.engine.begin() as conn:
            zepp_sync._import_workouts(conn, [session], date(2026, 1, 1), date(2026, 12, 31))

    def apple(on, name):
        row = sample("com.apple.health", metric="workout", unit="min", value=60, workout=name)
        row.update(start=on + "T18:00:00+00:00", end=on + "T19:00:00+00:00")
        sync(client, "workout", [row])

    def manual(on):
        body = {"date": on, "name": "Mine", "activityType": "strength", "requestId": on}
        assert client.post("workouts", json=body).status_code == 200

    def shown(on):
        return [w["sources"] for w in client.get("workouts", params={"date": on}).json()]

    zepp("2026-03-03", 18, 60, 223)
    apple("2026-03-03", "Workout #3000")
    assert shown("2026-03-03") == [["zepp"]]

    manual("2026-03-04")
    apple("2026-03-04", "Strength training")
    assert shown("2026-03-04") == [["fitnessbridge", "apple_health"]]

    zepp("2026-03-05", 9, 20, 52)
    zepp("2026-03-05", 15, 50, 52)
    manual("2026-03-05")
    assert sorted(map(len, shown("2026-03-05"))) == [1, 2]
    assert all(w.get("startedAt") for w in client.get("workouts", params={"date": "2026-03-05"}).json())

    # A 15 minute Zepp session must not hide an hour of Apple strength work.
    zepp("2026-03-06", 18, 15, 52)
    apple("2026-03-06", "Strength training")
    assert len(shown("2026-03-06")) == 2


def test_zepp_sleep_revision_and_zero_steps(client, monkeypatch):
    from zepp_export.client import ZeppClient

    monkeypatch.setenv("ZEPP_TOKEN", "test")
    monkeypatch.setenv("ZEPP_USER_ID", "test")
    night = {"start": day + "T00:00:00+00:00", "end": day + "T07:00:00+00:00", "fetched_from": day}
    monkeypatch.setattr(ZeppClient, "get_heart_rate", lambda self, on: [])
    monkeypatch.setattr(ZeppClient, "get_sleep", lambda self, on: night)
    nap = sample("Zepp Cloud", metric="sleep", unit="min", stage="core")
    nap.update(start="2026-03-07T22:30:00+00:00", end="2026-03-07T23:30:00+00:00")
    sync(client, "sleep", [nap])
    for stages in (
        [(0, 99, "light"), (100, 419, "light")],
        [(0, 119, "light"), (120, 179, "awake"), (180, 419, "light")],
    ):
        night["stages"] = [{"start_minute": a, "end_minute": b, "stage": c} for a, b, c in stages]
        assert client.post("zepp/recovery", params={"date": day}).status_code == 200
    assert client.get("daily", params={"date": day}).json()["sleep"] == 420  # night 360 + nap 60

    walk = sample("com.apple.health", metric="steps", unit="count", value=900)
    sync(client, "steps", [walk])
    monkeypatch.setattr(ZeppClient, "get_steps", lambda self, on: {"date": on, "total_steps": 0, "calories": 0})
    assert client.post("zepp/sync", params={"date": day}).status_code == 200
    assert client.get("daily", params={"date": day}).json()["steps"] == 900


def test_zepp_failure_is_reported_and_apple_takes_over(client, monkeypatch):
    from zepp_export.client import ZeppClient
    from zepp_export.exceptions import ZeppAuthError

    monkeypatch.setenv("ZEPP_TOKEN", "test")
    monkeypatch.setenv("ZEPP_USER_ID", "test")
    today = date.today().isoformat()
    walk = sample("com.apple.health", metric="steps", unit="count", value=900)
    walk.update(start=today + "T06:00:00+00:00", end=today + "T07:00:00+00:00")
    sync(client, "steps", [walk])
    noon = datetime.fromisoformat(today + "T06:00:00+00:00")
    with db.engine.begin() as conn:
        db.upsert_samples(conn, [
            {"metric": "heartRate", "uuid": uuid4(), "source": source, "unit": "bpm", "value": value, "start": noon, "end": noon}
            for source, value in (("Zepp Cloud", 70), ("com.apple.health", 99))
        ])
    assert client.get("daily", params={"date": today}).json()["heartRate"] == 70
    monkeypatch.setattr(ZeppClient, "get_steps", lambda self, on: {"date": on, "total_steps": 500})
    assert client.post("zepp/sync", params={"date": today}).status_code == 200
    assert client.get("daily", params={"date": today}).json()["steps"] == 500
    assert client.get("zepp/status").json()["ok"] is True

    def expired(self, on):
        raise ZeppAuthError("401")

    monkeypatch.setattr(ZeppClient, "get_steps", expired)
    assert client.post("zepp/sync", params={"date": today}).status_code == 424
    status = client.get("zepp/status").json()
    assert status["ok"] is False and "token" in status["message"]
    data = client.get("daily", params={"date": today}).json()
    assert (data["steps"], data["heartRate"]) == (900, 99)


def test_timed_log_and_zepp_copy_become_one_workout(client):
    day = "2026-04-04"
    zepp = {"date": day, "name": "Zepp workout", "activityType": "custom", "source": "zepp",
            "sourceId": "900", "startedAt": day + "T10:00:00+00:00", "duration": 50}
    logged = {"date": day, "name": "Push", "sourceId": "fb-1", "startedAt": day + "T10:04:00+00:00",
              "duration": 44, "route": [[12.97, 77.59], [12.971, 77.591, 40, 150, 1]], "exercises": [{"name": "Bench press", "sets": [
                  {"reps": 8, "weight": 60, "workSeconds": 45, "restSeconds": 90}]}]}
    for body in (zepp, logged):
        assert client.post("workouts", json=body).status_code == 200
    (only,) = client.get("workouts", params={"date": day}).json()
    assert (only["name"], only["sources"]) == ("Push", ["zepp", "fitnessbridge"])
    assert only["exercises"][0]["sets"][0]["restSeconds"] == 90
    assert len(only["route"]) == 2


def test_zepp_chart_range(client):
    with db.engine.begin() as conn:
        conn.execute(db.logs.insert().values(
            kind="zepp_stress", date=day,
            data={"avg_stress": 42, "readings": [{"time": 1770000000000, "value": 42}]},
        ))
        conn.execute(db.logs.insert().values(
            kind="zepp_training_load", date=day,
            data={"atl": 18, "ctl": 25, "tsb": 7},
        ))
    response = client.get("zepp/charts", params={"fromDate": day, "toDate": day})
    assert response.status_code == 200
    assert [row["kind"] for row in response.json()] == ["zepp_stress", "zepp_training_load"]
    assert client.get("zepp/charts", params={"fromDate": day, "toDate": "2028-04-01"}).status_code == 422


def test_split_zepp_detections_join_one_logged_workout_with_step_figures(client):
    import zepp_sync

    day = date(2026, 3, 2)

    def detected(minute, minutes, calories):
        started = datetime.fromisoformat(f"2026-03-02T12:{minute:02}:00+00:00")
        session = {"trackid": str(int(started.timestamp())), "run_time": str(minutes * 60), "calorie": str(calories), "type": 1}
        with db.engine.begin() as conn:
            zepp_sync._import_workouts(conn, [session], day, day)

    detected(0, 10, 80)
    detected(20, 10, 90)
    body = {"date": "2026-03-02", "name": "Run", "activityType": "running", "requestId": "split",
            "startedAt": "2026-03-02T12:00:00+00:00", "duration": 40}
    assert client.post("workouts", json=body).status_code == 200
    detected(32, 6, 30)  # a later detection joins too

    # 12:00 UTC is minute 1050 in India.
    stage = {"start_minute": 1050, "end_minute": 1089, "steps": 4000, "distance_meters": 3000}
    with db.engine.begin() as conn:
        noon = datetime.fromisoformat("2026-03-02T12:05:00+00:00")
        db.upsert_samples(conn, [{"metric": "heartRate", "uuid": uuid4(), "source": "Zepp Cloud",
                                  "unit": "bpm", "value": 130, "start": noon, "end": noon}])
        zepp_sync._add_workout_readings(conn, day, [stage])
    # Only partly inside the session, and still the same workout.
    detected(38, 20, 10)
    workouts = client.get("workouts", params={"date": "2026-03-02"}).json()
    assert len(workouts) == 1
    assert workouts[0]["activityData"] == {
        "calories": 210, "steps": 4000, "stepDistanceKm": 3.0, "bandAverageHeartRate": 130, "bandMaxHeartRate": 130,
    }


def test_band_detected_workout_can_be_classified_with_exercises(client):
    import zepp_sync

    started = datetime.fromisoformat("2026-03-03T12:00:00+00:00")
    session = {"trackid": str(int(started.timestamp())), "run_time": "2400", "calorie": "250", "type": 999}
    with db.engine.begin() as conn:
        zepp_sync._import_workouts(conn, [session], date(2026, 3, 3), date(2026, 3, 3))
    found = client.get("workouts", params={"date": "2026-03-03"}).json()[0]
    assert found["activityType"] == "custom" and found["editable"]

    body = {"date": "2026-03-03", "name": "Push day", "activityType": "strength", "source": "fitnessbridge",
            "sourceId": found["sourceId"], "startedAt": found["startedAt"], "duration": found["duration"],
            "exercises": [{"name": "Bench press", "sets": [{"weight": 60, "reps": 8, "setType": "warm_up"}]}]}
    with db.engine.begin() as conn:
        zepp_sync._add_workout_readings(conn, date(2026, 3, 3), [
            {"start_minute": 1050, "end_minute": 1089, "steps": 500, "distance_meters": 300}])
    saved = client.put(f"workouts/{found['id']}", json=body).json()
    assert saved["activityData"]["steps"] == 500
    with db.engine.begin() as conn:
        zepp_sync._import_workouts(conn, [session], date(2026, 3, 3), date(2026, 3, 3))
    workouts = client.get("workouts", params={"date": "2026-03-03"}).json()
    assert len(workouts) == 1
    saved = workouts[0]
    assert (saved["name"], saved["activityType"], saved["activityData"]["calories"]) == ("Push day", "strength", 250)
    assert saved["exercises"][0]["sets"][0]["setType"] == "warm_up"


def test_daily_cleanup_merges_certain_duplicates_and_keeps_a_backup(client):
    from workouts import remove_duplicates

    def stored(day, source, **extra):
        data = {"date": day, "name": source, "activityType": "strength", "source": source, "exercises": [], **extra}
        with db.engine.begin() as conn:
            conn.execute(db.logs.insert().values(kind="workouts", date=date.fromisoformat(day), data=data))

    sets = [{"name": "Squat", "sets": [{"weight": 80, "reps": 5}]}]
    other_sets = [{"name": "Row", "sets": [{"weight": 40, "reps": 8}]}]
    # One late session, logged before midnight and detected after it.
    stored("2026-03-05", "fitnessbridge", startedAt="2026-03-05T18:00:00+00:00", duration=60, exercises=sets)
    stored("2026-03-06", "zepp", startedAt="2026-03-05T18:35:00+00:00", duration=20)
    # Saved twice without a time, and a second, different session that day.
    stored("2026-03-07", "fitnessbridge", exercises=sets)
    stored("2026-03-07", "fitnessbridge", exercises=sets)
    stored("2026-03-07", "fitnessbridge", exercises=other_sets)
    with db.engine.begin() as conn:
        assert remove_duplicates(conn) == 2
        assert remove_duplicates(conn) == 0
        assert len(conn.execute(db.logs.select().where(db.logs.c.kind == "workout_backup")).all()) == 2
    late = client.get("workouts", params={"date": "2026-03-05"}).json()
    assert len(late) == 1 and late[0]["exercises"] == sets
    assert client.get("workouts", params={"date": "2026-03-06"}).json() == []
    assert len(client.get("workouts", params={"date": "2026-03-07"}).json()) == 2


def test_sessions_that_do_not_overlap_cannot_be_merged(client):
    def run(request, clock):
        body = {"date": "2026-03-09", "name": "Run", "activityType": "running", "requestId": request,
                "startedAt": f"2026-03-09T{clock}:00+00:00", "duration": 1}
        return client.post("workouts", json=body).json()["id"]

    ids = [run("first", "09:04"), run("second", "09:33")]
    response = client.post("workouts/merge", json={"ids": ids})
    assert response.status_code == 422 and "separate sessions" in response.json()["detail"]
    assert len(client.get("workouts", params={"date": "2026-03-09"}).json()) == 2


migration_path = next(Path(__file__).parents[1].glob("migrations/versions/9c2f4a7d1e83_*.py"))
spec = importlib.util.spec_from_file_location("fix_food_units", migration_path)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_provider_units():
    off = nutrition._off_profile({"calcium_100g": 0.11, "folates_100g": 0.00002, "sodium_100g": 0.04})
    assert off["micronutrients"] == {"sodiumMg": 40, "calciumMg": 110, "folateMcg": 20}
    profile, serving, basis = nutrition._usda_profile({
        "dataType": "Branded", "servingSize": 28, "servingSizeUnit": "g",
        "foodNutrients": [{"nutrientId": 1008, "value": 393}],
    })
    assert (profile["caloriesKcal"], serving, basis) == (393, 28, "per_100g")


def test_saved_food_is_corrected(client):
    inflated = {"caloriesKcal": 1403.5714, "proteinG": None, "micronutrients": {}}
    off = {"caloriesKcal": 60, "micronutrients": {"calciumMg": 0.11}}
    meal = {"date": "2026-04-01", "name": "Snack", "calories": 761.79, "micronutrients": {}, "ingredients": [
        {"name": "Cheddar", "quantity": 50, "source": "usda", "sourceId": "1", "nutrientsPer100g": inflated},
        {"name": "Skyr", "quantity": 100, "source": "open_food_facts", "sourceId": "2", "nutrientsPer100g": off},
    ]}
    with db.engine.begin() as conn:
        conn.execute(db.nutrition_food.insert().values(
            provider="usda", source_id="1", name="Cheddar", basis="per_100g", serving_g=28,
            nutrients=inflated, data={"dataType": "Branded"}))
        conn.execute(db.logs.insert().values(kind="nutrition", date=date(2026, 4, 1), data=meal))
        migration.fix(conn)
        fixed = conn.execute(db.logs.select().where(db.logs.c.kind == "nutrition")).first().data
        food = conn.execute(db.nutrition_food.select()).first()
    assert food.nutrients["caloriesKcal"] == 393
    assert fixed["calories"] == 256.5
    assert fixed["ingredients"][1]["nutrientsPer100g"]["micronutrients"] == {"calciumMg": 110}


def test_one_sided_sets_count_both_sides(client):
    body = {"date": "2026-04-02", "name": "Legs", "requestId": "sides", "exercises": [
        {"name": "Bulgarian split squat", "sets": [{"reps": 10, "repsRight": 8, "weight": 20}]}]}
    assert client.post("workouts", json=body).status_code == 200
    assert client.get("daily", params={"date": "2026-04-02"}).json()["volume"] == 360


def test_meal_keeps_the_portion_size(client):
    body = {"date": "2026-04-03", "name": "Roti", "requestId": "portion", "ingredients": [{
        "name": "Roti", "quantity": 80, "preparation": "as entered", "servingG": 40, "servingName": "roti",
        "nutrientsPer100g": {"caloriesKcal": 300}}]}
    assert client.post("nutrition", json=body).status_code == 200
    saved = client.get("nutrition", params={"date": "2026-04-03"}).json()[0]
    assert (saved["calories"], saved["ingredients"][0]["servingName"]) == (240, "roti")


def test_food_brand_is_text():
    assert nutrition._brand(["xx:Chef Kim", "Amul"]) == "Chef Kim, Amul"
    assert nutrition._brand('{"xx:Chef Kim"}') == "Chef Kim"
    assert nutrition._brand(None) is None


def test_weight_carries_forward_and_sets_the_intake(client):
    assert client.post("weights", json={"date": "2026-04-01", "weight": 80, "requestId": "w"}).status_code == 200
    days = client.get("trends", params={"days": 7, "date": "2026-04-20"}).json()
    assert [day["weight"] for day in days] == [80] * 7
    client.put("goals", json={"goalType": "lose_weight", "targetWeight": 70, "heightCm": 180})
    goal = client.get("goals").json()
    # 80 kg: 1920 resting + 384 light activity - 500 is below resting, so resting. Protein is for 70 kg.
    assert (goal["calories"], goal["protein"], goal["currentWeight"]) == (1920, 140, 80)
    assert client.get("trends", params={"days": 7, "date": "2026-04-20"}).json()[0]["bmi"] == 24.7


def test_age_and_sex_refine_the_intake(client):
    client.post("weights", json={"date": "2026-04-01", "weight": 80, "requestId": "w"})
    body = {"goalType": "lose_weight", "heightCm": 180, "age": 30, "sex": "male"}
    assert client.put("goals", json=body).status_code == 200
    # Resting 1780 is the floor.
    assert client.get("goals").json()["calories"] == 1780
    client.put("goals", json={**body, "sex": "female"})
    assert client.get("goals").json()["calories"] == 1610


def test_a_workout_raises_only_its_own_day(client):
    client.post("weights", json={"date": "2026-04-01", "weight": 80, "requestId": "w"})
    workout = {"name": "Strength", "duration": 144, "exercises": [], "activityData": {"calories": 1178}}
    with db.engine.begin() as conn:
        # The 20th is a long walk without a workout; the 21st has the same session twice.
        for day, burned in (("2026-04-19", 1400), ("2026-04-20", 700), ("2026-04-21", 1100)):
            conn.execute(db.logs.insert().values(kind="zepp_steps", date=day, data={"steps": 5000, "calories": burned}))
        for day in ("2026-04-19", "2026-04-21", "2026-04-21"):
            conn.execute(db.logs.insert().values(kind="workouts", date=day, data={**workout, "date": day}))

    def intakes():
        days = client.get("trends", params={"days": 7, "date": "2026-04-21"}).json()
        return [day["targets"] and (day["targets"]["calories"], day["targets"]["workoutCalories"]) for day in days[-4:]]

    assert intakes() == [None] * 4
    client.put("goals", json={"goalType": "build_muscle", "heightCm": 180, "age": 30, "sex": "male"})
    # 1.2 x 1780 + 250, plus the strength cap of 5 x 80 kg x 2.4 h less the 178 resting kcal of those
    # 144 minutes, at most the day's total.
    assert intakes() == [(2390, 0), (3170, 780), (2390, 0), (3490, 1100)]
    # Only strength is capped: a run keeps what the band measured.
    with db.engine.begin() as conn:
        conn.execute(db.logs.insert().values(kind="workouts", date="2026-04-20", data={
            **workout, "date": "2026-04-20", "activityType": "running", "duration": 30, "activityData": {"calories": 400}}))
    assert intakes()[2] == (2750, 360)
    assert client.get("goals").json()["calories"] == 2390


def test_zepp_token_from_the_app_is_checked_encrypted_and_catches_up(client, monkeypatch):
    from zepp_export.client import ZeppClient
    from zepp_export.exceptions import ZeppAuthError

    monkeypatch.setenv("ZEPP_TOKEN", "old-deployed-token")
    monkeypatch.setenv("ZEPP_USER_ID", "42")
    fetched = []

    def steps(self, on):
        if self.token != "fresh-token-from-the-app":
            raise ZeppAuthError("expired")
        fetched.append((self.user_id, on))
        return {"date": on, "total_steps": 100}

    monkeypatch.setattr(ZeppClient, "get_steps", steps)
    monkeypatch.setattr(ZeppClient, "get_heart_rate", lambda self, on: [])
    monkeypatch.setattr(ZeppClient, "get_sleep", lambda self, on: {})
    monkeypatch.setattr(ZeppClient, "get_stress", lambda self, a, b: [])
    monkeypatch.setattr(ZeppClient, "_fetch_events_v2", lambda self, *args, **kwargs: [])
    monkeypatch.setattr(ZeppClient, "_request", lambda self, *args, **kwargs: {"data": {"summary": []}})

    today = datetime.now(zepp_sync.ZONE).date()
    assert client.post("zepp/sync", params={"date": str(today)}).status_code == 424
    status = client.get("zepp/status").json()
    assert not status["ok"] and "Settings" in status["message"]
    with db.engine.begin() as conn:
        last = (datetime.now(zepp_sync.ZONE) - timedelta(days=3)).isoformat(timespec="seconds")
        data = {"steps": {"error": "expired", "since": last, "ok": last}}
        conn.execute(db.logs.update().where(db.logs.c.kind == "zepp_status").values(data=data))

    refused = client.put("zepp/login", json={"token": "another-expired-token"})
    assert refused.status_code == 424 and "refused" in refused.json()["detail"]
    assert client.put("zepp/login", json={"token": "fresh-token-from-the-app"}).json() == {"daysToFetch": 3}
    assert client.get("zepp/status").json()["ok"]
    assert {on for _, on in fetched} == {str(today - timedelta(days=back)) for back in range(4)}
    with db.engine.connect() as conn:
        saved = conn.scalar(select(db.logs.c.data).where(db.logs.c.kind == "zepp_login"))
    assert "fresh" not in json.dumps(saved)
    # A changed API token cannot read it, so the deployed one is used again.
    monkeypatch.setenv("API_TOKEN", "x" * 32)
    assert zepp_sync._login() == ("old-deployed-token", "42")


@pytest.fixture
def server_lines(monkeypatch, tmp_path):
    """Turn the log file on for one test; call it for the raw text and the parsed lines."""
    names = ("fitnessbridge", "uvicorn", "zepp.scheduler")
    before = {name: list(logging.getLogger(name).handlers) for name in names}
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("ZEPP_USER_ID", "60417")
    server_log.start("api")

    def read():
        written = (tmp_path / "api.log").read_text()
        return written, [json.loads(line) for line in written.splitlines()]

    yield read
    for name in names:
        for handler in set(logging.getLogger(name).handlers) - set(before[name]):
            logging.getLogger(name).removeHandler(handler)
            handler.close()
    logging.getLogger("uvicorn.error").removeFilter(server_log._keep_message_private)
    server_log.log.propagate = True


def test_server_log_explains_faults_without_private_data(client, server_lines, monkeypatch):
    private = {"weight": 81.5, "food": "Paneer Tikka"}
    client.get("goals")
    client.get("nutrition/barcode/3017620422003x")
    stranger = client.get("http://test/wp-login-secret").status_code

    def off(url, **kwargs):
        if "3017620422003" in url:
            return httpx.Response(503, text=private["food"], request=httpx.Request("GET", url))
        raise httpx.ConnectTimeout(private["food"])

    monkeypatch.setattr(nutrition.httpx, "get", off)
    monkeypatch.delenv("USDA_FDC_API_KEY", raising=False)
    monkeypatch.delenv("USDA_API_KEY", raising=False)
    client.get("nutrition/barcode/3017620422003")
    client.get("nutrition/search", params={"q": private["food"]})

    def broken(*args, **kwargs):
        raise OperationalError(private["food"], private, ValueError(private["food"]))

    monkeypatch.setattr(main, "daily", broken)
    failed = client.get("daily", params={"date": day, "name": private["food"]})
    assert failed.status_code == 503

    def crash(*args, **kwargs):
        raise KeyError(private["food"])

    monkeypatch.setattr(main, "daily", crash)
    with pytest.raises(KeyError):
        client.get("daily")

    written, lines = server_lines()
    asked = [line for line in lines if line["message"] == "request"]
    assert [(line["route"], line["status"]) for line in asked] == [
        ("/api/v1/goals", 200), ("/api/v1/nutrition/barcode/{code}", 422), ("(no such page)", stranger),
        ("/api/v1/nutrition/barcode/{code}", 200), ("/api/v1/nutrition/search", 200), ("/api/v1/daily", 503), ("/api/v1/daily", 500),
    ]
    assert asked[1]["invalid"] == ["path.code: string_pattern_mismatch"]
    assert asked[5]["query"] == {"date": day, "name": "***"} and asked[5]["id"] == failed.headers["x-request-id"]
    assert asked[5]["error"][0]["type"] == "OperationalError" and asked[6]["error"][0]["type"] == "KeyError"
    assert any("in broken" in at or " broken:" in at for at in asked[5]["error"][0]["at"])
    # An answer of 200 can hide a service that is down; its own line shows it, under the same id.
    down = [line for line in lines if line["message"] == "outside call failed"]
    assert [(line["id"], line["error"][0]["type"]) for line in down] == [
        (asked[3]["id"], "HTTPStatusError"), (asked[4]["id"], "ConnectTimeout"),
    ]
    assert down[0]["error"][0]["status"] == 503
    for value in ("Paneer", "81.5", "3017620422003", "wp-login", main.token):
        assert value not in written


@pytest.mark.parametrize("text", [
    "Bearer abc.def", "me.too@example.co.in", "+91 98765 43210", "9876543210", "3017620422003", "10.0.0.12",
    "postgresql://fit:hunter2@db/x", "https://x.test/a?q=paneer&api_key=abc", "sk-proj-" + "a1B2" * 12, "user 60417",
])
def test_mask_hides_private_text(text, monkeypatch):
    monkeypatch.setenv("ZEPP_USER_ID", "60417")
    hidden = server_log.mask({"text": [text]}, server_log._secrets())["text"][0]
    assert "***" in hidden
    for part in ("abc", "example", "98765", "3017", "10.0", "hunter2", "paneer", "a1B2", "60417"):
        assert part not in hidden


def test_mask_leaves_what_finds_a_fault():
    kept = {"route": "/api/v1/workouts/{workout_id}", "day": "2026-12-29", "ms": 12345678,
            "id": "0b9a3c1e-5f0a-4b6e-9d53-2f6f0c1a7e11", "at": ["main.py:134 today: return daily(conn, date)"]}
    assert server_log.mask(kept) == kept


def test_every_log_line_reaches_oracle_once(tmp_path, monkeypatch):
    """Through an outage, half-written lines, files filling up and restarts."""
    got, up = [], True

    def send(name, entries):
        if not up:
            raise OSError
        got.extend(json.loads(line)["n"] for _, _, line in entries)

    def drain():
        while log_sender.send_new(str(tmp_path), send):
            pass

    monkeypatch.setattr(log_sender, "MOST", 700)
    handler = logging.handlers.RotatingFileHandler(tmp_path / "api.log", maxBytes=2000, backupCount=3)
    handler.setFormatter(server_log.JsonLines())
    count = 0

    def write(times):
        nonlocal count
        for _ in range(times):
            record = logging.makeLogRecord({"msg": "request", "facts": {"n": count}})
            handler.emit(record)
            count += 1

    write(3)
    drain()
    up = False
    write(50)  # rolls over more than once while Oracle is away
    assert (tmp_path / "api.log.2").exists()
    with pytest.raises(OSError):
        drain()
    up = True
    drain()
    handler.stream.write('{"n": ')
    handler.stream.flush()
    drain()
    assert got == list(range(count))
    handler.stream.write(f"{count}}}\n")
    handler.stream.flush()
    drain()
    drain()
    handler.close()
    assert got == list(range(count + 1))


def test_strangers_are_refused_before_their_body_is_read(client):
    for path in ("/api/v1/sync", "/api/v1/nutrition/label", "/mcp", "/docs", "/openapi.json", "/.env"):
        for authorization in (b"", b"Bearer " + b"x" * 40):
            assert _raw(path, authorization)[0]["status"] == 401, path
    assert client.get("http://test/openapi.json").status_code == 404
    assert client.get("http://test/health", headers={"Authorization": ""}).status_code == 200


def _raw(path, authorization):
    """Answers to a request whose body must never be asked for."""
    sent = []

    async def receive():
        raise AssertionError("the body was read")

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https", "path": path, "raw_path": path.encode(),
             "root_path": "", "query_string": b"", "headers": [(b"authorization", authorization), (b"content-length", b"999999999")],
             "client": ("203.0.113.9", 1), "server": ("test", 443)}
    asyncio.run(main.app(scope, receive, send))
    return sent


def test_web_app_can_read_a_refusal(client):
    origin = main.allowed_origins[0]
    answer = client.get("goals", headers={"Authorization": "bad", "Origin": origin})
    assert answer.status_code == 401 and answer.headers["access-control-allow-origin"] == origin
    asked = {"Origin": origin, "Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "authorization", "Authorization": ""}
    assert client.options("goals", headers=asked).status_code == 200


def test_bots_cannot_fill_the_log(client, server_lines, monkeypatch):
    clock = [6000.0]
    monkeypatch.setattr(server_log.time, "monotonic", lambda: clock[0])
    for _ in range(50):
        client.get("http://test/wp-admin", headers={"Authorization": ""})
    client.get("goals")  # the owner's requests are always written
    clock[0] += 60
    client.get("http://test/wp-admin", headers={"Authorization": ""})
    lines = [line for line in server_lines()[1] if line["message"] == "request"]
    assert [line["status"] for line in lines] == [401] * server_log.STRANGERS + [200, 401]
    assert lines[-1]["leftOut"] == 50 - server_log.STRANGERS and lines[-1]["reason"] == "Authentication required"


def _wipe():
    with db.engine.begin() as conn:
        for table in reversed(db.metadata.sorted_tables):
            conn.execute(table.delete())


def test_backup_brings_back_what_was_typed_and_not_the_zepp_login(client):
    client.put("goals", json={"goalType": "maintain", "heightCm": 175.5})
    meal = {"date": day, "name": "Dal – दाल", "calories": 301.7, "notes": 'a "quoted" line\nand 50% more'}
    assert client.post("nutrition", json=meal).status_code == 200
    client.post("nutrition/foods", json={"name": "Chikki", "barcode": "3017620422003", "nutrientsPer100g": {"caloriesKcal": 480.25}})
    client.post("workouts", json={"date": day, "name": "Legs", "startedAt": day + "T10:00:00Z", "duration": 45,
                                  "exercises": [{"name": "Squat", "sets": [{"reps": 5, "weight": 82.5}]}]})
    chat = str(uuid4())
    client.post("chat", json={"message": "How am I doing?", "chatId": chat})
    sync(client, "weight", [sample(metric="weight", unit="kg", value=81.35)])
    sync(client, "heartRate", [sample(metric="heartRate", unit="bpm", value=61)])
    with db.engine.begin() as conn:
        for kind in ("zepp_deleted", "zepp_login", "zepp_steps"):
            conn.execute(db.logs.insert().values(kind=kind, date=date(2026, 3, 8), data={"sourceId": "77"}))
        conn.execute(db.nutrition_content.insert().values({"Dish Name": "Poha", "Folate (µg)": 1.1}))

    def seen():
        rows = [client.get(path).json() for path in ("goals", "nutrition", "workouts", "weights", "nutrition/barcode/3017620422003", "chats", "chats/" + chat)]
        return json.loads(json.dumps(rows), object_hook=lambda item: {key: value for key, value in item.items() if key != "id"})

    before, (copy, counts) = seen(), backup.make()
    assert counts == {"logs": 4, "goals": 1, "nutrition_food": 1, "indian_food_nutrition_processed": 1, "samples": 1}
    with pytest.raises(SystemExit):
        backup.restore(copy)  # there is something here to lose
    assert seen() == before

    _wipe()
    with db.engine.begin() as conn:  # a new server has already asked Zepp
        conn.execute(db.logs.insert().values(kind="zepp_steps", date=date(2026, 3, 8), data={"steps": 1}))
        conn.execute(db.logs.insert().values(kind="workouts", date=date(2026, 3, 8), data={"source": "zepp", "sourceId": "77", "name": "x"}))
    assert backup.restore(copy) == counts
    assert seen() == before
    assert backup.make()[1] == counts
    with db.engine.connect() as conn:
        assert set(conn.scalars(select(db.logs.c.kind))) == {"nutrition", "workouts", "chat", "zepp_deleted", "zepp_steps"}
    assert client.post("nutrition", json=meal).status_code == 200  # new entries still get a free number


def lifts(name, *sets, side=False):
    return {"name": name, "sets": [
        {"weight": weight, "reps": reps, "setType": kind[0] if kind else "normal", **({"repsRight": reps} if side else {})}
        for weight, reps, *kind in sets
    ]}


LEGS = [
    lifts("Bulgarian split squat", (15, 12, "warm_up"), (30, 10), (40, 5), side=True),
    lifts("Leg press", (70, 12, "warm_up"), (140, 9), (180, 6)),
    lifts("Leg extension", (35, 12), (45, 12), (60, 7), (25, 16, "drop_set")),
    lifts("Leg curl", (40, 13), (50, 10), (60, 6), (25, 15, "drop_set")),
    lifts("Hanging Leg Raises", (0, 11), (0, 11), (0, 8)),
]
PUSH = [
    lifts("Incline dumbbell press", (25, 12), (35, 12), (35, 9), (35, 6)),
    lifts("Dumbbell bench press", (25, 13), (35, 11), (35, 8), (35, 11)),
    lifts("High to low cable fly", (20, 12), (20, 12), (30, 5), (30, 6)),
]


def train(client, date, exercises):
    return client.post("workouts", json={"date": date, "name": "Gym", "duration": 100, "exercises": exercises}).json()["id"]


def reviewed(client, ident, **params):
    reply = client.get(f"workouts/{ident}/review", params=params).json()
    return reply, {part["title"]: "\n".join(part["lines"]) for part in reply["sections"]}


def test_workout_review_finds_what_a_coach_would(client):
    for day in range(20, 30):
        tired = day >= 28
        body = {"date": f"2026-04-{day}", "name": "Food", "calories": 2000, "protein": 100}
        client.post("nutrition", json=body)
        at = f"2026-04-{day}T06:00:00Z"
        for metric, unit, value in (("hrv", "ms", 57 if tired else 82), ("restingHeartRate", "bpm", 60 if tired else 55)):
            row = {**sample(metric=metric, unit=unit, value=value), "start": at, "end": at}
            assert sync(client, metric, [row]).status_code == 200
    legs, push = train(client, "2026-04-28", LEGS), train(client, "2026-04-29", PUSH)

    reply, parts = reviewed(client, legs)
    assert reply["summary"].startswith("15 working sets · ")
    assert "Leg press, 180 kg × 6" in parts["Went well"] and "First time" in parts["Went well"]
    assert "split squat: 30 to 40 kg was a big jump. Reps fell from 10 to 5" in parts["To improve"]
    assert "Hamstrings got 4 sets this week against 8" in parts["To improve"]
    assert "Leg press" not in parts["To improve"]
    assert "Bulgarian split squat: 30 kg for 8–12 reps each side." in parts["Next time"]
    assert "Leg press: 140 kg for 8–12" in parts["Next time"]
    assert "Leg extension: 45 kg for 8–15" in parts["Next time"]
    assert "Hanging Leg Raises: aim for 12 reps" in parts["Next time"]
    assert "more tired than usual" in parts["Next time"]
    assert "HRV was 57 ms, below your usual 82" in parts["Recovery and food"]

    _, parts = reviewed(client, push)
    assert "Incline dumbbell press: reps fell from 12 to 6 at 35 kg. Rest 2–3 minutes" in parts["To improve"]
    assert "20 to 30 kg was a big jump. Reps fell from 12 to 5" in parts["To improve"]
    assert "Dumbbell bench press" not in parts["To improve"]
    assert "12 sets for chest in one session" in parts["To improve"]
    assert "High to low cable fly: 20 kg" in parts["Next time"]
    assert parts["Sets this week"].startswith("chest 12, ") and "quadriceps 8" in parts["Sets this week"]


def test_workout_review_compares_with_last_time_and_moves_the_weight_up(client):
    train(client, "2026-04-01", [lifts("Bench press", (60, 10)), lifts("Squat", (100, 8)), lifts("Pull-up", (0, 8))])
    second = train(client, "2026-04-08", [
        {"name": "Bench press", "sets": [{"weight": 60, "reps": reps, "restSeconds": 45} for reps in (12, 12, 12)]},
        {"name": "squat", "sets": [{"weight": 90, "reps": reps, "restSeconds": 45} for reps in (8, 5)]},
        lifts("Pull-up", (5, 6)),
    ])
    _, parts = reviewed(client, second)
    assert parts["Went well"] == "Bench press: new best, 60 kg × 12. Last time 60 kg × 10."
    assert "Bench press: go up to about 65 kg for 8 reps or more." in parts["Next time"]
    assert "squat: down from 100 kg × 8 to 90 kg × 8." in parts["To improve"]
    assert "You rested about 0:45 between them. Rest 2–3 minutes." in parts["To improve"]
    assert "more tired" not in parts["Next time"]  # nothing recorded is not bad recovery
    empty = client.post("workouts", json={"date": "2026-04-08", "name": "Run", "activityType": "running"}).json()["id"]
    assert reviewed(client, empty)[0]["summary"] == "No figures were recorded."
    assert client.get("workouts/999999/review").status_code == 404


def test_a_variant_of_a_planned_exercise_counts_as_done():
    def moved(name, sets=2):
        return {"type": "strength", "name": name, "sets": sets, "reps": "8-12", "weightKg": None}

    planned = {"day": "x", "focus": "Pull", "exercises": [moved("Lat pulldown"), moved("Seated cable row"), moved("Close grip lat pulls", 1), moved("Dumbbell curl")]}
    names = ("Close grip lat pull down", "Pull-up", "Wide grip seated rows", "Lat pulldown", "Inclined biceps curls", "Hammer curl", "Leg curl")
    found = plans._compare_day(planned, [{"exercises": [lifts(name, (40, 10), (40, 9)) for name in names]}])
    done = [move["done"] for move in found["moves"]]
    assert not done[0].startswith("Lat")  # the exercise itself is not named again
    assert [text.split(", ")[0] for text in done[1:]] == ["Wide grip seated rows", "Close grip lat pull down", "Inclined biceps curls"]
    assert found["extra"] == ["Pull-up", "Hammer curl", "Leg curl"] and found["status"] == "done"


def written(note="Smaller jumps.", *items):
    checks = [{"title": "Amount", "text": "About 10 sets would have suited."}]
    return said(json.dumps({"note": note, "checks": checks, "items": [{"title": title, "text": text} for title, text in items]}))


def test_workout_review_is_written_once_kept_and_reaches_the_coach(client, monkeypatch):
    ident = train(client, "2026-04-28", LEGS)
    assert "advice" not in reviewed(client, ident, explain=True)[0]  # AI is off
    sent = fake_ai(monkeypatch, 429, written("Smaller jumps.", ("Leg press", "Stay at 140 kg.")), called("get_workout_review", workout_date="2026-04-28"), said("Good."), written("Again."))
    assert "limit" in reviewed(client, ident, explain=True)[0]["notice"]
    for explain in (True, True, False):  # once written, it comes with the figures
        reply, parts = reviewed(client, ident, explain=explain)
        assert reply["advice"] == "Smaller jumps." and parts["Coach on each exercise"] == "Leg press: Stay at 140 kg."
    assert parts["Verdict"] == "Amount: About 10 sets would have suited."
    assert len(sent) == 2 and "Leg press: 140 kg" in sent[1]["input"][0]["content"]
    asked = json.loads(sent[1]["input"][0]["content"])
    assert asked["recentWorkouts"] and asked["days"]["days"] and asked["exercises"][0]["sets"]
    client.post("chat", json={"message": "How was my workout?"})
    found = json.loads(sent[-1]["input"][-1]["output"])
    assert found[0]["workout"] == "Gym" and "To improve" in [part["title"] for part in found[0]["sections"]]
    # Changed sets need new words, written as they are saved.
    client.put(f"workouts/{ident}", json={"date": "2026-04-28", "name": "Gym", "exercises": LEGS[:1]})
    assert len(sent) == 5 and reviewed(client, ident)[0]["advice"] == "Again."
    client.delete(f"workouts/{ident}")
    with db.engine.connect() as conn:
        assert not conn.scalar(db.sa.select(db.sa.func.count()).where(db.logs.c.kind == "review"))


def test_a_run_is_reviewed_when_it_is_saved(client, monkeypatch):
    client.put("goals", json={"age": 26})
    sent = fake_ai(monkeypatch, written("Steady.", ("Pace", "Start slower.")))
    client.post("workouts", json={"date": "2026-04-20", "name": "Run", "activityType": "running", "duration": 20, "activityData": {"distanceKm": 3}})
    # 0.0045 degrees of latitude is 500 m; the second kilometre is slower.
    route = [[17 + 0.0045 * step, 78, seconds, beats, 0] for step, seconds, beats in ((0, 0, 100), (1, 180, 140), (2, 360, 150), (3, 570, 170), (4, 780, 180))]
    run = {"date": "2026-04-28", "name": "Run", "activityType": "running", "duration": 13, "route": route,
           "activityData": {"distanceKm": 2.01, "averagePace": "6:28", "averageHeartRate": 155, "maxHeartRate": 180}}
    ident = client.post("workouts", json=run).json()["id"]
    assert len(sent) == 2
    reply, parts = reviewed(client, ident)
    assert reply["advice"] == "Steady." and parts["Coach on this session"] == "Pace: Start slower."
    assert reply["summary"] == "2.01 km · 0h 13m · 6:28 /km · 155 bpm"
    assert "155 bpm, 80% of the maximum estimated from your age. It peaked at 180 bpm." in parts["Effort"]
    assert "Km 1: 5:58 /km at 145 bpm\nKm 2: 6:58 /km at 175 bpm" in json.loads(sent[1]["input"][0]["content"])["figures"]
    assert "Each kilometre" not in parts  # the app draws them
    assert parts["Times before"] == "2026-04-20: 3.00 km · 0h 20m"
    client.post("workouts", json={"date": "2026-04-28", "name": "Stray", "activityType": "running", "duration": 0.5})
    assert len(sent) == 2 and len(client.get("workouts").json()) == 3


def test_food_reviews_and_the_morning_plan_are_written_once(client, monkeypatch):
    clock = [datetime(2026, 4, 29, 4, tzinfo=UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].replace(tzinfo=tz)

    monkeypatch.setattr(reviews, "datetime", Clock)
    reviews._failures.clear()

    def meal(day, calories):
        client.post("nutrition", json={"date": day, "name": "Dal", "calories": calories, "protein": 20})

    def advice(note):
        return {"note": note, "actions": []}

    def get(day, kind, **params):
        return client.get(f"days/{day}/{kind}", params=params).json()

    today, yesterday = "2026-04-29", "2026-04-28"
    meal(yesterday, 1500)
    meal(today, 400)
    plan = {"headline": "Go easy.", "recovery": advice("Slept."), "training": advice("Rest."), "food": advice("Eat.")}
    assert get(yesterday, "food", create=True) == {"review": None, "notice": None}  # AI is off
    sent = fake_ai(monkeypatch, said(json.dumps(advice("Low on protein."))), said(json.dumps(plan)), said(json.dumps(advice("Better."))), 500)
    reviews.catch_up()
    reviews.catch_up()
    assert len(sent) == 1 and get(yesterday, "food")["review"]["note"] == "Low on protein."
    assert get(today, "food", create=True)["review"] is None  # the day is not over
    assert "10 AM" in get(today, "plan", create=True)["notice"] and len(sent) == 1  # and the night's sleep is not in
    clock[0] = clock[0].replace(hour=10)
    reviews.catch_up()
    assert get(today, "plan", create=True) == {"review": plan, "notice": None} and len(sent) == 2
    asked = json.loads(sent[1]["input"][0]["content"])
    assert asked["yesterdaysReviews"] == {"food": "Low on protein."} and asked["plannedToday"] is None
    clock[0] = clock[0].replace(hour=22)
    reviews.catch_up()
    assert get(today, "food")["review"]["note"] == "Better." and len(sent) == 3
    meal(today, 300)  # eaten after the review: it no longer fits, and a failing AI is not asked for ever
    for _ in range(5):
        reviews.catch_up()
    assert get(today, "food")["review"] is None and len(sent) == 6
    clock[0] = datetime(2026, 4, 30, 9, tzinfo=UTC)
    assert get(today, "plan")["review"] == plan  # still there the day after
    assert client.get("days/2026-04-29/other").status_code == 422


def test_chat_streams_the_words_then_the_saved_reply(client, monkeypatch):
    events = [
        {"type": "response.output_text.delta", "delta": "Slept "},
        {"type": "response.output_text.delta", "delta": "well."},
        {"type": "response.completed", "response": {"status": "completed", "output": said("Slept well."), "usage": {"total_tokens": 10}}},
    ]

    @contextmanager
    def stream(method, url, **kwargs):
        assert kwargs["json"]["stream"]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        yield httpx.Response(200, request=httpx.Request(method, url), text=body)

    monkeypatch.setenv("COACH_KEY", "test")
    monkeypatch.setattr("ai.httpx.stream", stream)
    chat_id = str(uuid4())
    sent = client.post("chat/stream", json={"message": "Hi", "chatId": chat_id})
    assert sent.headers["content-type"].startswith("text/event-stream")
    got = [json.loads(line[6:]) for line in sent.text.splitlines() if line]
    assert got[:2] == [{"delta": "Slept "}, {"delta": "well."}] and got[2]["reply"]["text"] == "Slept well."
    assert client.get("chats/" + chat_id).json() == [{"title": "Hi", "reply": got[2]["reply"]}]


def test_plan_job_runs_three_coaches_and_redrafts_on_request(client, monkeypatch):
    def advice(note):
        return said(json.dumps({"note": note, "actions": []}))

    def week(summary):
        return said(json.dumps({"summary": summary, "days": []}))

    def settled():
        for _ in range(200):
            found = client.get("plans/latest").json()
            if found["status"] != "drafting":
                return found
            sleep(0.05)
        raise AssertionError("the plan job never finished")

    assert client.get("plans/latest").json() is None
    assert client.post("plans", json={}).status_code == 409  # AI is off
    sent = fake_ai(monkeypatch, advice("Rested."), week("First."), advice("Eat."), advice("Tired."), week("Easier."), advice("Eat more."))
    assert client.post("plans", json={"training": {"strength": 8}}).status_code == 422
    plan_id = client.post("plans", json={"request": "Build muscle", "training": {"strength": 3, "running": None}}).json()["id"]
    first = {"summary": "First.", "days": [], "recovery": {"note": "Rested.", "actions": []}, "nutrition": {"note": "Eat.", "actions": []}}
    assert settled() == {"id": plan_id, "status": "waiting", "plan": first, "progress": None, "error": None}
    assert json.loads(sent[1]["input"][0]["content"])["training"] == {"strength": 3, "running": None}
    assert "Rested." in sent[1]["input"][0]["content"] and "First." in sent[2]["input"][0]["content"]  # each hands on to the next
    client.post(f"plans/{plan_id}/decision", json={"approve": False, "change": "Make it easier"})
    assert settled()["plan"]["summary"] == "Easier."
    assert "Make it easier" in sent[4]["input"][0]["content"] and '"running":null' in sent[4]["input"][0]["content"] and "First." in sent[4]["input"][0]["content"]
    client.post(f"plans/{plan_id}/decision", json={"approve": True})
    assert settled()["status"] == "saved" and len(sent) == 6
    assert client.post(f"plans/{plan_id}/decision", json={"approve": True}).status_code == 409


def test_checkin_compares_the_approved_plan_with_what_was_logged(client, monkeypatch):
    def reply(**answer):
        return said(json.dumps(answer))

    def settled():
        for _ in range(200):
            found = client.get("plans/latest").json()
            if found["status"] != "drafting":
                return found
            sleep(0.05)
        raise AssertionError("the plan job never finished")

    monkeypatch.setattr(plans, "MAIN_MUSCLES", ("chest",))  # this week only benches
    monkeypatch.setattr(reviews, "after_workout", lambda ident: None)
    today = datetime.now(UTC).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    moves = [
        {"type": "strength", "name": "Bench press", "sets": 2, "reps": "6-8", "weightKg": 60, "restSeconds": 120},
        {"type": "running", "name": "Easy run", "sets": 1, "reps": "20 minutes", "weightKg": None, "restSeconds": 60},
        {"type": "custom", "name": "Easy walk", "sets": 1, "reps": "10 minutes", "weightKg": None, "restSeconds": 60},
    ]
    days = [{"day": "Day " + day, "focus": "Push", "exercises": moves} for day in (yesterday, (today + timedelta(days=1)).isoformat())]
    advice, week = reply(note="Fine.", actions=[]), reply(summary="Week.", days=days)
    sent = fake_ai(monkeypatch, advice, week, advice, reply(note="Benched.", actions=[]), advice, week, advice)
    plan_id = client.post("plans", json={}).json()["id"]
    assert "checkin" not in settled()["plan"]  # nothing approved yet
    assert client.get("plans/approved").json() is None
    client.post(f"plans/{plan_id}/decision", json={"approve": True})
    settled()
    assert client.get("plans/latest").json()["progress"]["days"][0]["status"] == "none"
    bench(client, yesterday, 60)
    progress = client.get("plans/latest").json()["progress"]
    day = progress["days"][0]
    assert day["status"] == "partly" and [(move["suggested"], move["done"]) for move in day["moves"]] == [("2 × 6-8 · 60 kg", "6 × 60 kg"), ("20 minutes", None), ("10 minutes", None)]
    assert progress["week"] == [{"type": "strength", "suggested": 2, "done": 1}, {"type": "running", "suggested": 2, "done": 0}]
    assert progress["sets"] == {"suggested": 4, "done": 1}  # the warm-up is not a working set
    workout = client.get("workouts").json()[0]["id"]
    assert client.get(f"workouts/{workout}/review").json()["sections"][0] == {
        "title": "Suggested and done",
        "lines": ["Bench press: suggested 2 × 6-8 · 60 kg, did 6 × 60 kg.", "Easy run: suggested 20 minutes, not done.", "Easy walk: suggested 10 minutes, not done.", "Sets that day: 2 suggested, 1 done, 1 fewer than planned."],
    }
    client.post("plans", json={})
    draft = settled()
    assert draft["plan"]["checkin"]["note"] == "Benched." and draft["progress"] == progress  # the draft shows how last week went
    assert "checkin" not in client.get("plans/approved").json()  # the new draft is not the week to train by yet
    asked = json.loads(sent[3]["input"][0]["content"])["data"]["done"]
    assert asked == progress
    assert "Benched." in sent[5]["input"][0]["content"]  # the training coach hears it


def test_a_plan_that_leaves_out_a_main_muscle_is_sent_back_once(client, monkeypatch):
    def week(*names):
        moves = [{"type": "strength", "name": name, "sets": 3, "reps": "8-10", "weightKg": None, "restSeconds": 90} for name in names]
        return said(json.dumps({"goal": "Grow.", "summary": "Week.", "days": [{"day": "Day 2026-04-29", "focus": "Lift", "exercises": moves}]}))

    def settled():
        for _ in range(200):
            found = client.get("plans/latest").json()
            if found["status"] != "drafting":
                return found
            sleep(0.05)
        raise AssertionError("the plan job never finished")

    today = datetime.now(UTC).date().isoformat()
    bench(client, today, 60)
    client.post("workouts", json={"date": today, "name": "Watch", "activityType": "strength", "duration": 60})
    advice = said(json.dumps({"note": "Fine.", "actions": []}))
    push = ("Bench press", "Overhead press", "Leg press", "Leg curl")
    sent = fake_ai(monkeypatch, advice, week(*push), week(*push, "Lat pulldown"), advice, advice, week(*push), week(*push), advice)
    client.post("plans", json={})
    assert [move["name"] for move in settled()["plan"]["days"][0]["exercises"]][-1] == "Lat pulldown"
    data = json.loads(sent[1]["input"][0]["content"])["data"]
    assert data["muscles"]["back"] == {"last7Days": 0, "last28Days": 0} and data["muscles"]["chest"]["last7Days"] == 1
    assert data["sessionsWithoutExercises"] == 1 and data["nextTime"]["Bench press"].startswith("Bench press: 60 kg")
    assert "no direct exercise for back." in json.loads(sent[2]["input"][0]["content"])["changeWanted"]
    client.post("plans", json={"request": "Nothing for my back"})
    assert settled()["status"] == "waiting" and len(sent) == 8  # asked again once, then left as it is


def test_the_morning_plan_is_only_written_again_when_the_session_changes(client, monkeypatch):
    now = datetime.now(UTC)
    today, calls, night = now.date(), [], {"sleep": 340, "hrv": 80}
    usual = {"sleep": 450, "hrv": 80, "restingHeartRate": 55}
    day = {"day": f"Day {today}", "focus": "Pull", "exercises": [{"type": "strength", "name": "Row", "sets": 3, "reps": "8", "weightKg": 40, "restSeconds": 60}]}
    monkeypatch.setattr(reviews, "datetime", type("Noon", (datetime,), {"now": classmethod(lambda cls, zone=None: datetime(today.year, today.month, today.day, 12, tzinfo=zone))}))
    monkeypatch.setattr(plans, "approved", lambda: {"days": [day]})
    monkeypatch.setattr(plans, "_totals", lambda *_: [usual] * 7 + [{**usual, **night}])
    monkeypatch.setattr(reviews.coach_tools, "get_days", lambda *_: {"days": [dict(night)]})
    monkeypatch.setattr(reviews.ai, "enabled", lambda: True)
    monkeypatch.setattr(reviews.ai, "read", lambda *_: calls.append(1) or {"headline": "x"})

    def opened(**readings):
        night.update(readings)
        reviews.morning(today, "UTC", True)
        return len(calls)

    assert opened() == 1
    assert opened() == 1
    assert opened(sleep=345) == 1  # still one set less: nothing new to say
    assert opened(hrv=60) == 2  # now half the work
    assert opened(hrv=59) == 2
    assert opened(sleep=460) == 3  # the rest of the night synced after the plan was written
    assert opened(sleep=465) == 3
    assert opened(sleep=500) == 4  # no lighter or heavier session, but the hours it quotes are now wrong


def test_todays_session_gets_lighter_after_a_bad_night(client, monkeypatch):
    def nights(sleep, hrv=80, pulse=55):
        return [{"sleep": 450, "hrv": 80, "restingHeartRate": 55}] * 7 + [{"sleep": sleep, "hrv": hrv, "restingHeartRate": pulse}]

    def move(kind, sets, reps, weight=None):
        return {"type": kind, "name": "Row", "sets": sets, "reps": reps, "weightKg": weight, "restSeconds": 60}

    today = datetime.now(UTC).date()
    day = {"day": f"Day {today}", "focus": "Pull", "exercises": [move("strength", 3, "8-10", 35), move("strength", 1, "8", 2), move("running", 1, "20-30 minutes")]}

    def fitted(*night):
        found = plans.adjust(day, nights(*night))
        return found.get("level"), [(item["sets"], item["reps"], item["weightKg"]) for item in found["exercises"]]

    assert fitted(450) == (None, [(3, "8-10", 35), (1, "8", 2), (1, "20-30 minutes", None)])
    assert fitted(340) == ("easier", [(2, "8-10", 35), (1, "8", 2), (1, "15-25 minutes", None)])
    assert fitted(340, 60) == ("light", [(2, "8-10", 30), (1, "8", 2), (1, "10-20 minutes", None)])
    assert fitted(290) == fitted(340, 60)
    assert fitted(340, 60, 60) == ("rest", [])
    assert plans.adjust(day, nights(None, None, None)) == day  # nothing recorded is not a bad night

    # The app gets the lighter day, the stored plan stays, and doing the lighter day counts as done.
    yesterday = (today - timedelta(days=1)).isoformat()
    week = {"goal": "", "summary": "", "days": [{**day, "day": f"Day {yesterday}", "exercises": day["exercises"][:1]}, day]}
    with db.engine.begin() as conn:
        conn.execute(db.logs.insert().values(kind="plan", date=today, data={"status": "saved", "at": datetime.now(UTC).isoformat(), "plan": week}))
    monkeypatch.setattr(plans, "_totals", lambda first, last, zone: [{"date": (today - timedelta(days=back)).isoformat(), "sleep": 340 if back < 2 else 450} for back in range(8, -1, -1)])
    train(client, yesterday, [lifts("Row", (35, 8), (35, 8))])
    first, now = client.get("plans/approved").json()["days"]
    assert "level" not in first and now["level"] == "easier" and now["full"] == day and now["exercises"][0]["sets"] == 2
    assert now["reasons"] == ["You slept 5h 40m. Aim for 7 to 8 hours."]
    assert plans.approved() == week
    done = client.get("plans/latest").json()["progress"]["days"][0]
    assert done["status"] == "done" and done["level"] == "easier" and done["moves"][0]["suggested"] == "2 × 8-10 · 35 kg"
    monkeypatch.setattr(plans, "adjust", lambda planned, days: {**planned, "level": "rest", "exercises": []})
    assert plans._due(week["days"][0], today, [], [{"exercises": []}]) == week["days"][0]  # trained anyway: against the full one


def test_a_planned_day_is_judged_by_its_training():
    def move(kind, name, sets=1):
        return {"type": kind, "name": name, "sets": sets, "reps": "8", "weightKg": None, "restSeconds": 60}

    def status(moves, *sessions):
        return plans._compare_day({"day": "x", "focus": "x", "exercises": moves}, list(sessions))["status"]

    squats = {"activityType": "strength", "exercises": [{"name": "Squat", "sets": [{"reps": 8, "weight": 60}] * 2}]}
    watch, run = {"activityType": "strength", "duration": 60}, {"activityType": "running", "duration": 20}
    legs = [move("strength", "squat", 2), move("custom", "Easy walk")]
    assert status(legs, squats) == "done"  # the walk is a bonus
    assert status([move("strength", "Squat", 3)], squats) == "partly"
    assert status(legs, watch) == "done"  # a watch cannot tell the sets
    assert status(legs, run) == "other" and status(legs) == "none"
    assert status([], run) == "extra" and status([]) == "rest"


def test_chats_are_saved_listed_and_deleted(client, monkeypatch):
    first, second = str(uuid4()), str(uuid4())
    fake_ai(monkeypatch, said("Slept well."), said("Eat more."), 429, said("Not kept."))
    client.post("chat", json={"message": "How did I sleep?", "chatId": first})
    client.post("chat", json={"message": "And food?", "chatId": second})
    failed = client.post("chat", json={"message": "Again?", "chatId": first}).json()
    client.post("chat", json={"message": "From an older app"})
    monkeypatch.delenv("COACH_KEY")
    weekly = client.post("reports", json={"period": "weekly", "chatId": second}).json()

    found = client.get("chats").json()
    assert [(chat["id"], chat["title"], chat["questions"]) for chat in found] == [(second, "And food?", 2), (first, "How did I sleep?", 2)]
    assert client.get("chats/" + first).json() == [
        {"title": "Again?", "reply": failed},
        {"title": "How did I sleep?", "reply": {"text": "Slept well.", "advice": "Slept well.", "sections": []}},
    ]
    assert client.get("chats/" + second).json()[0] == {"title": "Weekly review", "reply": weekly}
    assert client.delete("chats/" + first).status_code == 200
    assert client.delete("chats/" + first).status_code == client.get("chats/" + first).status_code == 404
    assert [chat["id"] for chat in client.get("chats").json()] == [second]
    assert client.get("chats/not-an-id").status_code == 422


def slept(client, date_, bed, minutes, hrv=80, nap=False):
    """One night of deep, light, a minute awake and REM, by the clock in New York."""
    zone = ZoneInfo("America/New_York")
    at = datetime.combine(date.fromisoformat(date_), datetime.min.time(), zone) + timedelta(minutes=bed)
    rows, start = [], at
    for stage, length in (("deep", 60), ("core", minutes - 160), ("awake", 1), ("rem", 100), *([("awake", 300), ("core", 30)] if nap else [])):
        rows.append({**sample(metric="sleep", unit="min", value=length, stage=stage), "start": start.isoformat(), "end": (start + timedelta(minutes=length)).isoformat()})
        start += timedelta(minutes=length)
    assert sync(client, "sleep", rows).status_code == 200
    beat = {**sample(metric="hrv", unit="ms", value=hrv), "start": start.isoformat(), "end": start.isoformat()}
    assert sync(client, "hrv", [beat]).status_code == 200


def test_sleep_review_compares_weeks_and_reaches_the_coach(client, monkeypatch):
    look = coach_tools.for_coach("America/New_York")["get_sleep_review"][1]
    slept(client, "2026-04-20", 0, 480)
    assert look("2026-04-20")["what stands out"] == ["Only 1 of the last 7 nights has a record, too few to compare."]
    for at in range(7, 14):
        slept(client, f"2026-04-{at:02d}", -30, 480)  # asleep at 23:30, across midnight
    for at in range(14, 20):
        slept(client, f"2026-04-{at}", 60 if at % 2 else 180, 400, hrv=60, nap=at == 19)
    found = look("2026-04-19")
    assert found["night"] == {
        "woke up on": "2026-04-19", "asleep": "7h 10m", "deep": "1h 0m", "REM": "1h 40m", "light": "4h 30m", "awake": "5h 1m",
        "fell asleep": "01:00", "woke up": "07:41", "HRV": "60 ms",
    }
    week, before = found["last 7 nights, averages"], found["the 7 nights before, averages"]
    assert week["nights recorded"] == "7 of 7" and before["nights recorded"] == "6 of 7"
    assert before["asleep"] == "8h 0m" and before["fell asleep"] == "23:30" and before["bedtime usually varies by"] == "0h 0m"
    assert "Bedtime was irregular, from 23:30 to 03:00." in found["what stands out"]
    assert "HRV was 17 ms lower." in found["what stands out"]
    assert look("2026-05-20")["night"]["note"] == "No sleep was recorded."

    sent = fake_ai(monkeypatch, called("get_sleep_review", night_date="2026-04-19"), said("Go to bed earlier."))
    assert client.post("chat", json={"message": "Analyse my sleep", "timeZone": "America/New_York"}).json()["text"] == "Go to bed earlier."
    assert json.loads(sent[-1]["input"][-1]["output"]) == found


def test_food_search_puts_own_foods_before_the_databases(client, monkeypatch):
    monkeypatch.setattr(nutrition, "_answered", {"orange", "egg"})
    per100 = {"caloriesKcal": 47.33, "micronutrients": {}}
    with db.engine.begin() as conn:
        conn.execute(db.nutrition_content.insert(), [{"Dish Name": "Orange"}, {"Dish Name": "Egg"}])
        for name in ("Orange", "Egg"):
            nutrition._cache(conn, {"provider": "usda", "sourceId": name, "name": name, "nutrients": per100})

    def eat(name, source, source_id, nutrients=per100):
        meal = {"date": day, "name": name, "mealType": "snack", "ingredients": [{
            "name": name, "quantity": 100, "preparation": "raw", "source": source, "sourceId": source_id, "servingG": 131, "nutrientsPer100g": nutrients}]}
        assert client.post("nutrition", json=meal).status_code == 200

    def search(query):
        return [(food["provider"], food["name"]) for food in client.get("nutrition/search", params={"q": query}).json()]

    # Added but never eaten.
    for name in ("Orange juice from home", "Egg Omelette ( 1 Egg )"):
        assert client.post("nutrition/foods", json={"name": name, "nutrientsPer100g": per100}).status_code == 200
    assert search("orange") == [("custom", "Orange juice from home"), ("indb", "Orange"), ("usda", "Orange")]

    # Logged under its name, as the app does with a food just added, and saved nowhere else.
    eat("Orange", "custom", "orange")
    eat("Orange", "usda", "Orange")
    eat("Orange", "usda", "Orange")
    assert search("orange") == [("usda", "Orange"), ("custom", "Orange"), ("custom", "Orange juice from home"), ("indb", "Orange")]
    found = client.get("nutrition/search", params={"q": "orange"}).json()[1]
    assert found["nutrients"]["caloriesKcal"] == 47.33 and found["servingG"] == 131

    # The same food under its name and under our id is one food, and one without values is no use.
    eat("Egg Omelette ( 1 Egg )", "custom", "egg omelette ( 1 egg )")
    eat("Egg mystery", "custom", None, None)
    assert search("egg") == [("custom", "Egg Omelette ( 1 Egg )"), ("indb", "Egg"), ("usda", "Egg")]


def test_food_search_finds_a_logged_meal_by_name(client, monkeypatch):
    monkeypatch.setattr(nutrition, "_answered", {"shake", "banana", "protein shake"})

    def part(name, grams, kcal, **micros):
        return {"name": name, "quantity": grams, "preparation": "raw", "source": "usda", "sourceId": name,
                "nutrientsPer100g": {"caloriesKcal": kcal, "proteinG": 10, "micronutrients": micros}}

    name = "Protein Shake (1 banana, 50g strawberry)"
    meal = {"date": day, "name": name, "mealType": "breakfast", "ingredients": [part("Banana", 100, 90, sodiumMg=1), part("Milk", 300, 60, sodiumMg=50)]}
    assert client.post("nutrition", json=meal).status_code == 200
    assert client.post("nutrition", json={"date": day, "name": "Shake outside", "mealType": "snack", "calories": 300}).status_code == 200

    def search(query):
        return client.get("nutrition/search", params={"q": query}).json()

    [shake] = search("shake")
    assert (shake["name"], shake["provider"], shake["servingG"]) == (name, "custom", 400)
    assert (shake["nutrients"]["caloriesKcal"], shake["nutrients"]["proteinG"], shake["nutrients"]["carbsG"]) == (67.5, 10, None)
    assert shake["nutrients"]["micronutrients"] == {"sodiumMg": 37.75}
    assert [food["name"] for food in search("banana")] == [name, "Banana"]

    # Logged again as one food, it stays one result with the same total.
    again = {"date": day, "name": name, "mealType": "snack", "ingredients": [{
        "name": name, "quantity": 400, "preparation": "as entered", "source": "custom", "sourceId": shake["sourceId"],
        "servingG": 400, "nutrientsPer100g": shake["nutrients"]}]}
    assert client.post("nutrition", json=again).json()["calories"] == 270
    assert [food["name"] for food in search("protein shake")] == [name]


def test_a_failed_change_keeps_the_draft_and_a_later_one_uses_fresh_data(client, monkeypatch):
    def advice(note):
        return said(json.dumps({"note": note, "actions": []}))

    def week(summary):
        return said(json.dumps({"goal": "Grow.", "summary": summary, "days": []}))

    def settled():
        for _ in range(200):
            found = client.get("plans/latest").json()
            if found["status"] != "drafting":
                return found
            sleep(0.05)
        raise AssertionError("the plan job never finished")

    def decide(**answer):
        assert client.post(f"plans/{plan_id}/decision", json=answer).status_code == 200
        return settled()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=3)

    # The first change fails after the recovery coach has already answered.
    sent = fake_ai(monkeypatch, advice("Rested."), week("First."), advice("Eat."), advice("Lost."), 500, advice("Tired."), week("Second."), advice("Eat more."), 500)
    plan_id = client.post("plans", json={}).json()["id"]
    first = settled()
    failed = decide(approve=False, change="Easier")
    assert failed["status"] == "waiting" and failed["error"] and failed["plan"] == first["plan"]

    monkeypatch.setattr(plans, "datetime", Later)
    second = decide(approve=False, change="Shorter")
    assert (second["status"], second["error"], second["plan"]["summary"]) == ("waiting", None, "Second.")
    asked = json.loads(sent[5]["input"][0]["content"])
    assert asked["today"].endswith(Later.now(UTC).date().isoformat())
    assert asked["changeWanted"] == "Shorter" and asked["previousAnswer"]["note"] == "Rested."

    # Approving after another failure keeps the draft as it was shown, without asking the AI.
    assert decide(approve=False, change="Longer")["plan"] == second["plan"]
    count = len(sent)
    saved = decide(approve=True)
    assert saved["status"] == "saved" and saved["plan"] == second["plan"] and len(sent) == count


def test_the_coach_can_look_up_the_approved_week(client, monkeypatch):
    look = coach_tools.for_coach("UTC")["get_plan"][1]
    assert "No week" in look()["note"]
    today = datetime.now(UTC).date()
    move = {"type": "strength", "name": "Row", "sets": 3, "reps": "8", "weightKg": 40, "restSeconds": 60}
    week = {"goal": "", "summary": "", "days": [{"day": f"Day {today}", "focus": "Pull", "exercises": [move]}]}
    with db.engine.begin() as conn:
        conn.execute(db.logs.insert().values(kind="plan", date=today, data={"status": "saved", "at": datetime.now(UTC).isoformat(), "plan": week}))
    monkeypatch.setattr(plans, "_totals", lambda *_: [{"sleep": 450}] * 7 + [{"sleep": 340}])
    sent = fake_ai(monkeypatch, called("get_plan"), said("Row, two sets."))
    assert client.post("chat", json={"message": "What should I train today?"}).json()["text"] == "Row, two sets."
    found = json.loads(sent[-1]["input"][-1]["output"])["days"][0]
    assert found["level"] == "easier" and found["exercises"][0]["sets"] == 2


def test_the_morning_plan_follows_a_changed_goal_but_not_the_weight(client, monkeypatch):
    today, calls = datetime.now(UTC).date(), []
    monkeypatch.setattr(reviews, "datetime", type("Noon", (datetime,), {"now": classmethod(lambda cls, zone=None: datetime(today.year, today.month, today.day, 12, tzinfo=zone))}))
    monkeypatch.setattr(reviews.ai, "enabled", lambda: True)
    monkeypatch.setattr(reviews.ai, "read", lambda *_: calls.append(1) or {"headline": "x"})

    def opened(**goals):
        assert client.put("goals", json=goals).status_code == 200
        reviews.morning(today, "UTC", True)
        return len(calls)

    assert opened(goalType="build_muscle", currentWeight=70) == 1
    assert opened(goalType="build_muscle", currentWeight=71) == 1
    assert opened(goalType="lose_weight", currentWeight=71) == 2
    assert opened(goalType="lose_weight", injuries="Sore shoulder") == 3


def test_background_reviews_wait_for_the_limit_and_try_again_later(client, monkeypatch):
    clock, spent, asked = [datetime(2026, 4, 28, 22, tzinfo=UTC)], [True], []
    monkeypatch.setattr(reviews, "datetime", type("Clock", (datetime,), {"now": classmethod(lambda cls, zone=None: clock[0].replace(tzinfo=zone))}))
    monkeypatch.setattr(reviews.ai, "spent", lambda: spent[0])
    reviews._failures.clear()

    def attempt(times):
        for _ in range(times):
            reviews._attempt("food:2026-04-28", lambda: asked.append(1) or {"notice": "Failed"})
        return len(asked)

    assert attempt(5) == 0  # the day's limit is reached: nothing asked, nothing held against it
    spent[0] = False
    assert attempt(5) == 3
    clock[0] += timedelta(hours=8)
    assert attempt(5) == 6


@pytest.mark.parametrize(("name", "group"), [
    ("Close-grip lat pulldown", "back"), ("Close grip cable row", "back"), ("Close-grip bench press", "triceps"), ("Bench press close grip", "triceps"),
    ("Triceps pushdown", "triceps"), ("Dumbbell press", "chest"), ("Machine press", "chest"), ("Incline dumbbell press", "chest"), ("Push press", "shoulders"),
    ("Landmine press", "shoulders"), ("Seated dumbbell press", "shoulders"), ("Overhead press", "shoulders"), ("Leg press", "quadriceps"),
    ("Pike push-up", "shoulders"), ("Dumbbell pullover", "back"), ("Glute ham raise", "hamstrings"), ("Cable pull-through", "glutes"),
])
def test_exercises_count_for_their_main_muscle(name, group):
    assert workout_review.muscle(name) == group


def test_a_body_scan_is_read_checked_kept_and_compared(client, monkeypatch):
    photo = {"photos": ["data:image/jpeg;base64,AAAA"]}

    def sheet(**found):
        return said(json.dumps({"readable": True, "date": "2026-04-20", "weight": 80.0, "muscle": 36.0, "fatPercent": 20.0, "fatMass": 16.0, "history": [], **found}))

    past = [
        {"date": "2026-01-10", "weight": 82.0, "muscle": 35.0, "fatPercent": 23.0},
        {"date": "2026-02-10", "weight": None, "muscle": None, "fatPercent": None},  # crossed out
        {"date": "2026-04-20", "weight": 80.0, "muscle": 36.0, "fatPercent": 20.0},  # the scan itself
    ]
    advice = said(json.dumps({"note": "More muscle, less fat.", "actions": ["Scan again in May."]}))
    sent = fake_ai(monkeypatch, sheet(history=past, visceralFat=500), sheet(date=None, muscle=None, fatMass=30.0), sheet(weight=None), advice)
    read = client.post("body/read", json=photo).json()
    assert read == {
        "date": "2026-04-20", "values": {"weight": 80.0, "muscle": 36.0, "fatPercent": 20.0, "fatMass": 16.0},  # 500 is no visceral fat level
        "earlier": [{"date": "2026-01-10", "values": {"weight": 82.0, "muscle": 35.0, "fatPercent": 23.0}}], "warnings": [],
    }
    assert client.get("body").json() == []  # nothing is kept before it is checked
    assert len(client.post("body/read", json=photo).json()["warnings"]) == 3
    assert client.post("body/read", json=photo).status_code == 424

    def save(**item):
        return client.post("body", json=item)

    assert save(date="2026-04-20", values={"weight": 800}).status_code == 422
    found = save(**{key: read[key] for key in ("date", "values", "earlier")}).json()
    assert [scan["date"] for scan in found] == ["2026-04-20", "2026-01-10"]
    assert found[0]["rows"][:3] == [
        {"key": "weight", "label": "Weight", "value": "80 kg", "change": "-2", "since": "2026-01-10"},
        {"key": "muscle", "label": "Muscle", "value": "36 kg", "change": "+1", "since": "2026-01-10"},
        {"key": "fatPercent", "label": "Body fat", "value": "20%", "change": "-3", "since": "2026-01-10"},
    ]
    assert "change" not in found[0]["rows"][3]  # the old scan had no fat mass

    # The review is written once, and again only when the scans change.
    def review(**params):
        return client.get("body/2026-04-20/review", params=params).json()["review"]

    assert review() is None
    assert review(create=True)["note"] == review(create=True)["note"] == "More muscle, less fat." and len(sent) == 4
    asked = json.loads(sent[3]["input"][0]["content"])
    assert asked["since"] == "2026-01-10" and len(asked["allScans"]) == 2
    assert client.get("body/2026-04-21/review", params={"create": True}).json()["review"] is None

    # A second save of the day replaces it, and never the earlier scans already kept.
    again = save(date="2026-04-20", values={"weight": 81}, earlier=[{"date": "2026-01-10", "values": {"weight": 99}}]).json()
    assert [scan["values"]["weight"] for scan in again] == [81, 82] and review() is None
    assert [scan["weight"] for scan in coach_tools.for_coach("UTC")["get_body_scans"][1]()] == [82, 81]
    assert [scan["date"] for scan in client.delete("body/2026-04-20").json()] == ["2026-01-10"]
    assert client.delete("body/2026-04-20").status_code == 404
