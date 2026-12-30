# FitnessBridge server

The private server behind the [FitnessBridge app](https://github.com/Naveen-Data/FitnessBridge_mobile). It collects one person's health data from Zepp and Apple Health, stores meals, workouts and goals, and answers the app, the AI coach and MCP clients. It is written in Python with FastAPI and PostgreSQL.

- [Run it locally](#run-it-locally)
- [Settings](#settings)
- [Deploy](#deploy)
- [Backups](#backups)
- [Logs](#logs)
- [AI and privacy](#ai-and-privacy)
- [How the numbers are worked out](#how-the-numbers-are-worked-out)

[DATA_FLOW.md](DATA_FLOW.md) shows where each figure comes from and where it is stored.

## Run it locally

You need Docker with Compose. For a fresh checkout, create the private settings file once:

```sh
umask 077
test -e .env || printf 'POSTGRES_PASSWORD=%s\nAPI_TOKEN=%s\n' \
  "$(openssl rand -hex 24)" "$(openssl rand -hex 32)" > .env
```

Start PostgreSQL and the API, which applies the database migrations by itself:

```sh
docker compose up --build
```

Check it from another terminal. Expect `{"status":"ok"}`:

```sh
curl -fsS http://127.0.0.1:8000/health
```

For an iPhone on the same trusted Wi-Fi, start it with `API_BIND=0.0.0.0 docker compose up --build`. Plain HTTP can be read by others on the network, so use HTTPS for anything remote and never open port 8000 to the internet.

The app asks for the API token. On macOS, copy it with the first command and clear the clipboard afterwards with the second:

```sh
sed -n 's/^API_TOKEN=//p' .env | tr -d '\n' | pbcopy
```

```sh
pbcopy < /dev/null
```

`docker compose down` stops everything and keeps the data in a Docker volume.

The local setup has no Zepp schedule, log files or backups; those run only on the deployed server. Of the optional settings below, `compose.yaml` passes on only the `COACH_` and `MCP_` ones. To use others locally, add them to a `compose.override.yaml`.

### Tests

Always name the database. Without `DATABASE_URL` in front, the code uses the one in `.env`, which may hold real records.

```sh
docker run -d --name fb-test -p 127.0.0.1:54329:5432 -e POSTGRES_HOST_AUTH_METHOD=trust postgres:17
```

```sh
cd backend
DATABASE_URL=postgresql://postgres@127.0.0.1:54329/postgres \
  API_TOKEN=local-test-token-0123456789-0123456789 uv run --frozen pytest -q
```

```sh
uvx ruff check .
```

Remove the test database with `docker rm -f -v fb-test`.

## Settings

Never commit any of these. On GitHub, keep keys, tokens and `DATABASE_URL` as secrets.

| Setting | Needed | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | Yes | PostgreSQL 15 or newer. Compose builds it locally from `POSTGRES_PASSWORD`. |
| `API_TOKEN` | Yes | The one token that opens all records. At least 32 characters for a deploy. |
| `FITNESS_HOST` | Deploy | Public host name, without `https://`. |
| `ZEPP_TOKEN`, `ZEPP_USER_ID` | No | Zepp sign-in. It can also be entered in the app, which takes priority. |
| `ZEPP_BASE_URL` | No | Zepp's server for your region. |
| `COACH_KEY` | No | OpenAI key. Setting it turns every AI feature on. |
| `COACH_MODEL`, `COACH_URL` | No | Another model, or another HTTPS address that speaks OpenAI's Responses API. |
| `LANGFUSE_PROJECT_ID`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` | No | Record AI questions in Langfuse. |
| `USDA_FDC_API_KEY` | No | Adds USDA FoodData Central to the food search. |
| `OPENFOODFACTS_CONTACT_EMAIL` | No | Contact address sent to Open Food Facts with each request. |
| `OCI_BACKUP_BUCKET` | No | Object Storage bucket for daily backups. |
| `OCI_LOG_ID` | No | OCI Logging log that receives the server logs. |
| `MCP_ALLOWED_HOSTS`, `MCP_ALLOWED_ORIGINS` | No | Hosts and web origins allowed to use `/mcp`. |

### When the Zepp token expires

Zepp tokens expire. The app then shows a notice and uses Apple Health until you paste a new token under **Settings → Zepp**, which also explains where to find it. The server checks the token with Zepp, stores it encrypted, and needs no deploy. The encryption depends on `API_TOKEN`, so after changing that, paste the Zepp token again.

## Deploy

A push to `main`, or a manual run of **Deploy FitnessBridge to OCI**, starts [the workflow](.github/workflows/deploy-oci.yml). It then waits for approval:

1. Open the run under **Actions**.
2. Choose **Review deployments → production → Approve and deploy**.

`main` accepts changes only through a pull request, and only `main` can deploy.

The workflow copies the code to an Oracle Cloud VM over SSH and runs [deploy/oci.sh](deploy/oci.sh). The script saves a database dump on the VM, builds the image, applies migrations, starts the containers and checks that the site answers and refuses requests without the token.

The VM needs Docker with Compose, `pg_dump`, a PostgreSQL database named `fitness` with a `fitness_app` account, and an HTTPS proxy that forwards `FITNESS_HOST` to `127.0.0.1:8000`. Besides the settings above, the workflow needs `OCI_HOST`, `OCI_USER`, `OCI_SSH_KEY` and `OCI_KNOWN_HOSTS`.

Two containers run there:

- `api` serves the app and MCP clients.
- `zepp-sync` fetches from Zepp every 10 minutes. Once a day it also re-reads yesterday, refreshes 30 days of charts, merges duplicate workouts and makes the backup.

## Backups

With `OCI_BACKUP_BUCKET` set, a compressed copy goes to Object Storage once a day and after each restart. A failed backup is tried again after 10 minutes.

- **Included:** meals, workouts, weights, goals, coach chats, saved foods, the Indian food table, and weight and workout records from Apple Health.
- **Left out:** what Zepp can send again, the AI usage count and the saved Zepp login.

The server signs in as itself, so there is no key to store. Put the VM in a dynamic group and allow it only to create objects, so that nobody who gets into the server can read or delete older copies:

```text
Allow dynamic-group <group> to manage objects in tenancy where all {target.bucket.name='<bucket>', request.permission='OBJECT_CREATE'}
```

To restore, download a copy in the Oracle console, put it on the VM and run this there. `90` is how many past days to fetch from Zepp again:

```sh
docker exec -i fitnessbridge-api-1 python backup.py restore 90 < copy.json.gz
```

A restore is all or nothing. It refuses to run if the database already has goals, meals, weights, coach chats or app workouts.

The dumps that `deploy/oci.sh` saves in `~/fitnessbridge/backups` cover the whole database, but they are on the same VM.

## Logs

The deployed server writes one JSON object per line to `/var/log/fitnessbridge` on the VM: `api.log` for requests and `sync.log` for the Zepp schedule and backups. Lines from one request share an `id`. Health figures, foods, search words and messages are not logged, and each line is masked in case something private slips in.

```sh
tail -f /var/log/fitnessbridge/api.log
```

With `OCI_LOG_ID` set, the server also sends these lines to OCI Logging. The VM's dynamic group needs this policy:

```text
Allow dynamic-group <group> to use log-content in tenancy
```

## AI and privacy

Setting `COACH_KEY` turns on the AI coach, reading food labels from photos, and logging food and workouts from speech or photos. Without it the coach gives the app's own review of the numbers, and nothing goes to an AI provider.

When AI is on, OpenAI (or the address in `COACH_URL`) receives:

- your question as you wrote it, and earlier turns of the conversation
- the figures the coach looks up to answer it, such as sleep, workouts, meals, weight, age and sex
- the review of a strength workout, when you open it in the app
- the text and photos you send for logging, with names of foods and exercises you use often

Use stops for the day at 200,000 tokens and starts again at midnight UTC. The app shows how much is used.

Conversations with the coach are saved in the database until you delete them in the app. A deleted chat stays in backups made before that, and in Langfuse. The coach itself sees only the last six turns of the open conversation.

If Langfuse is set up, it receives the same questions, looked-up figures and answers, with photos replaced by a note of their size.

**Access.** Every address except `/health` needs the token, including `/mcp`. The interactive API pages are turned off. The token opens all records, so treat it like a password.

**MCP.** Any MCP client that can send an `Authorization: Bearer` header can connect to `/mcp`. The tools only read data.

## How the numbers are worked out

- **Sources:** Zepp comes first. Apple Health fills in when Zepp fails, and always provides weight.
- **Sleep:** a night runs from 6 PM to 6 PM and belongs to the day you wake up. Awake time does not count.
- **Sleep review:** for the coach, the server compares the last 7 nights with the 7 before and with the last 30: time asleep, stages, bedtime, waking time, HRV and resting heart rate. A nap does not count as bedtime. Fewer than 4 recorded nights are not compared.
- **Workouts:** records of one session from the app, Zepp and Apple Health are combined when their times overlap. Sessions whose times do not overlap cannot be merged by hand.
- **Daily calories:** resting energy × 1.2, plus what the day's workouts burned, adjusted for the goal: −500 kcal to lose weight, +250 to build muscle, +400 to gain weight. Strength sessions count for at most 5 kcal per kg an hour, because bands read lifting high. Resting energy uses the Mifflin-St Jeor formula once height, age and sex are known, and 24 kcal per kg until then.
- **Workout review:** the server works out everything in it, and the AI only explains it. It compares each exercise with last time, points out falling reps and big weight jumps, and counts the week's sets per muscle. HRV, resting heart rate and sleep are held against your own last 14 days. For next time it adds reps first, up to 12 (15 for small moves), then weight.
- **Macros:** protein is 1.6 to 2.0 g per kg depending on the goal, fat is a quarter of the calories, and carbs are the rest.
- **Food search:** foods and named meals you have eaten come first, most often eaten on top. A meal of several foods is offered as one food, with the whole meal as its serving. Then foods you added, the Indian food table and saved results, then Open Food Facts and USDA. Everything those two find is saved, so the same search is answered from the database next time.

These are estimates, not medical advice.
