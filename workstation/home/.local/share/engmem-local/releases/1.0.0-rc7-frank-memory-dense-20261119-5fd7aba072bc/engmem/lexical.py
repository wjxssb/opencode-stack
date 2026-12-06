"""An in-memory inverted index of current episodes' digests: the canonical lane's candidates, by rarity of what matched.

The lane scanned the newest 512 digests on every recall (100-400 ms), required two shared terms, and counted every term alike.
So an exact identifier in a question with filler words was not a match, an older episode could not be found, and two generic
Chinese bigrams (之前, 关于) were (2026-11-05: identifier, path and media-handle questions found 0 of 36; 5 of 22 questions about
things never discussed came back with history). Rare terms decide now, across the whole corpus, in a few milliseconds.

The index only selects candidates: rendering still checks every record's scope, privacy, admission and tombstones.
"""
from __future__ import annotations

from bisect import bisect_left, insort
from math import log
import json
import re
import sys
import threading
import time

_IDENTIFIER = re.compile(r"[0-9_./:-]")
_HEX_NAME = re.compile(r"(?:^|/)([a-f0-9]{64})(?:\.[a-z0-9]+)?$")
_HANDLE = re.compile(r"media:([a-f0-9]{12})[a-f0-9]*$")
_PUNCTUATION = ".:/-"
_JOINED = re.compile(r"[/:.-]+")
_SEQUENCE = re.compile(r"[a-z0-9_./:-]+|[\u4e00-\u9fff]")
_QUESTION_FRAME = re.compile(
    r"\b(?:what|when|where|which|who|why|how|did|does|do|was|were|is|are|we|you|i|the|a|an|about|with|earlier|previously|before|last|"
    r"decide|decided|conclude|concluded|conclusion|happened|remember|recall|tell|me|touched|work|recorded|that|this)\b"
    r"|之前|以前|此前|上次|那次|关于|那个|这个问题|结论|是怎么回事|怎么回事|是什么|为什么|怎么样|还记得吗|记得吗|还记得|现在|你最后|得出|的讨论|[？?“”\"]")
PAGE = 128
REFRESH_SECONDS = 2.0
# Below this many episodes the first search builds the index itself; above it a thread does, and the lane scans meanwhile.
BUILD_INLINE_MAX = 300
# Of what a question's terms weigh, how much a document must hold to be a candidate.
MIN_COVERAGE = 0.4
RARE_DOCUMENTS = 8
PREFIX_EXPANSIONS = 16
LONGER_BY = 4
# Of a search's best by coverage, how many (per result wanted) are read for an unbroken quote.
RERANKED = 8
READ_FOR_NAME = 128
FRESH_SLOTS = 2
FRESH_PAGE = 64
FRESH_SECONDS = 24 * 3600.0


def expand(tokens):
    """Terms as text writes them, plus their parts: a path's components, and an archive file by its handle."""
    out = set()
    for token in tokens:
        bare = token.rstrip(_PUNCTUATION)
        if len(bare) < 2:
            continue
        out.add(bare)
        if _JOINED.search(bare):
            # "a.desktop_export_snapshot(" holds the name someone asks about, and a question may hold the longer form.
            out.update(_parts(bare))
        named = _HEX_NAME.search(bare)
        if named:
            out.add("media:" + named[1][:12])
        handle = _HANDLE.fullmatch(bare)
        if handle:
            out.add("media:" + handle[1])
    return out


def content(question):
    """A question without the words that only make it a question. They can be rarer in history than what it asks about, and
    then a document was judged on holding "earlier" or 结论. Left whole when that is all it says."""
    return _QUESTION_FRAME.sub(" ", question.lower()).strip() or question


def contiguity(question, text):
    """How much of what the question asks appears unbroken in the text, 0 to 1: someone quoting a phrase or an error means that
    one, not any document that happens to hold all its common words apart. Over the question as written, "the" and all: only
    a stretch of question words alone counts for nothing."""
    asked = _SEQUENCE.findall(question.lower())
    meant = set(_SEQUENCE.findall(content(question)))
    if len(meant) < 2:
        return 0.0
    words = _SEQUENCE.findall(text.lower())
    pairs = set(zip(words, words[1:]))
    best = run = 0
    for pair in zip(asked, asked[1:]):
        if pair not in pairs:
            run = 0
        elif pair[0] in meant or pair[1] in meant:
            run += 1
            best = max(best, run)
    return min(1.0, best / (len(meant) - 1))


def _parts(term):
    return [part for part in _JOINED.split(term) if len(part) >= 3] if _JOINED.search(term) else []


def _extends(term):
    """A word a longer form of which is still that word (fail, failed; zebrafinch, zebrafinch12)."""
    return term.isascii() and term.isalpha() and 4 <= len(term) <= 40


def is_identifier(term):
    return len(term) >= 5 and bool(_IDENTIFIER.search(term))


class LexicalIndex:
    def __init__(self, store, tokenize, members=None):
        """``members``: (digest text, member ids) -> further terms of the episode, for what its digest does not say."""
        self.store, self.tokenize, self.members = store, tokenize, members
        self.lock = threading.Lock()
        self.absorbing = threading.Lock()
        self.ready = False
        self._reset()

    def _reset(self):
        self.postings, self.docs, self.by_episode = {}, [], {}
        self.alive = 0
        self.stamp = 0.0
        self.checked = 0.0
        self.vocabulary, self.unsorted = [], []

    # ------------------------------------------------------------------ build
    def start(self, *, wait=False):
        """Build once. A small corpus or an explicit wait builds here; otherwise in the background."""
        with self.lock:
            if self.ready or getattr(self, "_building", False):
                inline = False
                started = True
            else:
                started = False
                self._building = True
                counted = self.store.q("SELECT count(*) FROM episodes WHERE status='current'")
                inline = wait or not counted or counted[0][0] <= BUILD_INLINE_MAX
        if started:
            while wait and not self.ready and getattr(self, "_building", False):
                time.sleep(.01)
            return
        if inline:
            self._build()
        else:
            threading.Thread(target=self._build, name="memory-lexical-index", daemon=True).start()

    def _build(self):
        try:
            self._absorb(yield_between_pages=True)
            self.ready = True
        finally:
            self._building = False

    def _absorb(self, *, yield_between_pages=False):
        """Everything changed since the last look, a page at a time: the store's lock is not held across tokenizing. By
        time and id within a pass, since any number of episodes can share a time; from the last time again on the next
        pass, since another can still arrive at it."""
        after = ""
        while True:
            rows = self.store.q("SELECT episode_id,revision,scope_key,status,doc_json,updated_at,member_ids_json FROM episodes "
                                "WHERE updated_at>? OR (updated_at=? AND episode_id>?) ORDER BY updated_at, episode_id LIMIT ?",
                                (self.stamp, self.stamp, after, PAGE))
            fresh = [row for row in rows if self._changed(row)]
            prepared = [(row, self._document_terms(row)) for row in fresh]
            with self.lock:
                for row, tokens in prepared:
                    self._apply(row, tokens)
                if rows:
                    self.stamp, after = rows[-1][5], rows[-1][0]
            if len(rows) < PAGE:
                return
            if yield_between_pages:
                time.sleep(.001)

    def _changed(self, row):
        known = self.by_episode.get(row[0])
        if known is None:
            return row[3] == "current"
        return row[3] != "current" or self.docs[known][1] != row[1]

    def _document_terms(self, row):
        if row[3] != "current":
            return ()
        text = str(json.loads(row[4]).get("text") or "")
        held = expand(self.tokenize(text))
        return held | set(self.members(text, json.loads(row[6]))) if self.members else held

    def _apply(self, row, tokens):
        known = self.by_episode.pop(row[0], None)
        if known is not None:
            self.docs[known] = None
            self.alive -= 1
        if row[3] != "current":
            return
        at = len(self.docs)
        self.docs.append((row[0], row[1], row[2], row[5]))
        self.by_episode[row[0]] = at
        self.alive += 1
        for term in tokens:
            postings = self.postings.get(term)
            if postings is None:
                term = sys.intern(term)
                postings = self.postings[term] = []
                if term.isascii():
                    self.unsorted.append(term)
            postings.append(at)

    def refresh(self):
        now = time.monotonic()
        if now - self.checked < REFRESH_SECONDS:
            return
        self.checked = now
        if not self.absorbing.acquire(blocking=False):
            return
        try:
            self._absorb()
            # Replaced documents leave postings behind; a rebuild is cheap against keeping them forever.
            if len(self.docs) - self.alive > max(256, self.alive // 2):
                with self.lock:
                    self._reset()
                self._absorb()
        finally:
            self.absorbing.release()

    # ----------------------------------------------------------------- search
    def weight(self, term):
        """Cubed: over a question's words a rare one has to outweigh the several common ones around it. "What happened with
        wombat_ledger_compactor earlier?" was half covered, by what/happened/earlier, in every document holding them. A name
        with parts that no document holds whole weighs nothing: "baseline.service" inside "x-baseline.service" is its parts,
        and the gate checks it by substring."""
        if term not in self.postings and _parts(term):
            return 0.0
        return (log((self.alive + 1) / (len(self.postings.get(term, ())) + 1)) + 1) ** 3

    def rare(self, term):
        """A name that says which documents: a date or 127.0.0.1 has the form of an identifier and says little."""
        return len(self.postings.get(term, ())) <= max(RARE_DOCUMENTS, self.alive // 50)

    def _vocabulary(self):
        """Latin terms in order, for prefixes."""
        if len(self.unsorted) > 1024:
            self.vocabulary = sorted(self.vocabulary + self.unsorted)
        else:
            for term in self.unsorted:
                insort(self.vocabulary, term)
        self.unsorted = []
        return self.vocabulary

    def _lengthened(self, term):
        """Longer terms a question's word is the start of (fail, failed, failure): an excerpt-free digest still says it another way."""
        if term in self.postings and len(self.postings[term]) >= 3:
            return ()
        if not _extends(term):
            return ()
        vocabulary = self._vocabulary()
        at = bisect_left(vocabulary, term)
        out = []
        while at < len(vocabulary) and vocabulary[at].startswith(term) and len(out) < PREFIX_EXPANSIONS:
            if vocabulary[at] != term and len(vocabulary[at]) <= len(term) + LONGER_BY:
                out.append(vocabulary[at])
            at += 1
        return out

    def scorer(self, query_terms):
        """A function: how much of what the question's terms weigh a set of terms holds, 0 to 1. A term held in a longer form
        counts: lines are excerpts, and what they hold need not be in any digest this index read."""
        with self.lock:
            weights = [(t, self.weight(t), _extends(t)) for t in query_terms]
        total = sum(w for _, w, _ in weights)
        def score(held):
            return sum(w for t, w, extends in weights
                       if t in held or (extends and any(h.startswith(t) and len(h) <= len(t) + LONGER_BY for h in held))) / total if total else 0.0
        return score

    def fresh(self, scope, tokens, *, limit=FRESH_SLOTS, min_coverage=MIN_COVERAGE, within=FRESH_SECONDS, now=None, excluding=None):
        """[(episode id, coverage)] of the newest episodes the question is about, however many older ones hold it better. A
        qualification's writer held .725 of "qualification codeword 暗码" and came 82nd, behind 84 earlier turns quoting the
        words: what was just said must not have to outrank everything said before."""
        self.refresh()
        now = time.time() if now is None else now
        query = expand(tokens)
        with self.lock:
            weights = {t: self.weight(t) for t in query}
            total = sum(weights.values())
            if not total:
                return []
            scores = {}
            for term, weight in weights.items():
                for at in reversed(self.postings.get(term, ())):
                    doc = self.docs[at]
                    if doc is None or doc[3] < now - within:
                        break
                    if doc[2] == scope:
                        scores[at] = scores.get(at, 0.0) + weight
            ranked = [(at, score / total) for at, score in scores.items() if score / total >= min_coverage]
            ranked.sort(key=lambda item: -self.docs[item[0]][3])
            found = [(self.docs[at][0], coverage) for at, coverage in ranked if self.docs[at] is not None]
        kept = []
        # By pages: the newest are often the asking session's own turns, and any number of them.
        for start in range(0, len(found), FRESH_PAGE):
            page = found[start:start + FRESH_PAGE]
            marks = ",".join("?" * len(page))
            rows = self.store.q(f"SELECT episode_id,session_id FROM episodes WHERE status='current' AND scope_key=? AND episode_id IN ({marks})",
                                (scope, *[f[0] for f in page]))
            sessions = {r[0]: r[1] for r in rows}
            kept += [f for f in page if f[0] in sessions and sessions[f[0]] != excluding]
            if len(kept) >= limit:
                break
        return kept[:limit]

    def search(self, scope, tokens, *, limit=6, min_coverage=MIN_COVERAGE, question=None):
        """[(episode id, coverage, exact)] of current episodes in this scope, best first. Exact: a whole identifier the question
        names, which needs no other term. ``question``: as written, to prefer a document holding it unbroken among those
        coverage cannot tell apart."""
        self.refresh()
        query = expand(tokens)
        inside = self._holding_whole(query)
        with self.lock:
            weights = {t: self.weight(t) for t in query}
            total = sum(weights.values())
            if not total:
                return []
            scores, exact = {}, {}
            for at in inside:
                scores[at], exact[at] = 0.0, True
            for term in query:
                # A term nearly everywhere selects nothing and only costs: its weight still counts against coverage.
                postings = self.postings.get(term, ())
                if len(postings) > max(64, self.alive // 2):
                    continue
                weight = weights[term]
                special = is_identifier(term) and self.rare(term)
                for at in postings:
                    scores[at] = scores.get(at, 0.0) + weight
                    if special:
                        exact[at] = True
                # A longer form of the word counts as the word, once per document.
                seen = set(postings)
                for longer in self._lengthened(term):
                    for at in self.postings.get(longer, ()):
                        if at not in seen:
                            seen.add(at)
                            scores[at] = scores.get(at, 0.0) + weight
            ranked = sorted(scores.items(), key=lambda item: (-(item[1] + (total if exact.get(item[0]) else 0)), -item[0]))
            out = []
            for at, score in ranked:
                doc = self.docs[at]
                if doc is None or doc[2] != scope:
                    continue
                coverage = score / total
                if coverage < min_coverage and not exact.get(at):
                    continue
                out.append((doc[0], coverage, bool(exact.get(at))))
                if len(out) >= limit * RERANKED:
                    break
        return self._current(out, scope, question)[:limit]

    def _holding_whole(self, query):
        """Documents that hold a name no document has as a term, inside a longer one: those holding all its parts, read."""
        found = set()
        for term in query:
            parts = _parts(term) if is_identifier(term) and term not in self.postings else ()
            with self.lock:
                postings = [self.postings.get(part, ()) for part in parts]
            if not postings or not all(postings):
                continue
            together = set(min(postings, key=len))
            for other in postings:
                together &= set(other)
            if len(together) > READ_FOR_NAME:
                continue
            with self.lock:
                named = {self.docs[at][0]: at for at in together if self.docs[at] is not None}
            if named:
                marks = ",".join("?" * len(named))
                for eid, doc in self.store.q(f"SELECT episode_id,doc_json FROM episodes WHERE episode_id IN ({marks})", tuple(named)):
                    if term in str(json.loads(doc).get("text") or "").lower():
                        found.add(named[eid])
        return found

    def _current(self, found, scope, question=None):
        """What the store says now: a status changed between two looks, or by a repair, is not a candidate."""
        if not found:
            return []
        marks = ",".join("?" * len(found))
        rows = self.store.q(f"SELECT episode_id,doc_json FROM episodes WHERE status='current' AND scope_key=? AND episode_id IN ({marks})",
                            (scope, *[f[0] for f in found]))
        current = {r[0]: r[1] for r in rows}
        found = [f for f in found if f[0] in current]
        if question:
            quoted = {eid: contiguity(question, str(json.loads(doc).get("text") or "")) for eid, doc in current.items()}
            found.sort(key=lambda f: -(f[2] + f[1] + .5 * quoted[f[0]]))
        return found
