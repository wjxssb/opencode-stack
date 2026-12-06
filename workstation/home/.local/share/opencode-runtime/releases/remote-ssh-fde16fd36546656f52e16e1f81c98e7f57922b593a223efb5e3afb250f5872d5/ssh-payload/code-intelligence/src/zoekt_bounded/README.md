# Bounded Zoekt search

The upstream CLI has no match or document limit flags. This adapter uses the
same pinned Zoekt library with native match, document, deadline, and shard
worker limits. Search values become typed query atoms and repository names
use exact `RepoSet` matching. It does not start a persistent index service.

Build from `/home/frank/code-intelligence/src/zoekt_bounded` using the existing
module cache:

```bash
GOPATH=/home/frank/code-intelligence/tools/gopath GOMAXPROCS=1 GOPROXY=off \
  /home/frank/code-intelligence/tools/go/bin/go build -p 1 \
  -o /home/frank/code-intelligence/tools/bin/zoekt-bounded .
```

The Python adapter never falls back to the unrestricted CLI when this binary
is unavailable. It reports `SEARCH_UNAVAILABLE` instead.
