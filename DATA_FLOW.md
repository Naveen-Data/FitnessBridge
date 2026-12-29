# FitnessBridge data flow

```mermaid
flowchart TB
  subgraph Phone[iPhone app]
    UI[Today · Recovery · Nutrition · Training · Coach · Settings]
    HEALTH[Apple Health]
    STRAP[Helio strap over Bluetooth]
    LOCAL[On the phone<br/>server login · cached data · unsent heart rate]
  end

  subgraph Server[Server]
    API[API and MCP<br/>one token for everything]
    SYNC[Zepp schedule<br/>every 10 minutes]
    CALC[Daily figures<br/>source choice · workout merging · calorie targets]
    AI[AI coach · label reading · speech and photo logging]
  end

  subgraph DB[PostgreSQL]
    SAMPLES[(samples)]
    LOGS[(logs)]
    GOALS[(goals)]
    FOODS[(nutrition_food<br/>nutrition_content)]
    SUM[(summaries)]
  end

  ZEPP[Zepp cloud]
  FOODAPI[Open Food Facts · USDA]
  OPENAI[OpenAI]
  LANGFUSE[Langfuse]
  OCILOG[OCI Logging]
  BUCKET[OCI Object Storage]

  HEALTH -->|weight; the rest only while Zepp fails| UI
  STRAP -->|live heart rate during workouts| UI
  UI <--> LOCAL
  UI <-->|HTTPS| API

  ZEPP --> SYNC
  ZEPP -->|refresh from the app| API
  SYNC --> SAMPLES & LOGS
  API --> SAMPLES & LOGS & GOALS & FOODS
  API <-->|food search and barcodes| FOODAPI

  SAMPLES & LOGS & GOALS --> CALC
  CALC <--> SUM
  CALC --> API

  API --> AI
  AI <-->|question, looked-up figures, photos| OPENAI
  AI -.->|optional record of each question| LANGFUSE
  API & SYNC -.->|masked logs| OCILOG
  SYNC -.->|daily backup| BUCKET
```

Dotted lines are optional and off until their settings are filled in.

## Where each figure comes from

| Shown in the app | Source | Stored in |
| --- | --- | --- |
| Sleep, heart rate, HRV, resting heart rate | Zepp; Apple Health while Zepp fails | `samples` |
| Steps and active calories | Zepp; Apple Health while Zepp fails | `logs` from Zepp, `samples` from Apple Health |
| Stress and training load | Zepp | `logs` |
| Weight | Apple Health, or typed in; a typed weight wins for its day | `samples`, `logs` |
| Live heart rate in a workout | Helio strap over Bluetooth | `samples` |
| Workouts | The app, Zepp and Apple Health, combined when their times overlap | `logs`; Apple Health's own records also in `samples` |
| Route, pace, splits and climb | The iPhone's GPS | `logs`, with the workout |
| Meals | Typed, searched, scanned, spoken or photographed | `logs` |
| Foods | Your own, Open Food Facts and USDA | `nutrition_food` |
| Indian foods | A table loaded once by hand | `nutrition_content` |
| Goals and body details | Typed in | `goals` |
| Daily calorie and macro targets | Worked out from weight, goal and that day's workouts | Not stored |
| Daily totals | Worked out from the above | `summaries`, a cache that can be rebuilt |

## Rules that keep the data clean

- **Zepp first.** While the server reports Zepp as working, the app uploads only weight from Apple Health. When Zepp fails, it uploads the other metrics from the day of the failure on.
- **No double readings.** A repeated reading is stored once. Its original IDs are kept, so a deletion in Apple Health still removes it.
- **No double workouts.** Workouts are matched when saved and once more each day. A manual merge is allowed only when the times overlap.
- **Repeated saves are safe.** Meals, weights and workouts carry a request ID, so a retry does not create a second entry.
- **Backups skip what Zepp can send again.** [README.md](README.md#backups) lists what is included.
