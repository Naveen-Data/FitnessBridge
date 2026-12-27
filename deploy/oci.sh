#!/usr/bin/env bash
set -euo pipefail
umask 077
root="$HOME/fitnessbridge"
env_file="$root/.env"
if [[ ! -s "$env_file" ]]; then
  echo "Configure ~/fitnessbridge/.env on the VM before deploying."
  exit 1
fi
export API_BIND=127.0.0.1
export FITNESS_IMAGE="fitnessbridge-api:$1"
compose=(docker compose --project-name fitnessbridge --env-file "$env_file"
  -f compose.yaml -f compose.oci.yaml)
"${compose[@]}" config --quiet
"${compose[@]}" build api
"${compose[@]}" up -d --wait --wait-timeout 120 db
if [[ $("${compose[@]}" exec -T db psql -U fitness -d fitness -Atc "SELECT to_regclass('public.alembic_version') IS NOT NULL") == t ]]; then
  mkdir -p "$root/backups"
  backup="$root/backups/$(date -u +%Y%m%dT%H%M%SZ).dump"
  "${compose[@]}" exec -T db pg_dump -U fitness -Fc fitness > "$backup"
fi
"${compose[@]}" up -d --no-build --wait --wait-timeout 120
host=$("${compose[@]}" exec -T api printenv MCP_ALLOWED_HOSTS)
url="https://$host"
curl -fsS --retry 12 --retry-all-errors --retry-delay 5 --max-time 10 "$url/health"
[[ $(curl -sS -o /dev/null -w '%{http_code}' "$url/api/v1/goals") == 401 ]]
"${compose[@]}" exec -T api python -c '
import os, sys, httpx
response = httpx.get(sys.argv[1], headers={"Authorization": "Bearer " + os.environ["API_TOKEN"]})
response.raise_for_status()
' "$url/api/v1/goals"
ln -sfn "$PWD" "$root/current"
