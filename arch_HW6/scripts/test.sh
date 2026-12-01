#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME=arch-hw6-test
export WMS_PORT=18087 CONSUMER_PORT=18088 REGISTRY_PORT=18089 PROMETHEUS_PORT=19096 GRAFANA_PORT=13006 FAULTS_ENABLED=1
cleanup() {
  docker compose logs --no-color > /tmp/arch-hw6-test.log 2>&1 || true
  docker compose --profile test down -v --remove-orphans
}
trap cleanup EXIT INT TERM
docker compose up --build -d --wait --wait-timeout 480 kafka schema-registry cassandra-1 cassandra-2 cassandra-3 bootstrap wms consumer lag-exporter prometheus grafana
docker compose --profile test run --no-deps --rm tests
python3 scripts/resilience.py
