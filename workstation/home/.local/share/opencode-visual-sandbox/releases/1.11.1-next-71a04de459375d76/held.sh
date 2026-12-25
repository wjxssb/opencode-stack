#!/bin/sh
# held.so from held.c, for the programs of this machine (x86-64, glibc); the test looks whether it was built from the held.c beside it
cd "$(dirname "$0")" && exec cc -O2 -Wall -Wextra -Werror -fPIC -shared -s -DSOURCE="\"$(sha256sum held.c | cut -c1-64)\"" -o held.so held.c
