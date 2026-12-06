// Bounded, disposable search adapter for the pinned Zoekt index format.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"runtime"
	"strings"
	"time"

	"github.com/sourcegraph/zoekt"
	"github.com/sourcegraph/zoekt/query"
	"github.com/sourcegraph/zoekt/search"
)

type lineMatch struct {
	LineNumber int
	Line       []byte
	Score      float64
}

type fileMatch struct {
	Repository, FileName, Language string
	Score                          float64
	LineMatches                    []lineMatch
}

func fail(code string, err error) {
	json.NewEncoder(os.Stdout).Encode(map[string]any{"error": code, "detail": err.Error()})
	os.Exit(1)
}

func main() {
	indexDir := flag.String("index_dir", "", "shard directory")
	mode := flag.String("mode", "literal", "literal, regex, symbol, path")
	repo := flag.String("repo", "", "exact stored repository name")
	limit := flag.Int("limit", 30, "maximum displayed files (1-100)")
	timeout := flag.Duration("timeout", 30*time.Second, "native search deadline")
	flag.Parse()
	if flag.NArg() != 1 || *indexDir == "" || *limit < 1 || *limit > 100 || *timeout <= 0 {
		fail("INVALID_ARGUMENTS", fmt.Errorf("one query, index_dir, positive timeout, and limit 1-100 required"))
	}
	// Zoekt's shard loader and search workers both use GOMAXPROCS. One worker
	// avoids multiplying result buffers and parsing work by host CPU count.
	runtime.GOMAXPROCS(1)
	pattern := flag.Arg(0)
	var q query.Q
	var err error
	switch *mode {
	case "literal":
		// Construct an atom directly: user literals must never become regexes,
		// operators, or repository clauses through the query-language parser.
		q = &query.Substring{Pattern: pattern, Content: true, CaseSensitive: true}
	case "regex":
		q, err = query.RegexpQuery(pattern, true, false)
		if err != nil {
			fail("SEARCH_INVALID_QUERY", err)
		}
		q = query.Map(q, func(atom query.Q) query.Q {
			switch a := atom.(type) {
			case *query.Substring:
				a.CaseSensitive = true
			case *query.Regexp:
				a.CaseSensitive = true
			}
			return atom
		})
	case "symbol":
		q = &query.Symbol{Expr: &query.Substring{Pattern: pattern, Content: true, CaseSensitive: true}}
	case "path":
		q = &query.Substring{Pattern: pattern, FileName: true, CaseSensitive: true}
	default:
		fail("INVALID_ARGUMENTS", fmt.Errorf("unknown mode %q", *mode))
	}
	if err != nil {
		fail("SEARCH_INVALID_QUERY", err)
	}
	if *repo != "" {
		q = &query.And{Children: []query.Q{q, &query.RepoSet{Set: map[string]bool{*repo: true}}}}
	}
	searcher, err := search.NewDirectorySearcher(*indexDir)
	if err != nil {
		fail("SEARCH_UNAVAILABLE", err)
	}
	defer searcher.Close()
	ctx, cancel := context.WithTimeout(context.Background(), *timeout)
	defer cancel()
	matchBudget := max(1000, (*limit+1)*64)
	opts := zoekt.SearchOptions{
		ShardMaxMatchCount: matchBudget, TotalMaxMatchCount: matchBudget,
		// A global display cap of limit*12 would let one dense file consume
		// the budget and hide the other requested files. Native match budget
		// bounds allocation; per-file previews are trimmed after ranking.
		MaxDocDisplayCount: *limit + 1, MaxMatchDisplayCount: matchBudget,
		MaxWallTime: *timeout,
	}
	res, err := searcher.Search(ctx, query.Simplify(q), &opts)
	if err != nil {
		if ctx.Err() != nil {
			fail("SEARCH_TIMEOUT", err)
		}
		fail("SEARCH_FAILED", err)
	}
	truncated := len(res.Files) > *limit || res.FileCount > *limit || res.FilesSkipped > 0 || res.ShardsSkipped > 0
	files := make([]fileMatch, 0, min(*limit, len(res.Files)))
	for _, f := range res.Files[:min(*limit, len(res.Files))] {
		lines := make([]lineMatch, 0, min(12, len(f.LineMatches)))
		for _, lm := range f.LineMatches[:min(12, len(f.LineMatches))] {
			line := []byte(strings.TrimRight(string(lm.Line), "\r\n"))
			if len(line) > 2000 {
				line = line[:2000]
				truncated = true
			}
			lines = append(lines, lineMatch{LineNumber: lm.LineNumber, Line: line, Score: lm.Score})
		}
		if len(f.LineMatches) > 12 {
			truncated = true
		}
		files = append(files, fileMatch{Repository: f.Repository, FileName: f.FileName, Language: f.Language, Score: f.Score, LineMatches: lines})
	}
	result := map[string]any{"files": files, "truncated": truncated, "stats": res.Stats}
	if ctx.Err() != nil {
		result["error"] = "SEARCH_TIMEOUT"
		result["truncated"] = true
	} else if res.Crashes > 0 {
		result["error"] = "SEARCH_PARTIAL"
		result["truncated"] = true
	}
	if err := json.NewEncoder(os.Stdout).Encode(result); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
