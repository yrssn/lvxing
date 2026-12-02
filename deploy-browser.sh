#!/bin/bash
# Run from the checked-out revision you intend to deploy; does not pull or delete volumes.
set -euo pipefail
cd "$(dirname "$0")"
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml config --quiet
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml up -d --build
docker compose -f docker-compose.prod.yml -f docker-compose.browser.yml ps
echo 'Browser mode deployed. Connect through SSH tunnel, log in, then hand over in settings.'
