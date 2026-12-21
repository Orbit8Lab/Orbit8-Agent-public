"""Whole-corpus term candidates for the ASSET step (#143 part 2).

The terminologist used to read the source 30 strings at a time, in file
order. It could not tell a recurring term from a one-off, invented the
frequency the G1 workbook sorts by, proposed terms that do not occur as
written, translated "Sword" and "sword" in different batches, and was
told only the first 200 known terms, alphabetically.

Here the candidates come from the code, across the whole corpus:

1. **Mine.** Every string is cleaned of markup, then cut into candidate
   spans: Han n-grams (the function-character edges of `term_extract`),
   katakana runs, Hangul words, and Latin word n-grams whose first and
   last words are not stop words. A span counts once per string.
2. **Evidence.** Real frequency (strings containing it), whole-string
   uses (a UI label or an item name on its own), quoting or bracketing,
   capitals mid-sentence, and the string types it occurs in.
3. **Variants.** Spellings that differ only by case, spaces, hyphens or
   a plural are one candidate, written the most common way. When they
   differ by more than case the review gets a variant-cluster row.
4. **Prune.** A shorter span is dropped when a longer one accounts for
   nearly all of its uses ("Iron" inside "Iron Sword"), and candidates are
   ranked so the AI sees the strongest first.

The AI then only judges and translates candidates (`agents.judge_terms`);
it never invents a term, so every term occurs in the source as written.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .gate_checks import term_in_text
from .term_extract import _EDGE_STOP

# Placeholders, tags, printf tokens, entities and [tag]s without spaces.
# "[Fire Sword]" keeps its words: brackets around a name are evidence.
_MARKUP = re.compile(
    r"\{[^{}]*\}|<[^<>]*>|%\d*\$?[a-zA-Z]|&[a-z]+;|\$[A-Za-z_]+\$"
    r"|\[/?[A-Za-z_][\w=#./:-]*\]")
_HAN = re.compile(r"[㐀-䶿一-鿿]{2,}")
_KATAKANA = re.compile(r"[ァ-ヺー][ァ-ヺー・]+")
_HANGUL_RUN = re.compile(r"[가-힣]+(?:\s+[가-힣]+)*")
_LATIN_WORD = r"[A-Za-zÀ-ɏ0-9][A-Za-zÀ-ɏ0-9'’-]*"
_LATIN_RUN = re.compile(rf"{_LATIN_WORD}(?:[ \t]+{_LATIN_WORD})*")
_CONTRACTION = re.compile(r"['\u2019](m|ll|ve|re|d|t)$|n['\u2019]t$")
_OPEN = set("「『《【“\"'‘（([«")
_CLOSE = set("」』》】”\"'’）)]»")

# Korean particles that end a word without changing the term.
_KO_PARTICLES = ("으로", "에서", "에게", "까지", "부터", "은", "는", "이", "가",
                 "을", "를", "의", "에", "로", "와", "과", "도", "만")

# Words that never begin or end a term, in the Latin-script languages a
# source is usually written in. A term may contain them ("Sword of Light").
STOP_WORDS = frozenset("""
a an the and or but nor of to in on at by for from with without into onto
upon over under about above below after before between through during
until than then so as if when while where who whom whose which what that
this these those there here it its it's is are was were be been being am
do does did done have has had having can could will would shall should
may might must not no yes all any some each every both either neither
more most less least much many few other another such own same very too
just only also even still again ever never always often you your yours
we our ours they their theirs he him his she her hers i me my mine us
them one ones up down out off now how why get got let lets make made
use used new please click tap press select open close
oh hey hi hello okay ok yeah thanks thank sorry well good great see come
look looks like know think want need go going way thing things something
really little back time
le la les un une des du de et ou en au aux dans pour par sur avec sans
est sont ce cette ces qui que il elle ils elles vous nous ne pas plus
der die das ein eine einen dem den des und oder zu im am vom zum zur
mit ohne für auf aus bei ist sind nicht ich du er sie es wir ihr
el los las unos unas del al y o en con sin por para es son que se su
il lo gli uno una di da e ed per con su che non sono
o os as um uma do da dos das em no na nos nas com sem por para que
""".split())

MIN_FREQ = 3            # strings a span must occur in, without other evidence
MIN_FREQ_SMALL = 2      # …in a job of fewer than SMALL_JOB strings
SMALL_JOB = 300
MAX_HAN = 6             # longest Han n-gram
MAX_WORDS = 4           # longest Latin/Hangul n-gram
DOMINANCE = 0.8         # a longer span with this share of uses absorbs a shorter
EXAMPLES = 3


def clean(text: str) -> str:
    """Markup out, whitespace collapsed (term_extract stage 0)."""
    return re.sub(r"\s+", " ", _MARKUP.sub(" ", text)).strip()


@dataclass
class Candidate:
    term: str                                   # most common spelling
    hits: Set[int] = field(default_factory=set)  # indices of strings using it
    standalone: int = 0     # strings that are exactly the term
    enclosed: int = 0       # uses inside quotes or brackets
    capitalized: int = 0    # Latin: capitalised away from a sentence start
    forms: Counter = field(default_factory=Counter)  # spelling → uses
    domains: Counter = field(default_factory=Counter)
    examples: List[str] = field(default_factory=list)
    latin: bool = False
    words: int = 1

    @property
    def freq(self) -> int:
        return len(self.hits)

    @property
    def score(self) -> float:
        base = (self.freq + 3 * self.standalone + 2 * self.enclosed
                + 2 * self.capitalized)
        # A single word mostly written in lower case mid-sentence is most
        # likely ordinary vocabulary ("enemy", "days"), even when it is
        # also a label on its own: it ranks low but is still shown when
        # there is room. Names are capitalised wherever they occur.
        if (self.latin and self.words == 1 and not self.enclosed
                and self.capitalized < 0.5 * self.freq):
            return base * 0.3
        return float(base)

    def variants(self) -> List[str]:
        """Spellings that differ by more than case."""
        seen: Dict[str, str] = {}
        for form, _ in self.forms.most_common():
            seen.setdefault(form.lower(), form)
        return list(seen.values()) if len(seen) > 1 else []


def _variant_key(span: str) -> str:
    """Case, spaces, hyphens and a final plural don't make a new term."""
    key = span.lower()
    if re.fullmatch(r"[a-zÀ-ɏ0-9'’ -]+", key):
        words = key.split()
        last = words[-1] if words else key
        if len(last) > 4 and last.endswith("ies"):
            last = last[:-3] + "y"
        elif len(last) > 4 and re.search(r"(ss|x|ch|sh)es$", last):
            last = last[:-2]
        elif len(last) > 3 and last.endswith("s") and not last.endswith("ss"):
            last = last[:-1]
        key = " ".join(words[:-1] + [last])
        key = re.sub(r"[\s-]+", "", key)
    return key


def _han_spans(text: str) -> Iterable[Tuple[str, int]]:
    for m in _HAN.finditer(text):
        run = m.group()
        for n in range(2, min(MAX_HAN, len(run)) + 1):
            for i in range(len(run) - n + 1):
                gram = run[i:i + n]
                if gram[0] in _EDGE_STOP or gram[-1] in _EDGE_STOP:
                    continue
                yield gram, m.start() + i


def _katakana_spans(text: str) -> Iterable[Tuple[str, int]]:
    for m in _KATAKANA.finditer(text):
        yield m.group().strip("・"), m.start()


def _ko_word(word: str) -> str:
    for particle in _KO_PARTICLES:
        if word.endswith(particle) and len(word) - len(particle) >= 2:
            return word[:-len(particle)]
    return word


def _hangul_spans(text: str) -> Iterable[Tuple[str, int]]:
    for m in _HANGUL_RUN.finditer(text):
        words = m.group().split()
        for n in range(1, min(MAX_WORDS, len(words)) + 1):
            for i in range(len(words) - n + 1):
                gram = words[i:i + n]
                gram[-1] = _ko_word(gram[-1])
                if len(gram[-1]) >= 2 or n > 1:
                    yield " ".join(gram), m.start()


def _sentence_start(text: str, pos: int) -> bool:
    before = text[:pos].rstrip()
    return not before or before[-1] in ".!?:;\n\"“「(" or before.endswith("...")


def _latin_spans(text: str) -> Iterable[Tuple[str, int, bool]]:
    """(span, position, capitalised away from a sentence start)."""
    for m in _LATIN_RUN.finditer(text):
        tokens = [(t.group(), m.start() + t.start())
                  for t in re.finditer(r"\S+", m.group())]
        tokens = [(re.sub(r"(['’]s|['’-])$", "", w), p)
                  for w, p in tokens]
        for n in range(1, min(MAX_WORDS, len(tokens)) + 1):
            for i in range(len(tokens) - n + 1):
                gram = tokens[i:i + n]
                first, last = gram[0][0].lower(), gram[-1][0].lower()
                if (first in STOP_WORDS or last in STOP_WORDS
                        or _CONTRACTION.search(first)
                        or _CONTRACTION.search(last)
                        or first.isdigit() or last.isdigit()
                        or len(gram[0][0]) < 2 or not gram[-1][0]):
                    continue
                words = [w for w, _ in gram]
                caps = all(w[:1].isupper() for w in words
                           if w.lower() not in STOP_WORDS)
                yield (" ".join(words), gram[0][1],
                       caps and not _sentence_start(text, gram[0][1]))


def _enclosed(text: str, pos: int, span: str) -> bool:
    before = text[pos - 1] if pos > 0 else ""
    end = pos + len(span)
    after = text[end] if end < len(text) else ""
    return before in _OPEN and after in _CLOSE


def mine(texts: Sequence[str], domains: Optional[Sequence[Optional[str]]] = None,
         *, decided: Iterable[str] = ()) -> List[Candidate]:
    """Candidates across the whole corpus, strongest first. `texts` are
    the unique source strings; `domains` their string types; `decided`
    terms (client glossaries, the locked glossary) are left out."""
    raw: Dict[str, Candidate] = {}
    for idx, text in enumerate(texts):
        cleaned = clean(text)
        if not cleaned:
            continue
        whole = cleaned.strip(" .!?:;,。！？：；，…").lower()
        domain = domains[idx] if domains else None
        seen_here: Set[str] = set()
        spans = ([(s, p, False, False) for s, p in _han_spans(cleaned)]
                 + [(s, p, False, False) for s, p in _katakana_spans(cleaned)]
                 + [(s, p, False, False) for s, p in _hangul_spans(cleaned)]
                 + [(s, p, cap, True) for s, p, cap in _latin_spans(cleaned)])
        for span, pos, cap, latin in spans:
            if not span:
                continue
            c = raw.get(span.lower())
            if c is None:
                c = raw[span.lower()] = Candidate(
                    term=span, latin=latin,
                    words=len(span.split()) if latin else 1)
            c.forms[span] += 1
            c.capitalized += int(cap)
            c.enclosed += int(_enclosed(cleaned, pos, span))
            if span.lower() in seen_here:
                continue
            seen_here.add(span.lower())
            c.hits.add(idx)
            if domain:
                c.domains[domain] += 1
            if whole == span.lower():
                c.standalone += 1
            if len(c.examples) < EXAMPLES and cleaned.lower() != span.lower():
                c.examples.append(cleaned[:160])

    merged = _merge_variants(raw)
    small = len(texts) < SMALL_JOB
    floor = MIN_FREQ_SMALL if small else MIN_FREQ
    kept = {k: c for k, c in merged.items()
            if c.freq >= floor or c.standalone or c.enclosed
            or c.capitalized >= 2}
    kept = _prune_dominated(kept)
    gone = {_variant_key(t) for t in decided}
    out = [c for k, c in kept.items() if k not in gone]
    return sorted(out, key=lambda c: (-c.score, -c.freq, c.term))


def _merge_variants(raw: Dict[str, Candidate]) -> Dict[str, Candidate]:
    groups: Dict[str, List[Candidate]] = {}
    for c in raw.values():
        groups.setdefault(_variant_key(c.term), []).append(c)
    merged: Dict[str, Candidate] = {}
    for key, members in groups.items():
        if len(members) == 1:
            # Written the way most strings write it ("Plague", not the
            # first "plague" met).
            members[0].term = members[0].forms.most_common(1)[0][0]
            merged[key] = members[0]
            continue
        base = Candidate(term="", latin=members[0].latin,
                         words=max(m.words for m in members))
        for m in members:
            base.hits |= m.hits
            base.standalone += m.standalone
            base.enclosed += m.enclosed
            base.capitalized += m.capitalized
            base.forms.update(m.forms)
            base.domains.update(m.domains)
            base.examples += [e for e in m.examples
                              if e not in base.examples][:EXAMPLES]
        base.examples = base.examples[:EXAMPLES]
        # The spelling used in the most strings; the singular ("Boss",
        # not "Bosses") when it is used at least half as often, since the
        # glossary matches the term only as written.
        most = max(m.freq for m in members)
        top = max(members, key=lambda m: (
            re.sub(r"[\s-]+", "", m.term.lower()) == key
            and m.freq >= 0.5 * most, m.freq, -len(m.term)))
        base.term = top.forms.most_common(1)[0][0]
        merged[key] = base
    return merged


def _sub_spans(c: Candidate) -> Iterable[str]:
    if c.latin or " " in c.term:
        words = c.term.split()
        for n in range(1, len(words)):
            for i in range(len(words) - n + 1):
                yield " ".join(words[i:i + n])
    else:
        for n in range(2, len(c.term)):
            for i in range(len(c.term) - n + 1):
                yield c.term[i:i + n]


def _prune_dominated(kept: Dict[str, Candidate]) -> Dict[str, Candidate]:
    """Drop a span whose uses are nearly all inside one longer candidate:
    瘟疫 inside 瘟疫点, "Iron" inside "Iron Sword". A shorter span used on
    its own as well (a standalone label) is kept."""
    drop: Set[str] = set()
    for c in kept.values():
        for sub in _sub_spans(c):
            key = _variant_key(sub)
            short = kept.get(key)
            if short is None or short is c or short.standalone:
                continue
            if c.freq >= DOMINANCE * short.freq:
                drop.add(key)
    return {k: c for k, c in kept.items() if k not in drop}


def describe_domains(c: Candidate) -> str:
    return ", ".join(f"{d} {n}" for d, n in c.domains.most_common())


def occurs(term: str, texts: Sequence[str]) -> bool:
    """The verbatim check: the term is in the source as written (the same
    matching the gate and the translator's brief use)."""
    return any(term_in_text(term, t) for t in texts)
