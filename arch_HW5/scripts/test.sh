#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME=arch-hw5-test
export MOVIE_PORT=18084 AGGREGATOR_PORT=18086 REGISTRY_PORT=18085 CLICKHOUSE_PORT=18125 GRAFANA_PORT=13005 S3_PORT=19005
export SCHEDULER_ENABLED=0
cleanup() {
  docker compose logs --no-color > /tmp/arch-hw5-test.log 2>&1 || true
  docker compose --profile test down -v --remove-orphans
}
trap cleanup EXIT INT TERM
docker compose up --build -d --wait --wait-timeout 240 kafka schema-registry clickhouse postgres s3 bootstrap movie aggregator grafana
docker compose --profile test run --no-deps --rm tests
