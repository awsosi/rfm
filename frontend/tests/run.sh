#!/bin/bash
# Browser tests of the explorer and admin pages against a mocked API (no
# backend, worker or share needed). Screenshots go to frontend/tests/out.
#   frontend/tests/run.sh
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$repo/frontend/tests/out"
docker run --rm --ipc=host \
    -v "$repo/frontend:/frontend:ro" \
    -v "$repo/backend/api/services/image_rules/defaults.py:/defaults.py:ro" \
    -v "$repo/frontend/tests/out:/out" \
    mcr.microsoft.com/playwright/python:v1.49.0-noble \
    bash -c "pip install -q playwright==1.49.0 >/dev/null 2>&1; python /frontend/tests/test_ui.py"
