#!/usr/bin/env bash
set -euo pipefail
umask 077
root="$HOME/fitnessbridge"
env_file="$root/.env"
mkdir -p "$root"
tmp_env=$(mktemp "$root/.env.XXXXXX")
trap 'rm -f "$tmp_env"' EXIT
cat > "$tmp_env"
if ! grep -q '^DATABASE_URL=.' "$tmp_env" || ! grep -q '^API_TOKEN=.' "$tmp_env" || ! grep -q '^FITNESS_HOST=.' "$tmp_env"; then
  echo "Deployment environment is missing required settings."
  exit 1
fi
chmod 600 "$tmp_env"
mkdir -p "$root/backups"
backup="$root/backups/$(date -u +%Y%m%dT%H%M%SZ).dump"
set -a
source "$tmp_env"
set +a
python3 -c '
import os, sys, urllib.parse
url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
parts = urllib.parse.urlsplit(url)
if parts.scheme != "postgresql" or not parts.hostname or not parts.username or not parts.password:
    raise SystemExit("DATABASE_URL must be a PostgreSQL URL with credentials")
os.environ.update({"PGHOST": parts.hostname, "PGPORT": str(parts.port or 5432), "PGUSER": urllib.parse.unquote(parts.username), "PGPASSWORD": urllib.parse.unquote(parts.password), "PGDATABASE": parts.path.lstrip("/").split("?", 1)[0]})
os.execvp("pg_dump", ["pg_dump", "--format=custom"])
' > "$backup.partial"
mv "$backup.partial" "$backup"
export FITNESS_IMAGE="fitnessbridge-api:$1"
compose=(docker compose --project-name fitnessbridge --env-file "$tmp_env"
  -f compose.oci.yaml)
"${compose[@]}" config --quiet
"${compose[@]}" build --pull api  # --pull: with the latest security fixes underneath
mv -f "$tmp_env" "$env_file"
trap - EXIT
compose=(docker compose --project-name fitnessbridge --env-file "$env_file"
  -f compose.oci.yaml)
# Docker makes the log folder as root; the app runs as "coach". Logs are never worth failing a deploy for.
"${compose[@]}" run --rm --no-deps -T --user root --entrypoint "" api sh -c 'chown coach:coach /logs && chmod 755 /logs' </dev/null || echo "Log folder not ready."
if ! "${compose[@]}" up -d --no-build --wait --wait-timeout 120; then
  "${compose[@]}" logs --tail 60 api 2>&1 | python3 -c '
import os, sys, urllib.parse
data = sys.stdin.read()
password = urllib.parse.urlsplit(os.environ["DATABASE_URL"]).password
for value in (os.environ["DATABASE_URL"], password, urllib.parse.unquote(password), os.environ["API_TOKEN"]):
    if value:
        data = data.replace(value, "***")
print(data)
'
  exit 1
fi
url="https://$FITNESS_HOST"
curl -fsS --retry 12 --retry-all-errors --retry-delay 5 --max-time 10 "$url/health"
[[ $(curl -sS -o /dev/null -w '%{http_code}' "$url/api/v1/goals") == 401 ]]
"${compose[@]}" exec -T api python -c '
import os, sys, httpx
response = httpx.get(sys.argv[1], headers={"Authorization": "Bearer " + os.environ["API_TOKEN"]})
response.raise_for_status()
' "$url/api/v1/goals"
ln -sfn "$PWD" "$root/current"
if docker container inspect fitnessbridge-proxy-1 >/dev/null 2>&1; then
  docker stop fitnessbridge-proxy-1
  docker rm fitnessbridge-proxy-1
fi
