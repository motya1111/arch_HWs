#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
docker compose exec -T wms python -m scripts.demo_inside
