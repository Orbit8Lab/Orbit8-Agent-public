"""Finding problems in the client's source text (#172), with the source
analysis, before anyone translates it. What is found becomes suggested
source issues (source_issues.suggest): a person confirms them onto the
client's query sheet or dismisses them.

Calibrated on the query list a client returned for job-20261208-14abd70d
(绯月杀): 107 strings under 12 queries. Three layers:

1. **Rules, per string** (free, exact): doubled words, Western
   punctuation inside Chinese, a backslash that escapes nothing,
   letter-spaced words and padding, a value typed where a placeholder
   belongs, fragments a program stitches together, test and placeholder
   text, unbalanced brackets and tags.
2. **Term spelling across the corpus** (free): a rare spelling one
   character away from a frequent one — 密火使团 beside 秘火使团.
3. **AI**: per batch of ~25 strings (or ~4k characters), batched by
   asset so neighbours share context, several calls in flight; and two
   whole-corpus passes — one thing named several ways, and one rule
   stated with different values.
"""
from __future__ import annotations

import json
import queue
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from . import prompts

HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_HAN = re.compile(f"[{HAN}]")

#: sent per AI call: whichever comes first
BATCH_STRINGS = 25
BATCH_CHARS = 4000
#: AI calls in flight at once
WORKERS = 6


@dataclass
class Text:
    """One unique source string as the checks see it."""
    uid: str
    text: str
    keys: List[str] = field(default_factory=list)
    asset: str = ""
    #: an existing translation in the file, if the client sent one
    existing: str = ""


def _finding(group: str, category: str, title: str, question: str,
             instances: List[Dict[str, Any]], *, origin: str,
             handling: str = "", priority: Optional[str] = None,
             evidence: str = "", term: Optional[str] = None
             ) -> Dict[str, Any]:
    return {"group": group, "category": category, "title": title,
            "question": question, "handling": handling,
            "priority": priority, "origin": origin, "evidence": evidence,
            "term": term, "instances": instances}


def _hit(t: Text, excerpt: str = "", fix: str = "") -> Dict[str, Any]:
    return {"uid": t.uid, "excerpt": excerpt, "suggested_fix": fix}


def _around(text: str, start: int, end: int, pad: int = 8) -> str:
    a, b = max(0, start - pad), min(len(text), end + pad)
    return (("…" if a else "") + text[a:b] + ("…" if b < len(text) else ""))


# ------------------------------------------------------------- 1. rules

#: never doubled in correct Chinese (的的, 了了 are typos; 看看, 慢慢 are not)
_FUNCTION_CHARS = "的了是在和与被把将从对向及其之而"
_PUNCT = {",": "，", ";": "；", ":": "：", "?": "？", "!": "！"}
_CJK_PUNCT = re.compile(f"(?<=[{HAN}])([,;:?!])(?=[{HAN}])")
_DOUBLE_WORD = re.compile(f"([{HAN}]{{2,4}})\\1")
_DOUBLE_CHAR = re.compile(f"([{HAN}])\\1")
_DOUBLE_LATIN = re.compile(r"\b([A-Za-z]{2,})\s+\1\b", re.I)
#: a backslash that escapes nothing: `位置\增加` (meant `\n`)
_BAD_ESCAPE = re.compile(r"\\(?![nrt\"'\\{}\[\]<>/u])(?=\S)")
_SPACED = re.compile(f"^[>\\s]*[{HAN}](?: [{HAN}])+\\s*$")
_GAP = re.compile(r"(?<=\S) {2,}(?=\S)")
_PLACEHOLDER = re.compile(r"\{[^{}]*\}|%(?:\d+\$)?[-+ #0]*\d*(?:\.\d+)?[sdif]")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_TEST_TEXT = re.compile(
    r"测试服|测试版|测试用|测试数据|内测|test\s*server|lorem ipsum|\bTODO\b|"
    r"\bFIXME\b|\bplaceholder\b|占位|xxx\w*xxx|^\s*(?:NotFound|Not Found|"
    r"Text\s*Block|New Text|TextBlock|Button|Label|Title)\s*$", re.I)
_TOKEN = re.compile(r"^[A-Za-z0-9_]{10,}$")
_FRAGMENT_KEY = re.compile(r"(?:prefix|suffix)$", re.I)
_PAIRS = (("(", ")"), ("（", "）"), ("[", "]"), ("【", "】"), ("「", "」"),
          ("《", "》"), ("{", "}"))
_OPEN_TAG = re.compile(r"<([A-Za-z][\w.-]*)(?:\s[^<>]*)?>")
_CLOSE_TAG = re.compile(r"</([A-Za-z][\w.-]*)?>")


def _is_cjk(text: str) -> bool:
    return bool(_HAN.search(text))


def _doubled(texts: Sequence[Text]) -> List[Dict[str, Any]]:
    """冥界使使团, 恢复恢复血量, 学院的的法师. A doubled single character is
    flagged when it is a function word, or when the corpus otherwise
    writes the same spot with one character and never with two (看看
    and 慢慢 recur, so they are left alone)."""
    joined = "\n".join(t.text for t in texts)
    out = []
    for t in texts:
        for m in _DOUBLE_WORD.finditer(t.text):
            word = m.group(1)
            if len(set(word)) == 1:
                continue                     # 哈哈哈哈: the char rule's job
            out.append(_hit(t, _around(t.text, m.start(), m.end()),
                            t.text[:m.start()] + word + t.text[m.end():]))
        for m in _DOUBLE_CHAR.finditer(t.text):
            ch = m.group(1)
            if m.start() and t.text[m.start() - 1] == ch:
                continue                     # three in a row: a sound
            fixed = t.text[:m.start()] + ch + t.text[m.end():]
            if ch not in _FUNCTION_CHARS:
                window = fixed[max(0, m.start() - 2):m.start() + 3]
                if (joined.count(ch * 2) > 1 or len(window) < 4
                        or joined.count(window) < 3):
                    continue
            out.append(_hit(t, _around(t.text, m.start(), m.end()), fixed))
        for m in _DOUBLE_LATIN.finditer(t.text):
            out.append(_hit(t, _around(t.text, m.start(), m.end()),
                            t.text[:m.start()] + m.group(1)
                            + t.text[m.end():]))
    return out


def rule_findings(texts: Sequence[Text], *, source_lang: str = ""
                  ) -> List[Dict[str, Any]]:
    """Every rule over every string; one finding per rule."""
    zh = source_lang.lower().startswith("zh") or (
        not source_lang and sum(map(_is_cjk, (t.text for t in texts)))
        > len(texts) / 2)
    hits: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if zh:
        hits["doubled"] = _doubled(texts)
    variants: Dict[str, List[Text]] = defaultdict(list)
    for t in texts:
        text = t.text
        if zh:
            if _CJK_PUNCT.search(text):
                m = _CJK_PUNCT.search(text)
                hits["cjk_punct"].append(_hit(
                    t, _around(text, m.start(), m.end()),
                    _CJK_PUNCT.sub(lambda x: _PUNCT[x.group(1)], text)))
            if _SPACED.match(text):
                hits["spaced"].append(_hit(
                    t, text, re.sub(f"(?<=[{HAN}]) (?=[{HAN}])", "", text)))
        m = _BAD_ESCAPE.search(text)
        if m:
            hits["escape"].append(_hit(
                t, _around(text, m.start(), m.end()),
                text[:m.start()] + "\\n" + text[m.end():]))
        if text != text.strip() and text.strip():
            hits["padding"].append(_hit(t, repr(text)[1:-1], text.strip()))
        elif _GAP.search(text) and not _SPACED.match(text):
            m = _GAP.search(text)
            hits["padding"].append(_hit(t, _around(text, m.start(), m.end())))
        if _TEST_TEXT.search(text) or (
                _TOKEN.match(text) and re.search(r"\d", text)
                and re.search(r"[A-Za-z]", text)
                and re.search(r"(.)\1{3,}", text)):
            hits["test_text"].append(_hit(t, text))
        if (any(_FRAGMENT_KEY.search(k.rsplit(",", 1)[-1]) for k in t.keys)
                or _fragment(t)):
            excerpt = text + (f"  ← {t.existing!r}" if t.existing else "")
            hits["fragment"].append(_hit(t, excerpt))
        broken = _unbalanced(text)
        if broken:
            hits["unbalanced"].append(_hit(t, f"{text}  ({broken})"))
        if _NUMBER.search(text) or _PLACEHOLDER.search(text):
            shape = _NUMBER.sub("#", _PLACEHOLDER.sub("#", text)).strip()
            variants[re.sub(r"\s+", " ", shape)].append(t)
    for group in variants.values():
        if len(group) < 2:
            continue
        typed = [t for t in group if not _PLACEHOLDER.search(t.text)]
        if typed and len(typed) < len(group):
            ref = next(t for t in group if _PLACEHOLDER.search(t.text))
            hits["hardcoded"].extend(_hit(t, f"{t.text}  ≠ {ref.text}")
                                     for t in typed)
    return [_finding(rule, *RULES[rule], hits[rule], origin=f"rule:{rule}")
            for rule in RULES if hits.get(rule)]


def _fragment(t: Text) -> bool:
    """A short string whose existing translation opens or closes with a
    space or a colon — ' sustained a minor injury', 'Missing: ' — is a
    piece the program joins with a name or number."""
    e = t.existing.replace("\n", "")
    if not e.strip() or len(t.text) > 24:
        return False
    return (e[:1] == " " or e[-1:] == " " or e.rstrip().endswith(":")
            and not t.text.rstrip().endswith(("：", ":")))


def _unbalanced(text: str) -> str:
    for a, b in _PAIRS:
        if text.count(a) != text.count(b):
            return f"{text.count(a)}×{a} {text.count(b)}×{b}"
    opened = len(_OPEN_TAG.findall(text))
    closed = len(_CLOSE_TAG.findall(text))
    if opened != closed and not re.search(r"<\w+\s*/>", text):
        return f"{opened} opening tag(s), {closed} closing"
    return ""


#: rule → (category, title, question for the client)
RULES = {
    "doubled": ("typo", "Doubled words",
                "These look like a word typed twice. OK to remove the "
                "repeat as suggested?"),
    "cjk_punct": ("punctuation", "Western punctuation in Chinese text",
                  "Western commas/colons sit between Chinese characters. "
                  "OK to use full-width punctuation as suggested?"),
    "escape": ("markup", "A backslash that escapes nothing",
               "A backslash is followed by a character it cannot escape "
               "(probably a broken \\n). Which line break encoding should "
               "these use?"),
    "spaced": ("layout", "Letter-spaced words",
               "These words are spaced letter by letter for the layout. "
               "May the translations drop the spacing and leave layout "
               "to the UI?"),
    "padding": ("layout", "Spaces padding a string or holding a gap",
                "Leading/trailing spaces or a run of spaces — a program "
                "may fill the gap with a value. Is a value inserted here, "
                "and should the translation keep the spaces?"),
    "hardcoded": ("layout", "A value typed where a placeholder is used "
                  "elsewhere",
                  "The same text exists with a placeholder and with a "
                  "fixed number. Is the number filled in by the program?"),
    "fragment": ("concatenation", "Sentence pieces joined by the program",
                 "These look like pieces of a sentence the program joins "
                 "with a name or number. Please give a full example of "
                 "each as shown in game; can they become one string with "
                 "a placeholder (needed for word order, gender and "
                 "plurals)?"),
    "test_text": ("scope", "Test, dev or placeholder text",
                  "Is this text visible to players in the release? If so, "
                  "should it be translated or replaced?"),
    "unbalanced": ("markup", "Unbalanced brackets or tags",
                   "An opening bracket or tag has no matching close (or "
                   "the reverse). Which is intended?"),
}


# ----------------------------------------------------- 2. term spelling

_NUMERALS = set("一二三四五六七八九十百千万两零0123456789")
#: grammar characters: 的玩家已 / 的玩家会 differ in a word, not a spelling
_GRAMMAR = set("的地得了着过在可以后该你我他她它们从或再将被把对于未已会要能需"
               "也都就还很更最仍尚之其这那此每各和与及并且而但却如若则因所为"
               "是有无不没请让给向到至由自")


def term_spelling_findings(texts: Sequence[Text], *, min_n: int = 4,
                           max_n: int = 6, frequent: int = 5,
                           ratio: int = 3, own: float = 0.8
                           ) -> List[Dict[str, Any]]:
    """A rare Chinese n-gram one character away from a frequent one:
    密火使团 (3 strings) beside 秘火使团 (40). Counted per string, so a
    word repeated inside one line counts once."""
    counts: Counter = Counter()
    where: Dict[str, List[Text]] = defaultdict(list)
    for t in texts:
        grams = set()
        for run in re.findall(f"[{HAN}]+", t.text):
            for n in range(min_n, max_n + 1):
                grams.update(run[i:i + n] for i in range(len(run) - n + 1))
        for g in grams:
            counts[g] += 1
            where[g].append(t)
    # Every n-gram under each one-character mask: 秘火使团 and 密火使团
    # share ?火使团. A misspelling is a rare member of a mask the
    # frequent spelling all but owns; 的玩家已 vs 的玩家会 share 的玩家?
    # with dozens of others and are just different words.
    by_mask: Dict[str, List[str]] = defaultdict(list)
    for g in counts:
        for i in range(len(g)):
            by_mask[g[:i] + "?" + g[i + 1:]].append(g)
    found: Dict[str, Dict[str, Any]] = {}
    for mask, members in by_mask.items():
        if len(members) < 2:
            continue
        total = sum(counts[g] for g in members)
        right = max(members, key=lambda g: counts[g])
        if counts[right] < frequent or counts[right] < own * total:
            continue
        i = mask.index("?")
        for g in members:
            c = counts[g]
            if g == right or c * ratio > counts[right]:
                continue
            if ({g[i], right[i]} & _NUMERALS
                    or {g[i], right[i]} & _GRAMMAR):
                continue
            # A misspelt term differs inside it; at an edge the n-gram
            # usually straddles two words (长按蓄力 / 蓄力未满) — except
            # the head of a four-character name (密火使团).
            if (i == len(g) - 1 or i == 0) and not (i == 0 and len(g) == 4):
                continue
            if g not in found or len(found[g]["right"]) < len(right):
                found[g] = {"wrong": g, "right": right, "texts": where[g],
                            "at": i}
    # 以在铁匠台用 and 可以在铁匠台 are one misspelling (the same
    # character of the same strings): keep the shortest
    kept, spots = [], set()
    for p in sorted(found.values(), key=lambda p: (len(p["wrong"]),
                                                    p["wrong"])):
        mine = {(t.uid, t.text.find(p["wrong"]) + p["at"])
                for t in p["texts"]}
        if mine & spots:
            continue
        spots |= mine
        kept.append(p)
    if not kept:
        return []
    kept.sort(key=lambda p: (-counts[p["right"]], p["wrong"]))
    return [_finding(
        "term_spelling", "typo", "Rare spellings of recurring words",
        "Each of these strings spells a recurring word differently from "
        "everywhere else (e.g. “{w}” for “{r}”). Typos to correct as "
        "suggested, or different words?".format(w=kept[0]["wrong"],
                                                r=kept[0]["right"]),
        [_hit(t, f"{p['wrong']} → {p['right']} (×{counts[p['right']]}): "
                 + _around(t.text, t.text.find(p["wrong"]),
                           t.text.find(p["wrong"]) + len(p["wrong"])),
              t.text.replace(p["wrong"], p["right"]))
         for p in kept for t in p["texts"]],
        origin="rule:term_spelling")]


# ---------------------------------------------------------------- 3. AI

AI_CATEGORIES = ("typo", "grammar", "ambiguous", "markup", "scope",
                 "concatenation")

AI_SYSTEM = prompts.text("source_checks.issues_system")

NAMING_SYSTEM = prompts.text("source_checks.naming_system")

RULES_SYSTEM = prompts.text("source_checks.rules_system")


def batches(texts: Sequence[Text], *, size: int = BATCH_STRINGS,
            chars: int = BATCH_CHARS) -> List[List[Text]]:
    """Strings of one asset stay together, so a line is judged among its
    neighbours; a batch closes at `size` strings or `chars` characters."""
    by_asset: Dict[str, List[Text]] = defaultdict(list)
    for t in texts:
        by_asset[t.asset].append(t)
    out: List[List[Text]] = []
    current: List[Text] = []
    used = 0
    for asset in sorted(by_asset):
        for t in by_asset[asset]:
            n = len(t.text) + 20
            if current and (len(current) >= size or used + n > chars):
                out.append(current)
                current, used = [], 0
            current.append(t)
            used += n
    if current:
        out.append(current)
    return out


def _parse(raw: str) -> Dict[str, Any]:
    from .llm import extract_json
    try:
        data = json.loads(extract_json(raw))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def run_parallel(jobs: Sequence[Callable[[], Any]], workers: int = WORKERS
                 ) -> List[Any]:
    """Run calls `workers` at a time on daemon threads (not a
    ThreadPoolExecutor: see llm.py on why a stuck call must not block
    exit). A call that raises gives None."""
    results: List[Any] = [None] * len(jobs)
    todo: "queue.Queue[int]" = queue.Queue()
    for i in range(len(jobs)):
        todo.put(i)

    def work():
        while True:
            try:
                i = todo.get_nowait()
            except queue.Empty:
                return
            try:
                results[i] = jobs[i]()
            except Exception:
                results[i] = None

    threads = [threading.Thread(target=work, daemon=True,
                                name="orbit8-source-checks")
               for _ in range(max(1, min(workers, len(jobs))))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    return results


def _ask(provider, system: str, user: str, max_tokens: int = 3000):
    return _parse(provider.complete(system, user, temperature=0.0,
                                    max_tokens=max_tokens))


def ai_findings(provider, texts: Sequence[Text], *,
                workers: int = WORKERS) -> List[Dict[str, Any]]:
    """Per-batch review; findings grouped by category."""
    groups = batches(texts)

    def review(batch: List[Text]):
        ids = {f"s{i}": t for i, t in enumerate(batch, 1)}
        lines = [f"[{i}] ({t.asset or '?'}) {json.dumps(t.text, ensure_ascii=False)}"
                 for i, t in ids.items()]
        data = _ask(provider, AI_SYSTEM, "\n".join(lines))
        out = []
        for item in data.get("issues") or []:
            t = ids.get(str(item.get("id", "")).strip("[]"))
            category = item.get("category")
            if t is None or category not in AI_CATEGORIES:
                continue
            out.append((category, t, item))
        return out

    hits: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    notes: Dict[str, List[str]] = defaultdict(list)
    for result in run_parallel([lambda b=b: review(b) for b in groups],
                               workers):
        for category, t, item in result or []:
            hits[category].append(_hit(
                t, str(item.get("excerpt") or "")[:300],
                str(item.get("suggested_fix") or "")[:2000]))
            if item.get("note"):
                notes[category].append(f"{t.text[:30]}: {item['note']}")
    return [_finding(f"ai:{c}", c, AI_TITLES[c], AI_QUESTIONS[c], hits[c],
                     origin="ai:review",
                     evidence="\n".join(notes[c][:5]))
            for c in AI_CATEGORIES if hits.get(c)]


AI_TITLES = {"typo": "Typos and wrong words (AI)",
             "grammar": "Broken sentences (AI)",
             "ambiguous": "Unclear without context (AI)",
             "markup": "Line breaks, tags and placeholders (AI)",
             "scope": "Developer or test text (AI)",
             "concatenation": "Sentence pieces joined by the program (AI)"}
AI_QUESTIONS = {
    "typo": "OK to correct these as suggested?",
    "grammar": "What should these say?",
    "ambiguous": "What do these mean in the game? (who speaks, what it "
                 "refers to, where it is shown)",
    "markup": "Is the line break, tag or placeholder here intended?",
    "scope": "Are these visible to players in the release? If so, should "
             "they be translated or replaced?",
    "concatenation": "Please give a full example as shown in game; can "
                     "they become one string with a placeholder?",
}


def recurring_names(texts: Sequence[Text], *, limit: int = 300,
                    min_count: int = 3) -> List[Dict[str, Any]]:
    """Chinese n-grams (2–6) seen in at least `min_count` strings that are
    not just part of a longer one seen as often — the candidates for the
    naming pass."""
    counts: Counter = Counter()
    example: Dict[str, str] = {}
    for t in texts:
        grams = set()
        for run in re.findall(f"[{HAN}]+", t.text):
            for n in range(2, 7):
                grams.update(run[i:i + n] for i in range(len(run) - n + 1))
        for g in grams:
            counts[g] += 1
            example.setdefault(g, t.text[:60])
    kept = [g for g, c in counts.items() if c >= min_count]
    closed = [g for g in kept
              if not any(counts[h] >= counts[g] for h in kept
                         if len(h) > len(g) and g in h)]
    closed.sort(key=lambda g: (-counts[g], g))
    return [{"name": g, "count": counts[g], "example": example[g]}
            for g in closed[:limit]]


_RULE_WORDS = re.compile(
    r"分|秒|天|胜|阈值|低于|高于|超过|达到|不足|以上|以下|至少|最多|每|"
    r"points?|score|minutes?|seconds?|days?|win|below|above|at least")


def ai_corpus_findings(provider, texts: Sequence[Text]
                       ) -> List[Dict[str, Any]]:
    """Two whole-corpus calls (run together): naming and rule conflicts."""
    names = recurring_names(texts)
    numeric = [t for t in texts if _NUMBER.search(t.text)
               and _RULE_WORDS.search(t.text) and len(t.text) >= 8][:400]
    ids = {f"r{i}": t for i, t in enumerate(numeric, 1)}

    def naming():
        if not names:
            return {}
        return _ask(provider, NAMING_SYSTEM, "\n".join(
            f"{n['name']} ×{n['count']} — {n['example']}" for n in names))

    def rules():
        if len(ids) < 2:
            return {}
        return _ask(provider, RULES_SYSTEM, "\n".join(
            f"[{i}] ({t.asset or '?'}) {t.text}" for i, t in ids.items()))

    named, ruled = run_parallel([naming, rules], 2)
    out = []
    for g in (named or {}).get("groups") or []:
        variants = [str(n) for n in g.get("names") or [] if str(n).strip()]
        if len(variants) < 2:
            continue
        hits = [_hit(t, next(v for v in variants if v in t.text))
                for t in texts if any(v in t.text for v in variants)]
        if hits:
            out.append(_finding(
                "ai:naming:" + "/".join(sorted(variants)), "terminology",
                str(g.get("title") or " / ".join(variants))[:200],
                str(g.get("question") or "Do these name the same thing? "
                    "What is the official name?")[:2000], hits,
                origin="ai:naming", evidence=" / ".join(variants)))
    for c in (ruled or {}).get("conflicts") or []:
        chosen = [ids[i] for i in (str(x).strip("[]") for x in
                                   c.get("ids") or []) if i in ids]
        if len(chosen) < 2:
            continue
        out.append(_finding(
            "ai:rule:" + ",".join(sorted(t.uid for t in chosen)),
            "rule_conflict", str(c.get("title") or "Rule stated twice")[:200],
            str(c.get("question") or "Which value is right?")[:2000],
            [_hit(t, t.text[:300]) for t in chosen], origin="ai:rules",
            evidence=str(c.get("evidence") or "")[:2000]))
    return out


# --------------------------------------------------------------- the job

def texts_of(job, uids: Optional[Iterable[str]] = None) -> List[Text]:
    from .source_issues import _strings, asset_of
    existing: Dict[str, str] = {}
    try:
        from . import existing_translations
        if existing_translations.choice(job):
            existing = existing_translations.by_key(job)
    except Exception:
        existing = {}
    wanted = set(uids) if uids is not None else None
    out = []
    for u in _strings(job).values():
        if wanted is not None and u.uid not in wanted:
            continue
        keys = [k for k in u.keys if k]
        out.append(Text(uid=u.uid, text=u.text, keys=keys,
                        asset=asset_of(u.context, keys[0] if keys else ""),
                        existing=next((existing[k] for k in keys
                                       if existing.get(k)), "")))
    return out


def detect(job, provider=None, *, uids: Optional[Iterable[str]] = None,
           ai: bool = True) -> Dict[str, Any]:
    """Run every check and add what is found as suggested source issues.
    `uids` limits the per-string checks to those strings (a new drop's
    new and changed ones); the corpus checks still read every string so a
    new misspelling is measured against the old spelling. No provider (a
    dry run) means the rules only."""
    from . import source_issues as si
    intake = job._intake()
    every = texts_of(job)
    scope = every if uids is None else [t for t in every
                                        if t.uid in set(uids)]
    found = rule_findings(scope, source_lang=intake.source_lang)
    scoped = {t.uid for t in scope}
    for f in term_spelling_findings(every):
        f["instances"] = [i for i in f["instances"] if i["uid"] in scoped]
        if f["instances"]:
            found.append(f)
    if ai and provider is not None and scope:
        found += ai_findings(provider, scope)
        for f in ai_corpus_findings(provider, every):
            if any(i["uid"] in scoped for i in f["instances"]):
                found.append(f)
    made = si.suggest(job, found)
    return {"checked": len(scope), "findings": sum(
        len(f["instances"]) for f in found),
            "queries": len(made), "ai": bool(ai and provider is not None)}


RECORD = "source_checks.json"


def last_run(job) -> Optional[Dict[str, Any]]:
    path = job.store.job_dir / RECORD
    return json.loads(path.read_text("utf-8")) if path.exists() else None


def run_for_job(job, provider=None, *, uids: Optional[Iterable[str]] = None,
                ai: bool = True, by: str = "pipeline") -> Dict[str, Any]:
    """`detect`, never failing the step that called it: the result (or
    the error) is recorded for the Source issues tab."""
    from datetime import datetime, timezone
    record: Dict[str, Any] = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "by": by, "scope": "all" if uids is None else "new"}
    try:
        record.update(detect(job, provider, uids=uids, ai=ai))
    except Exception as err:                 # noqa: BLE001 — recorded
        record["error"] = f"{type(err).__name__}: {err}"[:500]
    path = job.store.job_dir / RECORD
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), "utf-8")
    return record
