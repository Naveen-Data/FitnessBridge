from datetime import date as Date
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


def zone(value):
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Invalid time zone") from exc
    return value


Zone = Annotated[str, AfterValidator(zone)]
Name = Annotated[str, Field(min_length=1, max_length=120)]
Amount = Annotated[float, Field(ge=0, le=20000)]
Mass = Annotated[float, Field(ge=0.1, le=1000)]
Metric = Literal[
    "steps",
    "activeCalories",
    "heartRate",
    "restingHeartRate",
    "hrv",
    "sleep",
    "oxygen",
    "weight",
    "workout",
]
units = {
    "steps": "count",
    "activeCalories": "kcal",
    "heartRate": "bpm",
    "restingHeartRate": "bpm",
    "hrv": "ms",
    "sleep": "min",
    "oxygen": "%",
    "weight": "kg",
    "workout": "min",
}


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False
    )


class Sample(Model):
    uuid: UUID
    metric: Metric
    start: AwareDatetime
    end: AwareDatetime
    source: Annotated[str, Field(min_length=1, max_length=512)]
    unit: str
    value: float | None = Field(None, ge=0, le=1e9)
    stage: Literal["core", "deep", "rem", "awake", "asleep", "inBed"] | None = None
    workout: Name | None = None

    @model_validator(mode="after")
    def validate_sample(self):
        if self.start > self.end or self.unit != units[self.metric]:
            raise ValueError("Invalid interval or unit")
        if self.metric == "sleep" and self.stage is None:
            raise ValueError("Missing stage")
        if self.metric not in ("workout", "sleep") and self.value is None:
            raise ValueError("Missing value")
        return self


class Batch(Model):
    metric: Metric
    samples: list[Sample] = Field(max_length=2000)
    deletedIds: list[UUID] = Field(max_length=2000)
    timeZone: Zone

    @model_validator(mode="after")
    def validate_batch(self):
        if any(s.metric != self.metric for s in self.samples):
            raise ValueError("Mixed metric batch")
        return self


class Ingredient(Model):
    name: Name
    quantity: Annotated[float, Field(gt=0, le=100000)]
    preparation: Annotated[str, Field(min_length=1, max_length=40)]
    source: Literal["indb", "usda", "open_food_facts", "custom"] = "custom"
    sourceId: Annotated[str, Field(min_length=1, max_length=180)] | None = None
    nutrientsPer100g: "NutritionProfile | None" = None
    # The user's usual portion, such as one roti of 40 g.
    servingG: Annotated[float, Field(gt=0, le=100000)] | None = None
    servingName: Annotated[str, Field(min_length=1, max_length=40)] | None = None


class NutritionProfile(Model):
    caloriesKcal: Amount | None = None
    proteinG: Amount | None = None
    carbsG: Amount | None = None
    fatG: Amount | None = None
    fiberG: Amount | None = None
    micronutrients: dict[str, Amount] = Field(default_factory=dict, max_length=80)


class CustomNutritionFood(Model):
    name: Name
    brand: Annotated[str, Field(max_length=240)] | None = None
    nutrientsPer100g: NutritionProfile
    servingG: Annotated[float, Field(gt=0, le=100000)] | None = None
    barcode: Annotated[str, Field(pattern=r"^\d{8,14}$")] | None = None

    @model_validator(mode="after")
    def validate_nutrients(self):
        if not any(value is not None for value in (
            self.nutrientsPer100g.caloriesKcal,
            self.nutrientsPer100g.proteinG,
            self.nutrientsPer100g.carbsG,
            self.nutrientsPer100g.fatG,
            self.nutrientsPer100g.fiberG,
        )) and not self.nutrientsPer100g.micronutrients:
            raise ValueError("Enter at least one nutrient value")
        return self


Photo = Annotated[str, Field(pattern=r"^data:image/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$", max_length=4_000_000)]


class Label(Model):
    # Photos of one packet as data URLs, at most about 3 MB each.
    photos: list[Photo] = Field(min_length=1, max_length=3)


class BodyValues(Model):
    """One body composition result. Each limit is the largest or smallest believable value."""

    weight: Annotated[float, Field(ge=20, le=400)]
    muscle: Annotated[float, Field(ge=5, le=100)] | None = None
    fatPercent: Annotated[float, Field(ge=1, le=75)] | None = None
    fatMass: Annotated[float, Field(ge=0.5, le=250)] | None = None
    visceralFat: Annotated[float, Field(ge=1, le=60)] | None = None
    waistHip: Annotated[float, Field(ge=0.5, le=1.6)] | None = None
    score: Annotated[float, Field(ge=1, le=150)] | None = None
    restingEnergy: Annotated[float, Field(ge=500, le=5000)] | None = None
    water: Annotated[float, Field(ge=5, le=150)] | None = None
    protein: Annotated[float, Field(ge=1, le=60)] | None = None
    mineral: Annotated[float, Field(ge=0.5, le=20)] | None = None
    leftArm: Annotated[float, Field(ge=0.2, le=20)] | None = None
    rightArm: Annotated[float, Field(ge=0.2, le=20)] | None = None
    trunk: Annotated[float, Field(ge=5, le=100)] | None = None
    leftLeg: Annotated[float, Field(ge=1, le=40)] | None = None
    rightLeg: Annotated[float, Field(ge=1, le=40)] | None = None


class PastScan(Model):
    date: Date
    values: BodyValues


class BodyScan(PastScan):
    # Printed on the same sheet; kept only for days without a scan of their own.
    earlier: list[PastScan] = Field(default_factory=list, max_length=20)


class UsualFood(Model):
    name: Name
    servingG: Annotated[float, Field(gt=0, le=100000)] | None = None
    servingName: Annotated[str, Field(max_length=40)] | None = None


class Spoken(Model):
    text: Annotated[str, Field(min_length=2, max_length=600)]
    # Foods the user logs often, so "two rotis" means their roti.
    usual: list[UsualFood] = Field(default_factory=list, max_length=40)


class Capture(Model):
    text: Annotated[str, Field(max_length=1000)] = ""
    photos: list[Photo] = Field(default_factory=list, max_length=3)
    usual: list[UsualFood] = Field(default_factory=list, max_length=40)
    # Names the app knows, so the same exercise keeps one history.
    exercises: list[Name] = Field(default_factory=list, max_length=300)
    expect: Literal["any", "workout"] = "any"
    # The app can open a photographed body composition sheet. Older ones cannot.
    scans: bool = False
    timeZone: Zone = "UTC"

    @model_validator(mode="after")
    def validate_content(self):
        if len(self.text) < 2 and not self.photos:
            raise ValueError("Say something or add a photo")
        return self


class LogEntry(Model):
    requestId: Annotated[str, Field(min_length=1, max_length=160)] | None = None


class Food(LogEntry):
    date: Date
    name: Name
    mealType: Literal["breakfast", "lunch", "snack", "dinner"] = "snack"
    notes: Annotated[str, Field(max_length=2000)] = ""
    calories: Amount | None = None
    protein: Amount | None = None
    carbs: Amount | None = None
    fat: Amount | None = None
    fiber: Amount | None = None
    micronutrients: dict[str, Amount] = Field(default_factory=dict, max_length=80)
    ingredients: list[Ingredient] = Field(default_factory=list, max_length=100)


class Weight(LogEntry):
    date: Date
    weight: Mass


class Lift(Model):
    reps: int = Field(ge=1, le=1000)
    # One-sided exercises: reps is the left side and this is the right.
    repsRight: int | None = Field(None, ge=0, le=1000)
    weight: float = Field(ge=0, le=2000)
    setType: Literal["normal", "warm_up", "drop_set", "failure"] = "normal"
    workSeconds: int | None = Field(None, ge=0, le=86400)
    restSeconds: int | None = Field(None, ge=0, le=86400)


class Exercise(Model):
    name: Name
    sets: list[Lift] = Field(min_length=1, max_length=100)


ActivityType = Literal["strength", "running", "hyrox", "boxing", "swimming", "cycling", "mma", "custom"]


class Workout(LogEntry):
    startedAt: AwareDatetime | None = None
    date: Date
    name: Name
    source: Literal["fitnessbridge", "zepp", "apple_health"] = "fitnessbridge"
    sourceId: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    activityType: ActivityType = "strength"
    exercises: list[Exercise] = Field(default_factory=list, max_length=100)
    duration: Annotated[float, Field(ge=0, le=100000)] | None = None
    split: str | None = Field(None, max_length=80)
    workoutDay: str | None = Field(None, max_length=80)
    muscleGroups: list[Name] = Field(default_factory=list, max_length=30)
    activityData: dict[str, str | float | int | bool | None] = Field(
        default_factory=dict, max_length=40
    )
    notes: str | None = Field(None, max_length=2000)
    # GPS track: [latitude, longitude] and optionally moving seconds, bpm and metres climbed.
    route: list[Annotated[list[float], Field(min_length=2, max_length=5)]] = Field(default_factory=list, max_length=500)

    @field_validator("route")
    @classmethod
    def validate_route(cls, points):
        if any(not (-90 <= point[0] <= 90 and -180 <= point[1] <= 180) for point in points):
            raise ValueError("Route points must be valid coordinates")
        return points

    @model_validator(mode="after")
    def validate_source_id(self):
        if self.source != "fitnessbridge" and self.sourceId is None:
            raise ValueError("Synced workouts require a stable sourceId")
        return self


class WorkoutMerge(Model):
    ids: list[int] = Field(min_length=2, max_length=50)


class Goals(Model):
    calories: Amount | None = None
    protein: Amount | None = None
    carbs: Amount | None = None
    fat: Amount | None = None
    currentWeight: Mass | None = None
    targetWeight: Mass | None = None
    heightCm: Annotated[float, Field(ge=80, le=250)] | None = None
    goalType: Literal["lose_weight", "maintain", "build_muscle", "gain_weight"] | None = None
    age: Annotated[int, Field(ge=13, le=120)] | None = None
    sex: Literal["male", "female"] | None = None
    # What the coach plans around.
    experience: Literal["beginner", "intermediate", "advanced"] | None = None
    equipment: Literal["gym", "dumbbells", "none"] | None = None
    injuries: Annotated[str, Field(max_length=300)] | None = None


class ZeppLogin(Model):
    token: Annotated[str, Field(pattern=r"^[!-~]+$", min_length=20, max_length=4000)]
    userId: Annotated[str, Field(pattern=r"^\d{1,20}$")] | None = None


class Report(Model):
    timeZone: Zone = "UTC"
    period: Literal["daily", "weekly"] = "daily"
    chatId: UUID | None = None


class Turn(Model):
    question: str = Field(min_length=1, max_length=1000)
    answer: str = Field(min_length=1, max_length=8000)


class PlanRequest(Model):
    timeZone: Zone = "UTC"
    request: str = Field(default="", max_length=500)
    # Sessions wanted this week, by type; null lets the coach decide how many. Empty leaves the types to the coach too.
    training: dict[ActivityType, Annotated[int, Field(ge=1, le=7)] | None] = Field(default_factory=dict)


class PlanDecision(Model):
    approve: bool
    change: str = Field(default="", max_length=500)


class Chat(Model):
    timeZone: Zone = "UTC"
    message: str = Field(min_length=1, max_length=1000)
    history: list[Turn] = Field(default_factory=list, max_length=6)
    chatId: UUID | None = None  # the conversation to save it under; older apps send none
