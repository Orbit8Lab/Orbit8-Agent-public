"""Translation-memory suggestions for the post-editing editor (stage 4 —
docs/POST_EDITING.md D15).

Two sources, both read-only here:

* the job's TM (`assets/tm.db`, `memory.TranslationMemory`): machine pairs
  the pipeline accepted, and `origin='human'` pairs written at G3;
* segments already **confirmed** in this job's post-editing sessions for
  the same language. They are not in the job TM until approval writes them
  back (stage 6), but an editor who just fixed "Open the door" should see
  that fix when "Open the doors" comes up two rows later.

Matching is word-based fuzzy matching, the way CAT tools score it: the
source is split into words (each CJK character is a word, each punctuation
mark is a token), and score = 1 - word edit distance / longer length. An
edit that only touches punctuation costs a fifth of a word, and case and
quote style are folded, so "Game saved" still finds "Game saved." (#167). Identical text
is 100; anything else is capped at 99 so "100%" always means "the same
string". Candidates come from an inverted index whose word-overlap count
is an upper bound on the score, so only strings that *could* reach the
threshold are scored exactly.

Ranking: higher score first; at the same score a post-edit beats a G3
human pair, which beats a machine pair (human-confirmed first).
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

#: Lowest score shown. Under ~70% a "match" costs more to read than it saves.
MIN_SCORE = 70
MAX_RESULTS = 5
#: Candidates scored exactly per lookup, best upper bounds first.
_MAX_CANDIDATES = 60

_ORIGIN_RANK = {"pe": 0, "human": 1, "client": 2, "machine": 3}

# CJK / kana / hangul: one character = one word (no spaces to split on).
_CJK = "぀-ヿ㐀-䶿一-鿿가-힯豈-﫿"
_TOKEN = re.compile(rf"[{_CJK}]|[^\W{_CJK}]+|\s+|[^\w\s]", re.UNICODE)


def tokens(text: str) -> List[str]:
    """Words, CJK characters, whitespace runs and single punctuation marks —
    joined back together they are exactly `text` (the diff relies on it)."""
    return _TOKEN.findall(text or "")


#: Typographic variants of one mark (#167): "Don’t" and "Don't" are the
#: same string to a translator.
_FOLD = str.maketrans({"’": "'", "‘": "'", "‛": "'", "′": "'", "＇": "'",
                       "“": '"', "”": '"', "„": '"', "″": '"', "＂": '"',
                       "\u00a0": " ", "\u202f": " "})


def fold(text: str) -> str:
    """Case and quote style folded away: the text a match is judged on."""
    return (text or "").translate(_FOLD).casefold()


def _is_mark(token: str) -> bool:
    return not token.isspace() and not any(ch.isalnum() for ch in token)


def _words(text: str) -> List[str]:
    """The tokens that count for the score: no whitespace, case- and
    quote-folded."""
    return [t for t in tokens(fold(text)) if not t.isspace()]


#: What adding, dropping or changing one punctuation mark costs, in words
#: (#167): "Game saved" vs "Game saved." scored 67 and was hidden when a
#: full stop cost as much as a word.
MARK_COST = 0.2


def _levenshtein(a: Sequence[str], b: Sequence[str]) -> float:
    """Word edit distance; an edit that only touches punctuation costs
    `MARK_COST`."""
    def cost(x: str) -> float:
        return MARK_COST if _is_mark(x) else 1.0

    previous = [0.0]
    for y in b:
        previous.append(previous[-1] + cost(y))
    for x in a:
        current = [previous[0] + cost(x)]
        for j, y in enumerate(b, start=1):
            swap = 0.0 if x == y else max(cost(x), cost(y))
            current.append(min(previous[j] + cost(x),
                               current[j - 1] + cost(y),
                               previous[j - 1] + swap))
        previous = current
    return previous[-1]


def score(query: str, candidate: str) -> int:
    """0–100. 100 only for identical text; whitespace, case, quote style or
    punctuation differences score 99 at most."""
    if query == candidate:
        return 100
    a, b = _words(query), _words(candidate)
    longest = max(len(a), len(b))
    if not longest:
        return 0
    value = round(100 * (1 - _levenshtein(a, b) / longest))
    return max(0, min(value, 99))


def diff(query: str, candidate: str) -> List[List[str]]:
    """How the TM source differs from the segment's source, as
    [[op, text], …]: `equal`, `insert` (only in the segment's source — what
    the match does not cover) and `delete` (only in the TM source)."""
    a, b = tokens(candidate), tokens(query)
    out: List[List[str]] = []

    def push(op: str, text: str) -> None:
        if not text:
            return
        if out and out[-1][0] == op:
            out[-1][1] += text
        else:
            out.append([op, text])

    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b,
                                              autojunk=False).get_opcodes():
        if op == "equal":
            push("equal", "".join(a[i1:i2]))
        else:
            push("delete", "".join(a[i1:i2]))
            push("insert", "".join(b[j1:j2]))
    return out


# ------------------------------------------------------------------ index

class Index:
    """In-memory inverted index over (source, target, origin, extra) pairs."""

    def __init__(self, entries: Iterable[dict]):
        self.entries: List[dict] = []
        self.lengths: List[int] = []
        self.word_counts: List[int] = []      # tokens that are not marks
        self.postings: Dict[str, List[Tuple[int, int]]] = {}
        self.exact: Dict[str, List[int]] = {}
        for entry in entries:
            if not entry.get("source") or not entry.get("target"):
                continue
            i = len(self.entries)
            words = _words(entry["source"])
            self.entries.append(entry)
            self.lengths.append(len(words))
            self.word_counts.append(sum(not _is_mark(w) for w in words))
            self.exact.setdefault(entry["source"], []).append(i)
            for word, n in Counter(words).items():
                if not _is_mark(word):
                    self.postings.setdefault(word, []).append((i, n))

    def __len__(self) -> int:
        return len(self.entries)

    def search(self, query: str, *, min_score: int = MIN_SCORE
               ) -> List[Tuple[int, dict]]:
        """(score, entry) for every entry scoring at least `min_score`."""
        hits: Dict[int, int] = {i: 100 for i in self.exact.get(query, [])}
        words = _words(query)
        if words:
            # overlap = shared words (multiset, punctuation aside). Each
            # word only one side has costs a full edit, so the edit
            # distance is at least the larger count of unshared words, and
            # 1 - that / longer length is an upper bound on the score.
            real = sum(not _is_mark(w) for w in words)
            overlap: Dict[int, int] = {}
            for word, n in Counter(words).items():
                for i, m in self.postings.get(word, ()):
                    overlap[i] = overlap.get(i, 0) + min(n, m)
            floor = min_score / 100
            bounds = []
            for i, shared in overlap.items():
                if i in hits:
                    continue
                unshared = max(real - shared, self.word_counts[i] - shared)
                bound = 1 - unshared / max(len(words), self.lengths[i])
                if bound >= floor:
                    bounds.append((bound, i))
            bounds.sort(reverse=True)
            for _, i in bounds[:_MAX_CANDIDATES]:
                value = score(query, self.entries[i]["source"])
                if value >= min_score:
                    hits[i] = value
        return [(value, self.entries[i]) for i, value in hits.items()]


# (path, mtime, size) -> Index: the job TM is re-read only when it changes.
_cache: Dict[Tuple[str, float, int], Index] = {}


def job_tm(tm_path: Path, locale: str) -> Index:
    """The job TM's pairs for `locale`, opened read-only. An empty index
    when the job has no TM yet."""
    path = Path(tm_path)
    if not path.exists():
        return Index(())
    stat = path.stat()
    key = (f"{path}|{locale}", stat.st_mtime, stat.st_size)
    if key not in _cache:
        if len(_cache) > 32:
            _cache.clear()
        try:
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro",
                                   uri=True)
            try:
                rows = conn.execute(
                    "SELECT source, target, origin FROM tm WHERE locale = ?",
                    (locale,)).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            rows = []
        _cache[key] = Index(
            {"source": s, "target": t,
             "origin": o if o in ("human", "client") else "machine"}
            for s, t, o in rows)
    return _cache[key]


def suggest(source: str, *, mt_target: str, indexes: Iterable[Index],
            limit: int = MAX_RESULTS, min_score: int = MIN_SCORE
            ) -> List[dict]:
    """Ranked matches for `source` (the job's original-language text).

    Leaves out the machine pair for this very string (it IS the MT the
    editor already sees) and repeats of the same translation: one row per
    target, the best-ranked one kept."""
    found: List[Tuple[int, int, str, dict]] = []
    for index in indexes:
        for value, entry in index.search(source, min_score=min_score):
            if (value == 100 and entry["origin"] == "machine"
                    and entry["target"] == mt_target):
                continue
            found.append((-value, _ORIGIN_RANK.get(entry["origin"], 3),
                          entry.get("at") or "", entry))
    # newest post-edit first among equals: sort by `at` descending
    found.sort(key=lambda f: f[2], reverse=True)
    found.sort(key=lambda f: (f[0], f[1]))
    out, seen = [], set()
    for neg, _, _, entry in found:
        if entry["target"] in seen:
            continue
        seen.add(entry["target"])
        value = -neg
        out.append({
            "source": entry["source"], "target": entry["target"],
            "score": value, "origin": entry["origin"],
            "by": entry.get("by"), "at": entry.get("at"),
            "diff": [] if value == 100 else diff(source, entry["source"]),
        })
        if len(out) >= limit:
            break
    return out
