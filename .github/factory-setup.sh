#!/usr/bin/env bash
# Run by the factory workflow (.github/workflows/factory.yml) before Claude starts:
# what scripts/check and the screenshot scripts need on a fresh runner.
set -euo pipefail
docker compose -f compose.test.yaml up -d
until docker compose -f compose.test.yaml exec -T postgres-test pg_isready -U pursegraph -q; do sleep 1; done
npx -y playwright install --with-deps chromium
