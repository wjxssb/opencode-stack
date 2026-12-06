#!/bin/sh
# Run the test suite inside its own PID namespace (sh is PID 1 and reaps orphans),
# so nothing a test starts or signals can reach processes outside.
cd "$(dirname "$0")/.." || exit 1
exec timeout 600 unshare --user --map-current-user --pid --fork --mount-proc sh -c 'python3 -B -m unittest -q "$@"; exit $?' sh "$@"
