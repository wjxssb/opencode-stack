"""Edit distance, error rates and term recall. Standard library only."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from .normalize import is_cjk, normalize


def edit_counts(ref: Sequence[str], hyp: Sequence[str]) -> tuple[int, int, int]:
    """(substitutions, deletions, insertions) of a minimal alignment."""
    rows, cols = len(ref) + 1, len(hyp) + 1
    previous = [(j, 0, 0, j) for j in range(cols)]  # (cost, sub, del, ins)
    for i in range(1, rows):
        current = [(i, 0, i, 0)]
        for j in range(1, cols):
            if ref[i - 1] == hyp[j - 1]:
                best = previous[j - 1]
            else:
                c, s, d, n = previous[j - 1]
                best = (c + 1, s + 1, d, n)
            c, s, d, n = previous[j]
            if c + 1 < best[0]:
                best = (c + 1, s, d + 1, n)
            c, s, d, n = current[j - 1]
            if c + 1 < best[0]:
                best = (c + 1, s, d, n + 1)
            current.append(best)
        previous = current
    _, subs, dels, ins = previous[-1]
    return subs, dels, ins


@dataclass
class ErrorRate:
    """Corpus-level error rate: total errors over total reference units."""
    units: int = 0
    subs: int = 0
    dels: int = 0
    ins: int = 0
    utterances: int = 0
    empty_hyp: int = 0

    def add(self, ref: Sequence[str], hyp: Sequence[str]) -> None:
        s, d, i = edit_counts(ref, hyp)
        self.units += len(ref)
        self.subs += s
        self.dels += d
        self.ins += i
        self.utterances += 1
        if ref and not hyp:
            self.empty_hyp += 1

    @property
    def rate(self) -> float:
        return (self.subs + self.dels + self.ins) / self.units if self.units else float("nan")

    def as_dict(self) -> dict[str, float | int]:
        return {"rate": round(self.rate * 100, 3), "units": self.units, "sub": self.subs, "del": self.dels,
                "ins": self.ins, "utterances": self.utterances, "empty_hyp": self.empty_hyp}


def error_rate(pairs: Iterable[tuple[str, str]], tokenizer: Callable[[str], list[str]]) -> ErrorRate:
    total = ErrorRate()
    for ref, hyp in pairs:
        total.add(tokenizer(ref), tokenizer(hyp))
    return total


# ---- terms -----------------------------------------------------------------

def term_key(term: str) -> str:
    """A term as it is matched: lower case, no spaces or punctuation, digits kept
    ("Open Code" = "open-code" = "OpenCode"; "V 100" = "V100")."""
    return normalize(term, numbers=False).replace(" ", "")


def contains_term(text: str, term: str, max_words: int = 5) -> bool:
    """Whether `text` has the term, ignoring case, spacing and punctuation, but
    never as a fragment of a longer word ("trace" is not in "tracer")."""
    key = term_key(term)
    if not key:
        return False
    tokens = normalize(text, numbers=False).split()
    if any(is_cjk(ch) for ch in key):
        return key in "".join(tokens)
    for index, token in enumerate(tokens):
        joined = ""
        for other in tokens[index:index + max_words]:
            if is_cjk(other[0]):
                break
            joined += other
            if joined == key:
                return True
            if not key.startswith(joined):
                break
    return False


def contains_exact(text: str, term: str) -> bool:
    """The exact surface form, case included, as a whole token."""
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", text) is not None


@dataclass
class TermRecall:
    """Recall of terms that the reference contains; and how often a listed term
    shows up in the output although the reference does not have it."""
    expected: int = 0
    found: int = 0
    exact: int = 0
    false_insertions: int = 0
    utterances: int = 0
    per_term: dict[str, list[int]] = field(default_factory=dict)

    def add(self, ref: str, hyp: str, terms: Iterable[str]) -> None:
        self.utterances += 1
        for term in terms:
            in_ref = contains_term(ref, term)
            in_hyp = contains_term(hyp, term)
            if in_ref:
                stats = self.per_term.setdefault(term, [0, 0])
                stats[0] += 1
                self.expected += 1
                if in_hyp:
                    stats[1] += 1
                    self.found += 1
                    if contains_exact(hyp, term):
                        self.exact += 1
            elif in_hyp:
                self.false_insertions += 1

    def as_dict(self) -> dict[str, float | int]:
        rate = lambda n: round(100 * n / self.expected, 2) if self.expected else float("nan")
        return {"expected": self.expected, "found": self.found, "recall": rate(self.found),
                "exact_form": rate(self.exact), "false_insertions": self.false_insertions,
                "utterances": self.utterances}
