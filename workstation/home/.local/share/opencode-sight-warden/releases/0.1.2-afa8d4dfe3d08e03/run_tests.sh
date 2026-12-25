#!/bin/sh
# The warden's tests, in a user + PID namespace of their own with its own /proc: the warden sees and ends nothing else.
here=$(dirname "$(readlink -f "$0")")
exec timeout 300 unshare --user --map-root-user --pid --fork --mount-proc \
  env SIGHT_WARDEN_ISOLATED=1 python3 -B -m unittest discover -s "$here" -p 'test_*.py' -v
