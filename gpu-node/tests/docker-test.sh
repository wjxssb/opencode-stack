#!/usr/bin/env bash
# Run the installer tests in a throwaway debian:trixie container (no GPU). Run on any host with docker:
#   gpu-node/tests/docker-test.sh [image]
# The repository is mounted read-only; the container is removed afterwards. Memory is capped at 8 GiB.
set -euo pipefail
repo="$(cd "$(dirname "$0")/../.." && pwd)"
image="${1:-debian:trixie}"
exec docker run --rm --memory 8g --name "gpu-node-test-$$" -v "$repo:/src:ro" "$image" bash /src/gpu-node/tests/in-container.sh
