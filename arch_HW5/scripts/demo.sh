#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
DAY=$(date -u -v-1d +%F 2>/dev/null || date -u -d yesterday +%F)
curl -fsS -X POST "http://localhost:${AGGREGATOR_PORT:-8086}/recalculate?date=$DAY"
printf '\n'
docker compose exec -T clickhouse clickhouse-client --user cinema --password cinema_local --database cinema --query 'SELECT event_id,user_id,event_type,timestamp,progress_seconds FROM events ORDER BY timestamp DESC LIMIT 10 FORMAT PrettyCompact'
docker compose exec -T postgres psql -U cinema -d cinema -c "SELECT date,metric,dimension,value,computed_at FROM metrics WHERE date='$DAY' ORDER BY metric,dimension;"
curl -fsS -X POST "http://localhost:${AGGREGATOR_PORT:-8086}/export?date=$DAY"
printf '\n'
docker compose exec -T aggregator python -c "from app.common import s3; print(s3().get_object(Bucket='movie-analytics',Key='daily/$DAY/aggregates.json')['Body'].read().decode())"
