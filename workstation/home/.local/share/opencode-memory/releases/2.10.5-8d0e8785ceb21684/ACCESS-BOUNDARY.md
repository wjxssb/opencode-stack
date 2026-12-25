# The read boundary of Memory: `access.mjs`

W1 of the UACMC review. Branch `memory-access`, base `20cfc03`. Every statement below names a file and line of this
worktree, or a test of `test/access-boundary.test.mjs` (sections (a)–(d) there), or a command that was run.

## 1. What it is

Before: each read module composed the reader, section and eligibility gates and the time filters itself, per kind of
output, and read protected tables with its own SQL. Now one module, `access.mjs`, holds every gate. A request builds one
**reader** (`readerFor`, `access.mjs:636`) and every row that leaves Memory is admitted by it.

### The factory

`readerFor(store, request)` (`access.mjs:636`) is the only way a reader is built outside `access.mjs`
(`createReader` is in the static scan's list: (a) "outside the allowlist no module names an old gate helper…").

| field of `request` | meaning |
|---|---|
| `reader` | a Reader already built for this request: returned as it is; or the legacy `{agent, mode, privateAccess}` of `runPlan`'s context |
| `agent`, `mode` \| `isAuto`, `privateAccess` | who asks and how: `"auto"` (unasked recall), `"explicit"` (a search), `"profile"` (the curated block) |
| `access` \| `project` (+ `gui`, `userText`) | the project gate (`scope.mjs` `projectAccess`) or what to build it from |
| `allowSpecial` | the special sections open now (array, or a function giving it) |
| `knownBy`, `asOf` \| `asOfMs` | the knowledge cutoff; the time memory is read as of (TTL, "said by then") |
| `core` | Core's database, to read pinned words back |
| `filter` \| `narrow`, `tiers` | a caller's own narrowing (it can only take away) |

No agent given (internal upkeep, older tests): no tier and no private-conversation rule applies, as `query.mjs gate()`
behaved without `context.reader` (`access.mjs:202-206`); every other gate still does.

### The reader (`createReader`, `access.mjs:207`; what it returns: `access.mjs:587-609`)

One admit function per kind of row; `reader.admit(kind, row)` (`access.mjs:490`) refuses an unknown kind
((d) "an unknown kind of row is refused, not let through"). `KINDS` (`access.mjs:197`) lists them.

| kind | admit | line | gates composed |
|---|---|---|---|
| fact (established) | `reader.fact` | 271 | `visible` + not candidate/disputed |
| fact (may be shown as waiting or labelled) | `reader.visible` | 269 | not withdrawn, project, `store.shown` (sections, incl. its quotes), tier, `narrow`; as-of (`standing`, 267); known_by |
| fact version | `reader.version`, `reader.versions` | 430-431 | `fact` + recorded before known_by |
| a fact's quote | `reader.evidence` | 407 | conversation (project, private), known_by, as-of, special category of the quote |
| pending correction | `reader.pending` | 418 | only on an active fact; the correction itself `visible` and recorded before known_by |
| passage | `reader.passage` | 277 | conversation, sections, turn not taken back (`store.turnHidden`), known_by, as-of |
| conversation | `reader.session` | 274 | project, private conversation |
| summary (title, digest, chain, mood, topics) | `reader.summary`, `reader.mood` | 282, 285 | conversation, every part under the open sections, written before known_by; mood only for chat / private access |
| thread | `reader.thread` | 291 | project, life thread vs closed reader, sections (topic, state, summary), known_by |
| thread event | `reader.event` | 296 | not retracted/forgotten, its thread, its conversation, sections, the fact it names seen and established, known_by, as-of |
| feeling | `reader.affect` | 301 | never a closed reader, not retracted/forgotten, conversation, sections, known_by, as-of |
| reflection | `reader.reflection` | 303 | never a closed reader, project, sections, known_by, as-of |
| written relation | `reader.relation` (`written`, 311) | 329 | every conversation it stands in, known_by, support still reads back from Core when pinned, its words under the open sections |
| edge of the graph | `reader.edge` | 369 | known_by; a relation a fact gave: that fact admitted; a written one: `written` |
| node of the graph | `reader.node` (`learnt`, 338) | 350 | known_by; by kind: fact / session / event / thread / affect admitted |
| pinned words | `reader.pinned()`, `reader.pinWords`, `reader.pinnable`, `reader.place` | 455, 482, 484, 486 | conversation, turn not erased or taken back, bytes still verify, sections |
| free text | `reader.open`, `reader.text`, `reader.openSpecial` | 229-233 | sections |
| element header part | `reader.header` | 402 | written before known_by |
| relation of a file element | `reader.elementRelation(s)` | 393, 396 | known_by; between file elements standing only in source files: shown; any other: `written` |

Lists (filter **before** limiting): `reader.take(rows, kind, limit, of)` (499); `reader.pageFacts / pageEvents / pageSessions /
pageAffects / pagePassages` (524-561), which page a query without LIMIT until enough admitted rows are found (`paged`, 512);
`reader.topics` (542); `reader.linksOf` (377) and `reader.walk` (379).
`reader.tells({ids, names, sessions})`: whether what a profile block told a conversation before may still be told (`standing.mjs`):
each fact `visible`, each topic named by a visible fact and open, each summary there and `summary`.
Time: `reader.lapsed(f)` (241, TTL at the reader's time), `cond.lapsed` (`access.mjs:144`, the same rule as a plan's SQL
condition), `reader.asKnown(f)` (410). Narrowing: `reader.restrict({allowSpecial, tiers, narrow, knownBy, asOf})` (577) — it
can only take away. Writes: `reader.mayForget`, `reader.mayForgetAffect` (423-424).

## 2. Every read entry point and the reader it asks

| entry point | builds the reader | reader calls (line) |
|---|---|---|
| **plugin** `memory_query` (`server.mjs:547`) | `readerOf(host)` → `readerFor` (`server.mjs:395-397`) | `runPlan(..., {reader})` `server.mjs:568` → rows below |
| plugin `memory_search` (`server.mjs:720`) | `readerOf(host)` 744 | `recall.retrieve` 745 (reader inside, see recall); `take` 751, 752, 766; `pending` 185; `summary` 211 |
| plugin `conversation_search` (`server.mjs:789`) | `readerOf(host)` 809 | `recall.passages({reader})` 810; `take` 811 |
| plugin `recent_chats` (`server.mjs:816`) | `readerOf(host)` 832 | `pageSessions` 835; `summary` 838; `mood` 841 |
| plugin `context_evidence` (`server.mjs:677`) | `readerOf(host)` 589 | `pinned()` 590; `lookup(..., {reader})` |
| plugin `memory_forget` (`server.mjs:960`, a write that lists candidates) | `readerOf(host, {named:false})` 981 | `recall.search({reader})` 987; `take` 991; `session` 1014; `mayForgetAffect` 1020; `mayForget` 1024, 1026 |
| plugin `element_read` (`ueg-tools.mjs:561`) | `readerOf` passed in at `server.mjs:655` | `header(..., {reader})` `ueg-tools.mjs:573` → `headers.mjs:69` `header`, `headers.mjs:245` `elementRelations` |
| plugin context hook (`server.mjs:416`): profile block, automatic recall | `memory.profile` → `block` (`profile.mjs:199`); `recall.auto` (`server.mjs:460`); delivery re-check `readerFor` `server.mjs:503` | `lapsed`, `visible` `server.mjs:506` |
| plugin action hook (`server.mjs:1051`) | `readerFor` `server.mjs:1064` | `recallForAction` (`action.mjs:583`): `lapsed` 603, `visible` 604 |
| **MCP** `memory_search`, `memory_query`, `conversation_search`, `recent_chats`, `context_evidence` (`mcp.mjs:105-163`) | `readerOf(project)` → `readerFor` (`mcp.mjs:57-59`, called at 106) | `take` 116, 117, 132; `pending` 116; `pageSessions`, `summary` 135; `pinned` 142; `place` 156; `runPlan(..., {reader})` |
| MCP `memory_profile` (`mcp.mjs:165`) | `block` (`profile.mjs:199`) | see profile |
| **`runPlan`** (`query.mjs:93`) | `readerFor(store, context)` `query.mjs:100`; `restrict({knownBy})` 101 | facts: `pageFacts` + `fact` 236, `anyFact` 411, `asKnown` 430, `pending` 452, `take(…, "evidence")` 458, `versions` 462, `linksOf` 328, 464; events: `pageEvents` 282, `pageSessions` 309, `summary` 312, 424, `sessionInScopes` 291; graph: `walk` 353, `edge` 364, `node` 365, `entityName` 368 |
| **`recall.search`** (`recall.mjs:160`) | `readerOf(options)` 176 (`recall.mjs:106-109`) | `visible` 205, `lapsed` 196, `pageSessions` 222, `pageFacts` 245, 257, `summary` 114 |
| `recall.retrieve` (`recall.mjs:412`) | `readerOf(options, {agent, mode, privateAccess})` 420; `restrict({tiers})` 472 | `visible` 599, `openSpecial` 780, `take(…, "passage")` 789; passes the reader to companion / follow-up / timeline (488-503, 660) |
| `recall.auto` (`recall.mjs:828`) | chat: `readerFor` 837; engineering: `readerFor` 908, `restrict({allowSpecial: []})` 920 | `visible` 909; `runPlan(..., {reader})` |
| `recall.passages` (`recall.mjs:999`) | `readerOf(options)` 1007 | `passage` 1010, `passageIdsBetween` 1025, `pagePassages` 1053 |
| **`lookup`** (`explore.mjs:134`) | `readerFor(store, {reader, access, core})` 136 | `pinned()` 137, `session` 145, 170, `pinnable` 175, `place` 181 |
| **`block`**, `sections`, `writeCards` (`profile.mjs:194, 68, 266`) | `readerFor` 199, 69, 270, 274; `restrict({tiers})` 200 | `visible` 77, 277, `lapsed` 83, `topics` 236, `pageSessions` + `summary` 243 |
| companion: `resolveEventAnchoredWindow` 250, `timelineInWindow` 327, `queryAffectCandidates` 464, `queryThreadCandidates` 622, recent summary 714, `queryReflectionCandidates` 850 (`companion.mjs`) | `readerFor` 253/258, 332, 467, 627, 725, 856 | `take` 481, 631, 740, 777, 828, 859; `pageFacts` 342, 494; `pageSessions` 361, 539; `pageEvents` 366; `pageAffects` 377; `thread` 644, 747; `event` 650, 745; `affect` 666; `reflection` 871; `evidence` 506; `mood` 363, 539; `visible` 804; `lapsed` 805; `open` 353, 372, 379, 579, 649, 745, 778 |
| `scoreFollowupCandidates` (`followup.mjs:95`) | `readerFor` 163 | `thread` 181, `event` 226, `affect` 232, `open` 222 |
| working view (`working.mjs:26`) | `readerFor(store, {allowSpecial})` | `open` |
| kept names: `privacy.mjs:16-32`, `view.mjs:61` `episodeShown`, `explore.mjs:243` `evidenceView`, `companion.mjs:960` | `readerFor` | `inTier`, `privateSession`, `summaryOpen`, `pinned`, `open` |

Test (c) asks the public ones for the same thing and checks each hands out this project's row and none of another
project's, a closed section's or a private conversation's: the library (`recall.search`, `recall.retrieve` explicit and
automatic, `recall.auto` with a stub reranker, `recall.passages`, `runPlan` facts / events / graph, `lookup`, `block`); the
plugin's `memory_search`, `memory_query` (facts and events), `conversation_search`, `recent_chats`, `context_evidence` and
its context hook; the MCP server's `memory_search`, `memory_query` (facts and events), `conversation_search`, `recent_chats`,
`context_evidence`, `memory_profile` (run as a subprocess with `--data <scratch>` and `HOME` / `XDG_RUNTIME_DIR` pointed at
the scratch folder). Not in (c): `memory_forget`, the plugin's `element_read` (its `header()` is the element-header row of
(b)), the action hook, and the companion functions (rows of (b)).

## 3. The static scan and its allowlist

`test/access-boundary.test.mjs` section (a) reads every `*.mjs` outside `test/` and fails when a module, outside this
allowlist, uses: an old gate helper by name (`filterFactRows`, `filterPassageRows`, `chunkAllowed`, `summaryAllowed`,
`specialAllowed`, `factShown`, `episodeShown`, `privateLinks`, `engineeringTier`, `allowedTiers`,
`sessionListedForEngineering`, `evidenceView`, `projectAccess`, `workThread`, `visibleAsOf`, `createReader`); a call of
`gate(` or `expired(`; a gate primitive of the store called on anything but a reader (`.shown(`, `.turnHidden(`,
`.pinnable(`, `.pendingShown(`); a project-access method (`access.fact(` …); or `FROM` / `JOIN` of a protected table (or of a
table named at run time). Counts are exact: one use more fails, one fewer says to trim the list.

Protected tables: every table of `store.mjs`'s schema not listed below, plus `ueg_headers` (headers.mjs). That is: `affect`,
`alias_proposals`, `chunks`, `chunks_fts`, `edges`, `entities`, `entity_aliases`, `episodes`, `episodes_fts`, `evidence`,
`fact_entities`, `facts`, `facts_fts`, `links`, `log`, `pin_refs`, `pins`, `reflections`, `reflection_sources`,
`thread_events`, `threads`, `ueg_headers`. Tables classified as holding no words of the user's ((a) "every table of the
store's schema is either protected or listed…"; a new table in the schema fails until it is classified):

- `meta`: settings and counters, read through store.get()
- `ledger`: accounting of model calls: purpose, model, tokens, time, error
- `progress`: how far each conversation was read: ids, counters, times
- `vectors`: embeddings (numbers) by fact id
- `chunk_vectors`: embeddings (numbers) by passage id
- `core_withdrawals`: the outbox of withdrawals to Core: ids and a keyed digest, no words
- `tombstones`: what was forgotten, as a keyed hash of its words, never the words
- `forgotten`: what was forgotten in a turn, as shingle hashes (numbers), never the words
- `erased_turns`: a marker: (session, seq) of an erased turn
- `retracted_turns`: a marker: (session, seq, fact id) of a turn a fact was taken back from
- `retracted_chunks`: a marker: (passage id, fact id)
- `erased_passages`: a marker: (session, seq, part)
- `recalls`: what became of each recall: ids, scores, timings; the message by its id
- `injections`: what was delivered and whether it was used: session, fact id, counters, a message id
- `followup_log`: follow-up hints delivered: thread id, session id, policy, score, a reason code

Allowlist (the source of truth is `ALLOW` in the test; this table is generated from it):

| file | may use | why |
|---|---|---|
| `access.mjs` | everything | the boundary itself: every gate is composed here, and every protected read outside the store is here |
| `store.mjs` | everything | the store: the schema, the row readers and the gate primitives access.mjs composes |
| `scope.mjs` | `projectAccess` ×1, `sql:facts` ×4, `sql:entity_aliases` ×1, `sql:episodes` ×1, `sql:evidence` ×1, `sql:threads` ×1, `sql:thread_events` ×1, `sql:affect` ×2, `sql:reflection_sources` ×1 | defines projectAccess, the project gate the reader asks (reader.inProject): scopes and session ids only, no words leave |
| `temporal.mjs` | `visibleAsOf` ×1 | defines visibleAsOf (the as-of rule reader.standing applies) |
| `privacy.mjs` | `filterFactRows` ×1, `filterPassageRows` ×1, `chunkAllowed` ×1, `privateLinks` ×1, `engineeringTier` ×1, `allowedTiers` ×1, `sessionListedForEngineering` ×1, `workThread` ×1 | kept names over the reader for callers and tests of before W1: each builds a reader and asks it; the tier rules are re-exported from access.mjs |
| `view.mjs` | `episodeShown` ×1 | episodeShown: a kept name; it builds a reader and asks reader.summaryOpen |
| `explore.mjs` | `evidenceView` ×1, `.pinnable()` ×1, `sql:chunks` ×1, `sql:links` ×1 | evidenceView: a kept name over reader.pinned(). settle() is the write side of context_relate: it checks the pin it is given before it writes a relation (the turn not erased, when it was said, the relation it replaces) |
| `server.mjs` | `specialAllowed` ×2 | memory_remember (a write): what the user asks to keep is refused when its category is closed |
| `relations.mjs` | `.pinnable()` ×2, `sql:links` ×5 | the lifecycle of a written relation (propose, support, verify, refresh, retire), and active(), which returns a relation only where the `visible` function its caller passes admits every conversation it stands in (explore.lookup passes reader.session) |
| `headers.mjs` | `sql:ueg_headers` ×4 | owns ueg_headers (propose, verify, staleness by the bytes' hash); what header() hands out is admitted by reader.header and reader.elementRelations |
| `extract.mjs` | `specialAllowed` ×5, `expired()` ×2, `sql:episodes` ×1, `sql:facts` ×4, `sql:evidence` ×1, `sql:chunks` ×1 | write side: reading a conversation into memory (what may be recorded under the sections open now; what is already there) |
| `consolidation.mjs` | `specialAllowed` ×8, `factShown` ×2, `visibleAsOf` ×2, `sql:facts` ×4, `sql:affect` ×4, `sql:threads` ×1, `sql:episodes` ×3, `sql:thread_events` ×1, `sql:evidence` ×1, `sql:reflections` ×1, `sql:reflection_sources` ×1 | upkeep: what the reflection model may be given and what it wrote (the reflections it makes are read back through reader.reflection) |
| `sleep.mjs` | `specialAllowed` ×3, `factShown` ×2, `sql:fact_entities` ×3, `sql:facts` ×3, `sql:entities` ×4, `sql:alias_proposals` ×2 | upkeep: alias discovery and nightly checks (names given to Memory's own model under the sections open now; proposals written) |
| `maintain.mjs` | `expired()` ×1, `sql:chunks` ×2, `sql:facts` ×1, `sql:log` ×2 | upkeep: demoting, relabelling and ending facts, and undoing a run from the journal |
| `engine.mjs` | `sql:facts` ×5, `sql:episodes` ×3, `sql:affect` ×1, `sql:threads` ×2, `sql:evidence` ×1, `sql:chunks` ×1, `sql:reflections` ×1, `sql:log` ×1 | the writer's loop: counts, change stamps and session ids for upkeep and status (COUNT/MAX and ids; no stored words leave) |
| `profile.mjs` | `expired()` ×3 | consolidate(): the nightly upkeep that expires and promotes facts (a write); block() and sections() ask the reader |
| `feedback.mjs` | `sql:fact_entities` ×1 | upkeep: whether a delivered fact was used (its entities' names for Memory's own judge) |
| `forget.mjs` | `sql:pins` ×2, `sql:pin_refs` ×1, `sql:links` ×2, `sql:ueg_headers` ×1 | write side: file_forget removes what was derived from a file (pins, links, headers) |
| `elements.mjs` | `sql:pins` ×6, `sql:pin_refs` ×3, `sql:links` ×1 | write side of the element graph: pins on file bytes kept, moved and retired as files change |
| `associate.mjs` | `sql:links` ×1 | write side of the element graph: element_link writes and withdraws REFERENCES relations between file elements |
| `pin-registry.mjs` | `.pinnable()` ×2, `sql:evidence` ×1, `sql:pins` ×1, `sql:pin_refs` ×1 | upkeep of pins: verifying each against Core and retiring what no longer reads back |
| `gui-procedure.mjs` | `sql:facts` ×6 | GUI observations: facts under a sealed gui:<directory> scope holding keyed digests only (no labels, no words); an exact-id probe in the caller's own scope, answered with ids and fixed sentences |
| `cu-procedure.mjs` | `sql:facts` ×2 | verified GUI procedures: same sealed scope and provenance gate as gui-procedure.mjs; digests, roles and match tokens, never words |
| `cli.mjs` | `sql:alias_proposals` ×1 | the user's own command line on their own data (listing alias proposals to decide them) |
| `eval/authority.mjs` | `sql:facts` ×8, `sql:affect` ×1, `sql:thread_events` ×1, `sql:reflections` ×1, `sql:chunks` ×1, `sql:log` ×1 | offline evaluation harness |
| `eval/rag-abc.mjs` | `sql:facts` ×1 | offline evaluation harness |
| `eval/uacmc-abf.mjs` | `.pinnable()` ×1, `sql:chunks` ×1, `sql:links` ×2 | offline evaluation harness |
| `eval/uacmc-shared.mjs` | `sql:evidence` ×1, `sql:facts` ×1 | offline evaluation harness |
| `eval/uacmc-trace.mjs` | `sql:chunks` ×1, `sql:links` ×4, `sql:pins` ×1, `sql:log` ×1 | offline evaluation harness |
| `migrations/m1_migrate.mjs` | `sql:facts` ×3, `sql:affect` ×2, `sql:threads` ×2, `sql:thread_events` ×2, `sql:(a table named at run time)` ×1 | one-off schema migration (a write) |
| `migrations/m3_migrate.mjs` | `sql:(a table named at run time)` ×1 | one-off schema migration (a write) |
| `migrations/migrate_moods.mjs` | `sql:chunks` ×1, `sql:episodes` ×1, `sql:facts` ×2, `sql:affect` ×5 | one-off schema migration (a write) |

## 4. The matrix (section (b))

Fifteen kinds of output × eight gates = 120 cells: 99 run through a public read entry point, 21 carry the reason they do not
apply. The first test of (b) fails when a kind of `KINDS` has no row, a row lacks a gate, or a reason is missing.

Entry point per row: fact, fact version, fact evidence, pending correction, embedded link → `runPlan` (target facts, `with`);
conversation summary, thread, thread event → `runPlan` target events (thread × limit: `queryThreadCandidates`; thread event ×
asOf: `timelineInWindow`); written relation, graph node/edge → `runPlan` target graph; passage → `recall.passages`; pinned
evidence → `reader.pinned().words` and `lookup`; feeling → `queryAffectCandidates`; reflection → `queryReflectionCandidates`;
element header → `headers.header`. fact × asOf also asks `recall.search`.

Cells that do not apply, with the reason the table carries:

- fact version × asOf: a past version is shown as past whatever its TTL; the TTL decides only what is in force
- fact version × limit; embedded link × limit; element header × limit: the list (one fact's chain, one fact's relations, one element's relations) is not cut
- passage × established; conversation summary × established; thread × established; feeling × established; reflection × established: the kind has no candidate or disputed state
- conversation summary × asOf; thread × asOf; written relation × asOf; embedded link × asOf; pinned evidence × asOf; pending correction × asOf; element header × asOf: the kind carries no TTL (what applies instead is named in the cell)
- thread × withdrawn: a thread has no withdrawal of its own; it is shown through its events
- pinned evidence × knownBy: pinned words are read from Core now and a pin has no time of its own
- pending correction × established; pending correction × limit: it is itself a candidate shown as waiting; at most one per fact
- graph node/edge × asOf: the graph shows a fact node with its status and dates and does not apply TTL (open item 1)

Section (d) asks the reader directly for rules that a caller applies as well (so no entry point can show them missing from the
reader): a feeling to a closed reader, a retracted feeling, a retracted event, a passage of a turn taken back, a quote of a
closed category, a withdrawn fact.

## 5. Mutation check

Command (run from this folder; it works on a scratch copy and removes it):

    bun test/access-mutations.mjs

It disables one rule of `access.mjs` at a time (an exact string, found once) and runs `bun test test/access-boundary.test.mjs`
in the copy; it exits 1 if a mutation survives or does not apply. Last run: **all 37 killed**. First failing test of each
(the script prints all of them):

| # | gate | rule disabled | tests failing | first |
|---|---|---|---|---|
| 1 | project | a fact's project (inProject.fact) | 10 | (b) fact × project access |
| 2 | project | a conversation's project (inProject.session) | 19 | (b) fact evidence × project access |
| 3 | project | a thread's project (inProject.thread) | 2 | (b) thread × project access |
| 4 | project | a reflection's project (inProject.reflection) | 2 | (b) reflection × project access |
| 5 | project | a relation a fact gave, held to that fact (edge via) | 1 | (b) graph node/edge × project access |
| 6 | project | both ends of a listed relation (linksOf) | 4 | (b) thread event × forgotten, taken back or erased |
| 7 | private | no reader is closed | 15 | (b) fact evidence × a closed (engineering, no private access) reader |
| 8 | private | a fact's tier (inTier) | 7 | (b) fact × a closed (engineering, no private access) reader |
| 9 | private | a private conversation (privateSession) | 11 | (b) fact evidence × a closed (engineering, no private access) reader |
| 10 | private | a life thread to a closed reader | 1 | (b) thread × a closed (engineering, no private access) reader |
| 11 | private | a feeling to a closed reader | 1 | (d) a feeling is no closed reader's, and a retracted or forgotten one is nobody's, whatever the row's conversation |
| 12 | private | a reflection to a closed reader | 1 | (b) reflection × a closed (engineering, no private access) reader |
| 13 | sections | free text under the sections open now (open) | 13 | (b) passage × a special section closed |
| 14 | sections | a fact under the sections open now (store.shown) | 7 | (b) fact × a special section closed |
| 15 | sections | a quote of a special category (openSpecial) | 1 | (d) a quote of a category closed now is not given, whatever fact carries it |
| 16 | sections | a summary's words (summaryOpen) | 4 | (b) conversation summary × a special section closed |
| 17 | sections | a written relation's words (written) | 3 | (b) written relation × a special section closed |
| 18 | sections | pinned words (pinned().words) | 1 | (b) pinned evidence × a special section closed |
| 19 | sections | a relation served with its pinned words (pinned().relations) | 1 | (b) pinned evidence × a special section closed |
| 20 | withdrawn | a forgotten or retracted fact (gone) | 3 | (b) fact version × forgotten, taken back or erased |
| 21 | withdrawn | a passage of a turn taken back (store.turnHidden) | 2 | (b) passage × forgotten, taken back or erased |
| 22 | withdrawn | a retracted thread event | 2 | (b) thread event × forgotten, taken back or erased |
| 23 | withdrawn | a retracted feeling | 1 | (d) a feeling is no closed reader's, and a retracted or forgotten one is nobody's, whatever the row's conversation |
| 24 | withdrawn | a relation whose support no longer reads back (R.supportIntact) | 4 | (b) written relation × forgotten, taken back or erased |
| 25 | withdrawn | a pin on an erased turn (store.pinnable) | 1 | (b) pinned evidence × forgotten, taken back or erased |
| 26 | withdrawn | a pin whose bytes no longer verify (P.verify) | 1 | (b) pinned evidence × forgotten, taken back or erased |
| 27 | knownBy | learnt before known_by (known) | 9 | (b) fact evidence × the knowledge cutoff |
| 28 | knownBy | written before known_by (knownStrict) | 2 | (b) conversation summary × the knowledge cutoff |
| 29 | knownBy | a point of the graph learnt before known_by (learnt) | 1 | (b) graph node/edge × the knowledge cutoff |
| 30 | asOf | a fact past its TTL at the reader's time (lapsed) | 1 | (b) fact × TTL and the as-of time |
| 31 | asOf | a fact past its TTL, as a plan's condition (cond.lapsed) | 1 | (b) fact × TTL and the as-of time |
| 32 | asOf | said or recorded by the reader's time (by) | 5 | (b) fact evidence × TTL and the as-of time |
| 33 | asOf | a fact as memory stood at the reader's time (standing) | 1 | (b) fact × TTL and the as-of time |
| 34 | established | a candidate or disputed fact (established) | 5 | (b) fact × candidate or disputed |
| 35 | established | an unverified claim on a file element (elementRelation) | 5 | (b) element header × project access |
| 36 | limit | reader.take cuts the list first | 3 | (b) thread × filtered before the limit |
| 37 | limit | reader.paged reads one page of the size asked | 3 | (b) fact × filtered before the limit |

## 6. Where two call sites disagreed, and what was kept

The stricter behaviour was kept in every case but the ones marked *not unified* (labelled outputs, listed so the decision is
visible). No existing test encoded the looser behaviour except 13, which is kept for that caller.

1. **Event nodes of the graph / of `with: links`** had no status check; the events target did. Kept: `reader.event` checks status for every output (`access.mjs:296`; (b) "thread event × forgotten, taken back or erased").
2. **Affect node of the graph** lacked the retracted check. Kept: checked (`access.mjs:357-360`).
3. **Thread sections**: the companion checked a thread's `current_summary`, `query.mjs` did not. Kept: checked (`access.mjs:291-295`).
4. **A fact's quotes**: `memory_search` checked the quote's special category and the project of its conversation, not the private conversation nor known_by; `query.mjs shape()` checked conversation and known_by, not the quote. Kept: all of them, and the as-of time (`reader.evidence`, `access.mjs:407`; (b) "fact evidence × …" six cells).
5. **`timelineInWindow`**: tier without the fact's evidence, `summaryAllowed` in place of `store.shown`, LIMIT before filtering. Kept: `reader.visible` and paging (`companion.mjs:342`).
6. **Timeline conversations** checked title and digest only, and the raw `topics` JSON. Kept: `reader.summary` with parsed topics (`companion.mjs:361`, `access.mjs:283`).
7. **Companion thread / affect / reflection / follow-up candidates** were cut to their limit and then filtered. Kept: admitted before the cut (`companion.mjs:481, 631, 740, 777, 828, 859`; `followup.mjs:150-185`; (b) "thread × filtered before the limit", "feeling × …", "reflection × …"); a thread's events each need `reader.event` (`companion.mjs:650`).
8. **Bridged emotional facts** had no project and no `store.shown` check, and LIMIT 40 before filtering. Kept: `reader.pageFacts` (`companion.mjs:494`). *Not unified*: candidate and disputed facts stay in this one output, as before, labelled uncertain observations.
9. **A conversation's mood** as a feeling lacked the summary gate. Kept: `reader.mood` (`access.mjs:285`, `companion.mjs:539`).
10. **Recent-summary slices** were taken before the section and access checks. Kept: filter first (`companion.mjs:740-778`).
11. **`recall.auto` exact lookup** ran with no special section open while the rest of the request used the open ones. Kept: none open, `reader.restrict({allowSpecial: []})` (`recall.mjs:920`).
12. **Mood**: `recent_chats` gave it to chat or private access, the timeline to chat only, MCP never. Kept: `reader.mood` = chat or private access (`access.mjs:285`); the timeline keeps its own `chat &&` (`companion.mjs:363`); an MCP reader is neither.
13. **`lookup` called without `admit`** admitted every relation; with one, only what it admitted. A test encodes the first ("Codex round 28" in `test/uacmc-explore.test.mjs`), so it is kept **for a caller that passes no Reader** (`explore.mjs:137`); every caller of Memory passes its reader.
14. *Not unified* (labelled outputs or a different question): a search with `history` returns superseded and disputed facts carrying their status (`recall.mjs:174`, `view.mjs:33`), `memory_query` never returns a disputed one; the events target lists a conversation whose summary is closed by its id and dates without words (`query.mjs:424`), `recent_chats` leaves it out; engineering automatic recall's project rule is its own `eligible`, passed to the reader as `narrow` (`recall.mjs:908`).
15. **Pending correction**: `memory_search` / MCP named one on any fact, `query.mjs` only on an active fact. Kept: active only (`reader.pending`, `access.mjs:418`; `server.mjs:185`, `mcp.mjs:116`).
16. **Profile topics** used `sensitivity != 'special' OR section open` and cut to 24 before the name filter; the rest of the block used `store.shown`. Kept: `reader.topics` — counted over visible facts, names filtered before the cut (`access.mjs:542`, `profile.mjs:236`).
17. **Recent conversations** (profile block, `recent_chats`, MCP `recent_chats`): `episodes({limit})` then filter. Kept: filter before the limit (`profile.mjs:243`, `server.mjs:835`, `mcp.mjs:135`; (b) "conversation summary × filtered before the limit").
18. **`conversation_search` / MCP `memory_search` passages**: the private-conversation filter ran after the search's limit. Kept: inside the search, before the limit (`recall.mjs:1010`; (b) "passage × filtered before the limit").
19. **Trace reasons** (not access): what `memory_search` dropped as `special_section_closed` or `engineering_privacy` is now counted as `not_shown_to_reader` (`recall.mjs:600`).
20. **Element header relations**: `headers.relationsOf` listed every `links` row touching an element, claim included, with no gate; `ueg-tools` `impactLines` used `visible: fromSources`. Kept: `reader.elementRelation` (`access.mjs:393`): a relation between file elements that stands only in source files is shown as before, in whatever state; any other is held to `written()` ((b) "element header × …" six cells).
21. **`memory_query` with `as_of`** left out candidates only, so a disputed fact came back as what held that day; `status` current / history / all never returned one. Kept: never (`query.mjs:234-236`, `reader.fact`; (b) "fact × candidate or disputed"). Probe before the change: `{as_of: "2026-11-05"}` returned a fact of status `disputed`; after: none.
22. **Reflections and the as-of time**: `store.reflections({asOfMs})` filtered by it, `reader.reflection` did not, while feelings and events did. Kept: `reader.reflection` asks it too (`access.mjs:303`; (b) "reflection × TTL and the as-of time").

## 7. Not converted, and why

- **Write and upkeep modules** (extract, consolidation, sleep, maintain, engine, feedback, forget, elements, associate, pin-registry, `profile.consolidate`, migrations): they make memory and hand nothing to a reader. Allowlisted per symbol (§3).
- **`relations.active()`** takes the `visible` function its caller gives; the reader's own rule for a written relation is `written()` (`access.mjs:311`), which asks `R.supportIntact`.
- **`explore.settle()`** (context_relate, a write): checks the pin it is given before writing (`explore.mjs:191`).
- **`memory_remember`** (a write): its consent check uses `specialAllowed` directly (`server.mjs`, ×2).
- **`gui-procedure.mjs`, `cu-procedure.mjs`**: sealed `gui:` scope, digests only; their own provenance gate.
- **`followup.handleUserTopicRejection`** (`followup.mjs:62-64`): reads open threads to mute the one the user rejected (a write; returns thread ids only).
- **`recall.search` / `recall.passages` called without `options.reader`** build a reader with no agent (`recall.mjs:106-109`): project and sections apply, tiers and private conversations do not. Callers: `cli.mjs:92` (the user's own CLI), `engine.mjs:145, 347` (write-side reconciliation), eval scripts. Every read entry point passes its reader (test (c)). See open item 2.
- **Inferred header text** (`ueg_headers`): held to known_by only; it is a model's words about source bytes the element tools hand out anyway (unchanged; `access.mjs:398-402`).
- **Other UEG tables** (elements, artifacts, journals) and **Core's tables** (`session_message`, `session_v2`) are outside the scan: the first are derived from files on disk, the second is not Memory's store.
- **Plan conditions in `query.mjs`** (status, as_of, known_by, time, scope as SQL `WHERE` text over `facts f` / `thread_events e`): they are the question asked; the rows are read by `reader.pageFacts` / `pageEvents`, which admit each one.

## 8. Tests

- Baseline at `20cfc03`: `bun test` → **885 pass, 0 fail** (the first baseline run showed 884 pass / 1 fail in a UEG region test that passed on the rerun and in every later run; not touched by this work).
- Final: `bun test` → **997 pass, 0 fail, 51 files** (885 existing + 112 new). No existing test file was changed (`git diff 20cfc03 --stat -- test/` lists only the two new files).
- New: `test/access-boundary.test.mjs` (112 tests), `test/access-mutations.mjs` (the mutation check; not a test file).

## 9. Open items

1. **Graph fact nodes and TTL**: `reader.node` → `reader.fact` does not apply `lapsed`; the graph shows a lapsed fact with its status, as before W1. TTL is asked separately (`reader.lapsed`, `cond.lapsed`) because history outputs must show such facts. Whether the graph should hide them is a policy question, not decided here.
2. **`recall.search` / `recall.passages` without a reader** are unrestricted by tier (see §7). Making `reader` a required option would close it by construction; it changes the internal callers and the eval scripts, so it was left.
3. **`cu-procedure.mjs` lookup** has `LIMIT 200` before its own filtering (its own domain, sealed scope; not a reader output).
4. **Redundant rules**: several rules are applied twice (a store query and the reader; `privateSession` and `!closed` for feelings; `store.shown` and `reader.evidence` for a quote's category). They are kept; section (d) tests the reader's copy directly.
5. The n/a cells of §4 are judgements; each is one line in the test's table and can be turned into a cell.
6. Merge with `memory-host`: this branch touched `server.mjs` (tool handlers' reads, `readerOf`, the delivery re-check at 503-506, the action hook's reader at 1064) and `ueg-tools.mjs` (4 lines: `readerOf` passed to `header`). The context hook's structure and `note()` were not restructured.
