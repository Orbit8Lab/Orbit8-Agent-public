"""Deterministic Tier-1 gate — ported from localization-pipeline
`locpipe/gate.py`. Free, instant, runs on every string every iteration.
Never spend a model call on what a regex settles (design §4).

Emits the same ``Finding`` schema as the LLM Critic so downstream consumers
cannot tell (and must not care) which produced a finding.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from .schemas import BugType, Finding, Severity

# Placeholders that must survive translation verbatim.
PLACEHOLDER_PATTERNS = [
    r"\{[^{}\n]*\}",        # {0}, {name}, {level}
    r"%\d*\$?[sdif]",       # %s, %d, %1$s
    r"\$[A-Za-z_]+\$",      # $VAR$
    r"\[[^\[\]\n]+\]",      # [Attack], [Concept(...)]
]
MARKUP_PATTERN = r"</?[A-Za-z][^<>\n]*>|</>"   # <color=...>, <GeneralFont_12>, </>

SCRIPT_RANGES = {
    "han": r"一-鿿㐀-䶿",
    "kana": r"぀-ヿ",
    "hangul": r"가-힯ᄀ-ᇿ㄰-㆏",
    "cyrillic": r"Ѐ-ӿ",
}
# Scripts a target locale legitimately uses (latin/digits always allowed).
ALLOWED_SCRIPTS = {
    "zh": {"han"}, "zh-tw": {"han"}, "ja": {"han", "kana"},
    "ko": {"hangul", "han"},  # hanja is rare but legitimate in ko games
    "ru": {"cyrillic"}, "uk": {"cyrillic"},
}

# Targets whose locked terms legitimately inflect (case endings).
# Valid `case` values for a glossary entry. Enumerated so a typo is a
# loud error rather than a silent downgrade: an unrecognised value used
# to fall through to `context`, which enforces nothing — reproducing the
# exact failure shape that hid the BOSS bug, where a check that quietly
# does not run looks identical to a check that passes.
TERM_CASE_MODES = ("context", "exact", "sanctioned")

INFLECTED_TARGETS = {"ru", "uk", "pl", "cs"}


@dataclass
class GateConfig:
    source_lang: str = "zh"
    target_lang: str = "ko"
    locked_terms: Dict[str, str] = field(default_factory=dict)
    # Terms of `locked_terms` no person ratified (#168): the glossary's
    # PREFERRED renderings. A deviation is a MEDIUM finding for a person to
    # confirm, never a locked-term defect, and never a reason to refuse a
    # client's own earlier translation. Empty = every term is locked.
    preferred: List[str] = field(default_factory=list)
    # source term -> operator-approved alternate renderings. A variant is
    # a DECISION recorded on the glossary entry, not a fuzzy match.
    term_variants: Dict[str, List[str]] = field(default_factory=dict)
    # source term -> {"verb": "craft", "noun": "crafting"}. A glossary
    # holds ONE string per term, but Chinese source terms are routinely
    # both verb and noun (合成 = craft / crafting). Declaring the forms is
    # what lets the gate accept "used to craft" without weakening into
    # fuzzy matching.
    term_forms: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # source term -> one of TERM_CASE_MODES ("context" default).
    # Capitalization is usually a STYLE question (rules CAP-*) rather
    # than term identity, so `context` does not enforce it and T3 judges
    # it with surrounding context. `exact` is for proper names.
    # `sanctioned` rejects only the all-caps screaming form — see
    # `locked_in_target` for why that third mode had to exist.
    term_case: Dict[str, str] = field(default_factory=dict)
    dnt: List[str] = field(default_factory=list)
    # (source term or None, rendering): what the client's glossary forbids
    # (#143) — for that term when it is in the source, or everywhere.
    forbidden: List[Tuple[Optional[str], str]] = field(default_factory=list)
    length_ratio_bounds: tuple = (0.2, 5.0)
    min_len_for_ratio: int = 10
    # Display-width budget: string type -> max target/source width ratio.
    # Scoped by TYPE because overflow is a property of the widget, not the
    # language: a button cannot reflow, a wiki paragraph can. Types absent
    # from this map are exempt — silence beats crying wolf on text that has
    # room to wrap.
    #
    # Anchored on SHIPPED, professionally localized games — 9,597 en/zh
    # string pairs from Factorio and Endless Legend — at the p95 of each
    # string type: UI 2.38, Item 2.50, Skill 2.50, System 2.44. Those
    # strings passed a studio's QA in a real UI, so the ceiling is one
    # that demonstrably FITS rather than one describing how verbose a
    # given translator happens to be.
    #
    # Deliberately NOT fitted to the project being scanned: one live
    # project's own p95 is 2.80, and calibrating on it would inherit that
    # verbosity and define its own tail as normal. Two studios agreeing
    # (medians 1.60 and 1.67, different genres/engines/vendors) is the
    # evidence that makes an external anchor safer than a local one.
    #
    # Caveat carried deliberately: those corpora are en→zh while this
    # pipeline runs zh→en. Ratios are measured en_width/zh_width in both,
    # so they are comparable, but compression into Chinese is not the
    # exact mirror of expansion out of it. Re-fit when in-game overflow
    # data exists — that is ground truth, this is a well-founded proxy.
    width_budget: Dict[str, float] = field(default_factory=lambda: {
        "UI": 2.4, "Skill": 2.5, "Item": 2.5, "System": 2.45,
    })
    # Below this source width a ratio is statistical noise: a 1-glyph
    # source (2 columns) hits 3.5x on any ordinary English word, which is
    # a fact about short labels, not a defect. Such strings need a real
    # per-widget max_len, not a ratio.
    min_width_for_ratio: int = 6
    # Report width-ratio outliers as LOW/advisory rather than MEDIUM
    # defects. Default ON: without real per-widget geometry the check
    # cannot distinguish overflow from ordinary zh→en expansion, and it
    # was measured at 16 of 22 false positives on adjudicated data.
    # Set False on a project that supplies max_len and wants the
    # heuristic treated as a defect.
    width_ratio_advisory: bool = True
    ko_hanja_max_run: int = 3
    ko_hanja_ratio: float = 0.25
    # Style rules whose enforcement bin is "mechanical" (style_guide.py).
    # Language-specific grammar lives in the guide DATA, never in this
    # engine code — adding a locale means authoring a guide, not editing
    # the gate.
    style_guide: object = None


def _scripts_for(lang: str) -> set:
    """Expected scripts for a locale tag, falling back to its base tag.

    `zh-CN` -> `zh`, `pt-BR` -> `pt`. An unknown language yields an
    empty set, which callers read as "no expectation".
    """
    tag = (lang or "").lower()
    if tag in ALLOWED_SCRIPTS:
        return ALLOWED_SCRIPTS[tag]
    return ALLOWED_SCRIPTS.get(tag.split("-")[0], set())


def term_in_text(term: str, text: str) -> bool:
    """CJK-safe term matching.

    The docstring here used to claim CJK-safety while doing the
    opposite: it anchored ASCII term edges with ``\\b``, and since
    Python's ``\\w`` includes Han there is no boundary between 毁 and
    the B of BOSS — so a Latin term embedded in Chinese matched
    NOTHING. The guard is only meaningful against another Latin
    character, so it is written that way. See `term_spans` for the
    measured consequence.
    """
    term_l, text_l = term.lower(), text.lower()
    left = r"(?<![0-9A-Za-z])" if (term_l[:1].isascii()
                                   and term_l[:1].isalnum()) else ""
    right = r"(?![0-9A-Za-z])" if (term_l[-1:].isascii()
                                   and term_l[-1:].isalnum()) else ""
    if not left and not right and not _SPACE.search(term_l):
        return term_l in text_l
    return re.search(left + _escape_term(term_l) + right, text_l) is not None


_SPACE = re.compile(r"\s+")


def _escape_term(term: str) -> str:
    """A term as a pattern whose spaces match any run of whitespace — a
    non-breaking space or a double space does not make a new word (#168)."""
    return r"\s+".join(re.escape(part) for part in _SPACE.split(term.strip()))


def term_spans(term: str, text: str) -> List[tuple]:
    """Every ``(start, end)`` where `term` matches, same rules as
    `term_in_text`. Positions are what makes longest-match possible."""
    term_l, text_l = term.lower(), text.lower()
    # `\b` guards an ASCII term so "spirit" does not match inside
    # "spirited". But Python's `\w` includes Han, so in CJK source there
    # is NO boundary between 毁 and the B of BOSS and the term matched
    # nothing at all: on project002 the glossary locked BOSS -> "Boss"
    # while every occurrence shipped as "BOSS", because the term never
    # reached the translator's brief or the gate.
    #
    # The guard is only meaningful against ANOTHER Latin letter, so it is
    # expressed that way: forbid a Latin/digit neighbour rather than
    # demand a word boundary. Han, punctuation and string edges all
    # satisfy it, which is what makes an embedded Latin term reachable
    # while "spirited" is still excluded.
    left = r"(?<![0-9A-Za-z])" if (term_l[:1].isascii()
                                   and term_l[:1].isalnum()) else ""
    right = r"(?![0-9A-Za-z])" if (term_l[-1:].isascii()
                                   and term_l[-1:].isalnum()) else ""
    pattern = left + _escape_term(term_l) + right
    return [(m.start(), m.end()) for m in re.finditer(pattern, text_l)]


_PLURAL = r"(?:s|es)?"


def _word_forms(word: str) -> str:
    """A glossary word with its plural optional — in both directions.

    A term may be stored in the plural ("Ember Coins") and written in the
    singular ("You earned 1 Ember Coin"), or the other way round; adding a
    suffix alone only covered the second (#167). So the word's singular
    stem is matched, with an optional plural ending: "coins" → coin(s|es)?,
    "boxes" → box(es)?.

    "-es" is only a plural ending after a sibilant (box·es, match·es,
    glass·es, buzz·es): stripping it anywhere turned "notes" into "not"
    and "modes" into "mod", so the term claimed unrelated text. A word
    ending in "ss", "us" or "is" ("Glass", "Bonus", "Axis") is not a
    plural, so its "s" stays."""
    stems = {word}
    if re.search(r"(?:s|x|z|ch|sh)es$", word) and len(word) > 4:
        stems.add(word[:-2])
    if (len(word) > 2 and word.endswith("s")
            and not word.endswith(("ss", "us", "is"))):
        stems.add(word[:-1])
    alternatives = "|".join(re.escape(w) for w in
                            sorted(stems, key=len, reverse=True))
    return f"(?:{alternatives}){_PLURAL}"


def _inflected_spans(term: str, text: str) -> List[tuple]:
    """Spans where `term` occurs with ANY of its words pluralized.

    An English multi-word term is written inflected in real scripts, and
    not always on the last word: the glossary holds "Firework Festival"
    while the script says "Fireworks Festival"; it holds "Spirit
    Guardian" while the script says "Spirit Guardians". Both broke the
    same way — the longer term matched nothing, so a nested short term
    ("Festival", "spirit") claimed the span and produced a terminology
    defect against a correct translation.

    Matching an optional plural suffix after EVERY word covers both, and
    the two earlier point-fixes (trailing "s", trailing "es") collapse
    into it. Only COVERAGE is decided here — which term owns the span —
    so a loose match costs nothing: the finding itself is still raised by
    the exact term, and a term absent from the source still matches
    nothing.
    """
    if not term or not term[-1:].isascii():
        return []
    words = [w for w in re.split(r"(\s+)", term.lower()) if w]
    pattern = "".join(r"\s+" if w.isspace() else _word_forms(w)
                      for w in words)
    left = r"\b" if term[:1].isalnum() else ""
    try:
        return [(m.start(), m.end())
                for m in re.finditer(left + pattern + r"\b", text.lower())]
    except re.error:
        return []


def applicable_terms(source: str,
                     locked_terms: Dict[str, str]) -> Dict[str, str]:
    """The locked terms a source string is actually subject to, resolving
    NESTED entries by longest match.

    A termbase legitimately contains a term inside a longer one —
    "Spirit" and "Spirit Guardian", "Season Seed" and "Autumn Season
    Seed", "Festival" and "Firework Festival". The check ran each entry
    independently, so "Find your Spirit Guardian" was held to BOTH
    "Spirit Guardian" -> 守护灵 AND "Spirit" -> 灵体, and a correct
    translation was reported as a terminology defect because 灵体 was
    absent. On the Nomori termbase 29 pairs nest this way, most of them
    the seasonal families, so the noise was systematic rather than rare.

    Longest match wins the text it covers: once "Autumn Spirit Guardian"
    claims a span, "Spirit Guardian" and "Spirit" cannot be required
    inside it. A shorter term still applies where it occurs on its own —
    "The spirit fled the Spirit Guardian" is subject to both.

    Ordering is by match length, then term length, so the decision never
    depends on dict insertion order (the glossary is merged from three
    tiers, and its order is not meaningful).
    """
    claimed: List[tuple] = []
    applicable: Dict[str, str] = {}
    candidates = []
    for term, rendering in locked_terms.items():
        spans = term_spans(term, source) or _inflected_spans(term, source)
        for start, end in spans:
            candidates.append((end - start, len(term), term, rendering,
                               start, end))
    for _len, _tlen, term, rendering, start, end in sorted(
            candidates, key=lambda c: (-c[0], -c[1], c[4])):
        if any(start < c_end and end > c_start for c_start, c_end in claimed):
            continue                    # covered by a longer term
        claimed.append((start, end))
        applicable[term] = rendering
    return applicable


def _screams(locked: str, target: str) -> bool:
    """Does `target` render `locked` in ALL-CAPS where it should not?

    Only fires when the mandated form is NOT itself all-caps: a term
    like "HP" is an initialism and its uppercase form is correct, so
    flagging it would be nonsense. Single characters are excluded for
    the same reason ("press A").

    Compared per-word so a multi-word term is judged on the words that
    carry the casing, not on its punctuation.
    """
    want_words = [w for w in re.findall(r"[0-9A-Za-z]+", locked) if w]
    if not want_words:
        return False
    # A term whose own mandated form is all-caps has no screaming form.
    if all(w.isupper() for w in want_words):
        return False
    # Inflected spans too: the screaming form of "Boss" appears as
    # "BOSSES" as often as "BOSS", and judging only exact spans would
    # let the plural through.
    spans = term_spans(locked, target) or _inflected_spans(locked, target)
    for start, end in spans:
        got = target[start:end]
        got_words = [w for w in re.findall(r"[0-9A-Za-z]+", got) if w]
        # Ignore 1-char words: "A"/"I" are trivially uppercase.
        judged = [w for w in got_words if len(w) > 1]
        if not judged:
            continue
        if all(w.isupper() for w in judged) and any(
                not w.isupper() for w in want_words if len(w) > 1):
            return True
    return False


def locked_in_target(locked: str, target: str, target_lang: str,
                     morphology=None, variants: Iterable[str] = (),
                     forms: Optional[Dict[str, str]] = None,
                     case: str = "context") -> bool:
    """Glossary-compliance matching.

    Four things can satisfy a locked term, in order of authority:

    1. the exact form;
    2. a declared part-of-speech FORM of it ("craft" for a term stored as
       "Crafting") — cross-POS identity the matcher cannot derive, so it
       is recorded on the entry as a decision;
    3. an operator-approved VARIANT recorded on the glossary entry
       ("Source of Plague" for "Plague Source") — a decision, never a
       guess;
    4. a legitimate inflection of it, per the target language's
       morphology profile (style_guide.Morphology). No language rules
       live here: this function executes a profile, it does not know
       English or Russian.

    ``case`` says whether capitalization is part of term IDENTITY:

    - ``context`` (default) — any casing satisfies the term. A term names
      a WORD; whether it is capitalized in a given sentence is a style
      rule (CAP-*), judged with context in T3.
    - ``exact`` — one casing only. For proper names.
    - ``sanctioned`` — reject the SCREAMING form, accept any casing a
      human would write. For the commonest real case, which neither
      other mode fits: a word that is Title Case as a system name and
      lowercase as a common noun, where the client has nonetheless
      banned all-caps.

      Measured on project002, whose glossary locks BOSS -> "Boss":
      ``context`` let 8 casing defects the post-editor rejected go
      unflagged, while ``exact`` caught them but also flagged "killed
      the boss" and "a boss fight" — both ACCEPTED by that post-editor
      as CAP-02/13 common-noun usage. ``sanctioned`` is the mode that
      wants neither.

    Without a profile the legacy behaviour applies (stem tolerance for
    the inflected-target list), so callers that predate style guides keep
    working.
    """
    if case not in TERM_CASE_MODES:
        raise ValueError(
            f"unknown glossary case mode {case!r} for term {locked!r} "
            f"(expected one of {', '.join(TERM_CASE_MODES)}). Refusing to "
            f"fall back to 'context', which would silently enforce "
            f"nothing.")
    if case == "exact" and locked not in target:
        # A proper name whose casing is wrong: the WORD is present but
        # not in its mandated form, so this is a real finding.
        if term_in_text(locked, target):
            return False
    if case == "sanctioned" and _screams(locked, target):
        return False
    if term_in_text(locked, target):
        return True
    # A declared form is a base to inflect from, not a fixed string: a
    # glossary that declares verb "craft" must also accept "crafted".
    for form in (forms or {}).values():
        if not form:
            continue
        if term_in_text(form, target):
            return True
        if morphology is not None and morphology.matches(form, target):
            return True
    for variant in variants:
        if variant and term_in_text(variant, target):
            return True
    if morphology is not None:
        return morphology.matches(locked, target)
    if target_lang.split("-")[0].lower() not in INFLECTED_TARGETS:
        return False
    words = locked.lower().split()
    if not words or len(words[-1]) < 5:
        return False
    for cut in (2, 3):
        stem = words[-1][:-cut]
        if len(stem) >= 4 and " ".join(words[:-1] + [stem]) in target.lower():
            return True
    return False


def glossary_breaches(source: str, target: str, cfg: "GateConfig"
                      ) -> Dict[str, str]:
    """How `target` fails the glossary, judged exactly as the gate judges
    it (#168): source term (or the banned text) → what the glossary wants.

    - a LOCKED term the target does not follow — longest match in the
      source, then the term's declared forms, approved variants,
      capitalization and the target language's morphology — wants its
      rendering;
    - a rendering the client's glossary forbids wants anything else.

    A preferred (unlocked) term never counts: it does not refuse a
    client's own earlier translation. Every place that asks "does this
    translation follow the glossary?" — reusing an earlier translation,
    trusting it as QA truth, warning an editor — asks it here, so none can
    disagree with the gate."""
    morphology = getattr(cfg.style_guide, "morphology", None)
    preferred = set(cfg.preferred)
    out: Dict[str, str] = {}
    for term, rendering in applicable_terms(source,
                                            cfg.locked_terms).items():
        if term not in preferred and not locked_in_target(
                rendering, target, cfg.target_lang, morphology=morphology,
                variants=cfg.term_variants.get(term, ()),
                forms=cfg.term_forms.get(term),
                case=cfg.term_case.get(term, "context")):
            out[term] = rendering
    for term, text in cfg.forbidden:
        if term and not term_in_text(term, source):
            continue
        if term_in_text(text, target):
            key = term or text
            wanted = f'not "{text}"'
            out[key] = f"{out[key]}; {wanted}" if key in out else wanted
    return out


def glossary_breaks(source: str, target: str, cfg: "GateConfig") -> List[str]:
    """The terms (or banned texts) `target` breaks: `glossary_breaches`."""
    return list(glossary_breaches(source, target, cfg))


def _extract_placeholders(text: str) -> Counter:
    found: Counter = Counter()
    for pattern in PLACEHOLDER_PATTERNS + [MARKUP_PATTERN]:
        found.update(re.findall(pattern, text))
    return found


def _strip_untranslatables(text: str, cfg: GateConfig) -> str:
    for pattern in PLACEHOLDER_PATTERNS + [MARKUP_PATTERN]:
        text = re.sub(pattern, " ", text)
    for literal in cfg.dnt:
        text = text.replace(literal, " ")
    return text


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


# --------------------------------------------------------- display width
#
# UI overflow is a GEOMETRY problem, so it has to be measured in the unit
# the widget cares about — rendered columns — not in characters and not in
# words. The two obvious metrics both mislead on zh→en:
#
#   弓 → "Longbow"    chars 7.0x   words 1.0x   width 3.5x
#   攻击力 → "Attack Power"  chars 4.0x   words 0.7x   width 2.0x
#
# Characters overstate expansion (they ignore that 攻 occupies two columns);
# WORDS erase it entirely — "Longbow" is one word however wide it renders,
# so a word-ratio rule reports no growth on exactly the short UI labels
# that overflow buttons. Word counting stays correct for QUOTING, which is
# what analysis.count_words does and why this is a separate function.
#
# Measured over a live zh→en corpus (1330 single-line entries), median
# target/source width is ~1.8x — the real expansion, well above the ~1.3x
# rule of thumb carried over from European pairs.

def display_width(text: str) -> int:
    """Rendered column count: East-Asian Wide/Fullwidth glyphs cost 2, all
    other characters 1.

    A proxy, deliberately: proportional fonts make "WWW" and "iii" both
    three columns but very different pixel widths, so this captures the
    systematic double-width effect and not the last stretch of it. Exact
    pixels need font metrics the .po does not carry.

    Combining marks (accents, Hangul jamo fillers) cost 0 — they render
    inside the preceding glyph rather than advancing the cursor.
    """
    total = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        total += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return total


def width_ratio(source: str, target: str) -> float:
    """Target display width as a multiple of the source's. 0.0 when the
    source has no measurable width (pure placeholder/markup)."""
    src = display_width(source)
    return (display_width(target) / src) if src else 0.0


_SPEAKER_SRC = re.compile(r"^\s*([A-Za-z][A-Za-z .\'-]{0,30}?)\s*:")
_SPEAKER_TGT = re.compile(r"^\s*([^\s:：]{1,20})\s*[:：]")


def speaker_mismatch(source: str, target: str,
                     locked_terms: Dict[str, str]) -> Optional[tuple]:
    """`(source speaker, target speaker, expected)` when a dialogue line's
    target names a DIFFERENT character, else None.

    Game scripts prefix dialogue with the speaker, and the speaker names
    are already locked glossary terms ("Yuki" -> "小雪"), so the mapping
    needed to check this exists without any new configuration.

    This is the signal for a MISALIGNED row — a target that is not a
    translation of its source at all. It fires only when BOTH sides carry
    a prefix AND the source speaker is a locked term AND the target's
    prefix is a known rendering of some OTHER locked term. Anything less
    certain — an unmapped name, a missing prefix, a target prefix that is
    not a known character — returns None rather than guessing.

    Why a prefix disagreement is sufficient evidence on its own: measured
    over the Nomori zh-CN corpus, 1302 speaker-tagged lines render the
    speaker correctly, 3 name a different character, and 57 are unmapped
    (skipped). Translators do not silently swap one character's name for
    another's — when the prefix says someone else, the line is someone
    else's.

    KNOWN LIMIT: a line whose ONLY defect is a misrendered speaker
    ("Kodama: Hello!" -> "小雪:你好！", a faithful translation with one
    wrong name) is reported as misalignment rather than terminology. That
    is a deliberate trade: the message names both speakers and asks the
    client to confirm the line mapping, so a reader can tell the two
    apart, and the corpus above contains no such case. Revisit if one
    appears.
    """
    src_match = _SPEAKER_SRC.match(source)
    tgt_match = _SPEAKER_TGT.match(target)
    if not src_match or not tgt_match:
        return None
    src_speaker = src_match.group(1).strip()
    tgt_speaker = tgt_match.group(1).strip()
    expected = None
    for term, rendering in locked_terms.items():
        if term.strip().lower() == src_speaker.lower():
            expected = rendering
            break
    if expected is None:
        return None                     # not a known character: stay quiet
    if _normalize(tgt_speaker) == _normalize(expected):
        return None                     # correct rendering
    # Only claim misalignment when the target names ANOTHER known
    # character. A merely misrendered speaker is a terminology defect and
    # belongs to that check, not this one.
    others = {r for t, r in locked_terms.items()
              if t.strip().lower() != src_speaker.lower()}
    if not any(_normalize(tgt_speaker) == _normalize(other)
               for other in others):
        return None
    return (src_speaker, tgt_speaker, expected)


def run_gate(key: str, source: str, target: str, cfg: GateConfig,
             term_decisions: Optional[Dict[str, str]] = None,
             max_len: Optional[int] = None,
             domain: Optional[str] = None,
             string_type: Optional[str] = None) -> List[Finding]:
    """All Tier-1 checks for one string. Returns [] when clean.
    ``domain`` selects the applicable style rules (UI rules must not fire
    on dialogue). ``string_type`` (standards.STRING_TYPES — UI/Skill/Item/
    …) selects the display-width budget; without it the width check stays
    silent rather than guessing a widget class."""
    findings: List[Finding] = []

    # 1. empty output
    if not target.strip():
        return [Finding(key=key, bug_type=BugType.OMISSION,
                        severity=Severity.HIGH,
                        message="Empty translation.", evidence="")]

    # 1b. MISALIGNMENT: the target is not a translation of this source.
    #     Runs before every component check because it SUBSUMES them. A
    #     misaligned dialogue row trips terminology (wrong speaker name)
    #     and placeholder (absent markup) by construction, and reporting
    #     those is actively harmful: told "render 'Yuki' as '小雪'", a
    #     client edits a translation that was never Yuki's line. The
    #     component failures are consequences; this is the cause.
    misaligned = speaker_mismatch(source, target, cfg.locked_terms)
    if misaligned:
        src_speaker, tgt_speaker, expected = misaligned
        return [Finding(
            key=key, bug_type=BugType.MISTRANSLATION, severity=Severity.HIGH,
            message=(f"Source/target misalignment: the source is spoken by "
                     f"{src_speaker!r} (expected {expected!r}) but the "
                     f"target is spoken by {tgt_speaker!r}. The target "
                     f"appears to be the translation of a DIFFERENT line, "
                     f"so this is not a terminology fix — confirm the line "
                     f"mapping in the export."),
            evidence=target[:80])]

    # 2a. line structure (STY-08). The client rule requires `\r`/`\n`/`\`
    #     counts and positions to match the source; it was classified
    #     enforcement="llm" — a prompt suggestion — with no code
    #     comparing them anywhere.
    #
    #     Scope is deliberately NARROW: a loss of BARE newlines, with UE
    #     continuation markers (`\` + newline) excluded and additions
    #     never flagged. Three formulations were measured against the
    #     post-editor's own output, where any finding is false by
    #     definition:
    #
    #       formulation                     FP on human   B1   B2
    #       bare-\n loss (this one)                   3    4    5
    #       any break-character loss                 16   15   37
    #       rendered line-count drop                 16   15   38
    #
    #     The looser two detect far more, and are wrong far more: 16 of
    #     their findings land on text a professional shipped. They fire
    #     mostly where the source uses `\`+newline as a continuation
    #     marker and the editor legitimately reflows the prose, or where
    #     the editor ADDS breaks for readability — which no client rule
    #     forbids.
    #
    #     Consequence to state plainly: this check does NOT catch most of
    #     what batching does to line structure. Batched output tends to
    #     emit `\` where the source had `\`+newline, and per-sentence
    #     output emits `\n` — both differ from the editor, who preserves
    #     `\`+newline verbatim. Distinguishing those from a legitimate
    #     reflow needs the rendered widget, not the string, so it is left
    #     to T3 rather than guessed at here. A narrow check that is right
    #     beats a broad one that cries wolf on shipped text.
    for brk, label in (("\n", "\\n"), ("\r", "\\r")):
        hard_src = source.count(brk) - source.count("\\" + brk)
        hard_tgt = target.count(brk) - target.count("\\" + brk)
        if hard_src and hard_tgt < hard_src:
            findings.append(Finding(
                key=key, bug_type=BugType.MARKUP, severity=Severity.HIGH,
                message=f"Line structure lost [STY-08]: source has "
                        f"{hard_src} hard {label}, target has {hard_tgt}. "
                        f"Recipe and multi-line UI text depends on these.",
                evidence=target[:80]))

    # 2. placeholder / markup integrity (multiset equality)
    src_ph, tgt_ph = _extract_placeholders(source), _extract_placeholders(target)
    if src_ph != tgt_ph:
        missing = list((src_ph - tgt_ph).elements())
        # A placeholder present ONLY in the target is not a defect: game
        # source strings routinely lose theirs ("距离天亮还有    s"), and a
        # target that restores it ("Dawn in: {0}s") is more correct than
        # the source. Report only what the translation DROPPED or CHANGED.
        extra = list((tgt_ph - src_ph).elements()) if missing else []
        if missing:
            findings.append(Finding(
                key=key, bug_type=BugType.PLACEHOLDER, severity=Severity.HIGH,
                message=f"Placeholder/markup mismatch: missing "
                        f"{missing or '[]'}, extra {extra or '[]'}.",
                evidence=" ".join(missing + extra)[:120] or target[:60]))

    # 3. glossary compliance: locked term in source => locked rendering in
    #    target; cross-check the Translator's claimed term_decisions.
    # Longest match wins: a nested entry ("Spirit" inside "Spirit
    # Guardian") must not be enforced inside the span the longer term
    # already claims. See `applicable_terms`.
    for term, locked in applicable_terms(source, cfg.locked_terms).items():
        morphology = getattr(cfg.style_guide, "morphology", None)
        if not locked_in_target(locked, target, cfg.target_lang,
                                morphology=morphology,
                                variants=cfg.term_variants.get(term, ()),
                                forms=cfg.term_forms.get(term),
                                case=cfg.term_case.get(term, "context")):
            claimed = (term_decisions or {}).get(term)
            claim_note = f" (model claimed {claimed!r})" if claimed else ""
            if term in cfg.preferred:
                # One rule everywhere (#168): the brief tells translator and
                # reviewer the same — a preferred term is confirmed by a
                # person, not reported as a locked-term defect.
                findings.append(Finding(
                    key=key, bug_type=BugType.TERMINOLOGY,
                    severity=Severity.MEDIUM,
                    message=(f"Glossary term {term!r} is preferred as "
                             f"{locked!r} (not locked) — confirm the "
                             f"rendering{claim_note}."),
                    evidence=term))
                continue
            findings.append(Finding(
                key=key, bug_type=BugType.TERMINOLOGY, severity=Severity.HIGH,
                message=f"Locked term {term!r} must render as {locked!r}{claim_note}.",
                evidence=term))

    # 3b. forbidden renderings (#143): the client's glossary bans these,
    #     for one term when it is in the source, or everywhere.
    for term, text in cfg.forbidden:
        if term and not term_in_text(term, source):
            continue
        if term_in_text(text, target):
            findings.append(Finding(
                key=key, bug_type=BugType.TERMINOLOGY, severity=Severity.HIGH,
                message=(f"Uses {text!r}, which the client glossary forbids"
                         + (f" for {term!r}." if term else ".")),
                evidence=text))

    stripped_src = _strip_untranslatables(source, cfg)
    stripped_tgt = _strip_untranslatables(target, cfg)

    # 4. untranslated: target (normalized) identical to a non-trivial source.
    #    A source carrying none of its own script has nothing to translate
    #    — "Error", "Text Block" and other dev-English placeholders are
    #    CORRECT when echoed verbatim, so identity is only evidence of an
    #    untranslated string when the source is actually in source_lang.
    # Locale tags are looked up with a base-tag fallback: the table has
    # `zh` and `zh-tw`, while po_scan passes `zh-CN`. The exact-match
    # lookup missed, so `src_scripts_expected` came back EMPTY and
    # `source_has_own_script` defaulted to True — disabling this guard
    # for the one language pair the project actually runs. Result on
    # 1,233 rows: 6 false positives on strings that are identical
    # because they contain nothing to translate ("(0/3)", "Lv.1"),
    # all of which the post-editor accepted. Regional tags are the norm
    # (pt-BR, zh-Hans, en-GB), so normalise rather than add one row.
    src_scripts_expected = _scripts_for(cfg.source_lang)
    source_has_own_script = not src_scripts_expected or any(
        re.search(f"[{SCRIPT_RANGES[s]}]", stripped_src)
        for s in src_scripts_expected)
    if (_normalize(stripped_src)
            and source_has_own_script
            and _normalize(stripped_src) == _normalize(stripped_tgt)
            and len(_normalize(stripped_src)) >= 4
            and cfg.source_lang != cfg.target_lang):
        findings.append(Finding(
            key=key, bug_type=BugType.UNTRANSLATED, severity=Severity.HIGH,
            message="Target is identical to source (untranslated).",
            evidence=target[:80]))
        # An untranslated string CANNOT satisfy the glossary: the locked
        # rendering is absent precisely because nothing was translated.
        # Reporting both produced two HIGH rows for one defect, and the
        # terminology one is unactionable on its own — you cannot fix the
        # term without translating the string. Keep the cause, drop the
        # consequence.
        findings = [f for f in findings
                    if f.bug_type != BugType.TERMINOLOGY]

    # 5. source-script leakage (e.g. Han characters in a ru target)
    # Same base-tag fallback as check 4. With an exact-match lookup and
    # source_lang="zh-CN", `src_scripts` was EMPTY, so `src - tgt` was
    # empty and this HIGH-severity check never ran at all: Han
    # characters leaking into an English target went undetected for the
    # project's actual locale. A check that silently does not run is
    # indistinguishable from one that passes.
    src_scripts = _scripts_for(cfg.source_lang)
    tgt_scripts = _scripts_for(cfg.target_lang)
    for script in src_scripts - tgt_scripts:
        leaked = re.findall(f"[{SCRIPT_RANGES[script]}]+", stripped_tgt)
        leaked = [run for run in leaked
                  if not any(term_in_text(run, t)
                             for t in cfg.locked_terms.values())]
        if leaked:
            findings.append(Finding(
                key=key, bug_type=BugType.LEAKAGE, severity=Severity.HIGH,
                message=f"Source-script ({script}) characters leaked into "
                        f"{cfg.target_lang} target.",
                evidence=" ".join(leaked)[:80]))

    # 5b. hanja allowance for han-source → ko: single hanja words are
    #     legitimate; long runs / high ratios are leakage.
    if "han" in src_scripts and cfg.target_lang.lower().startswith("ko"):
        han_runs = re.findall(f"[{SCRIPT_RANGES['han']}]+", stripped_tgt)
        han_runs = [run for run in han_runs
                    if not any(term_in_text(run, t)
                               for t in cfg.locked_terms.values())]
        total_chars = len(re.sub(r"\s", "", stripped_tgt))
        han_chars = sum(len(run) for run in han_runs)
        if han_runs and (max(len(r) for r in han_runs) > cfg.ko_hanja_max_run
                         or (total_chars
                             and han_chars / total_chars > cfg.ko_hanja_ratio)):
            findings.append(Finding(
                key=key, bug_type=BugType.LEAKAGE, severity=Severity.HIGH,
                message=f"Han characters in ko target exceed the hanja "
                        f"allowance (runs {[len(r) for r in han_runs]}, "
                        f"ratio {han_chars / max(total_chars, 1):.0%}).",
                evidence=" ".join(han_runs)[:80]))

    # 6. hard UI length limit (from SourceString.max_len, when present).
    #    Measured in display columns: a budget authored against the source
    #    would be met by a target that renders far wider if counted naively.
    if max_len and display_width(target) > max_len:
        findings.append(Finding(
            key=key, bug_type=BugType.LENGTH, severity=Severity.HIGH,
            message=f"Target exceeds hard width limit "
                    f"({display_width(target)} > {max_len} columns).",
            evidence=target[:80]))

    # 6b. display-width expansion, scoped by string type. Catches UI
    #     overflow when no per-widget max_len exists — the normal case,
    #     since a .po carries no geometry.
    #
    #     Now LOW severity, and excluded from client bug reports by
    #     default (`width_ratio_advisory`). Measured on 174
    #     professionally adjudicated zh→en strings: this check produced
    #     3 true positives and 16 FALSE positives — 16 of the 22 total
    #     false positives, a fixed block no other layer clears. Turning
    #     it off costs 1 true positive and lifts precision from 62.7% to
    #     83.7%.
    #
    #     Worse than a low threshold: on this corpus width has no
    #     discriminative power at all. Strings the post-editor ACCEPTED
    #     are wider on average than those they rejected (UI 2.12x vs
    #     1.94x, System 2.03x vs 1.94x), so no re-tuning of the ceiling
    #     recovers precision. The budget was honestly derived — p95 of
    #     9,597 shipped en→zh pairs from two commercial titles — and its
    #     own comment flagged that those corpora ran the opposite
    #     direction. Expansion INTO English is normal, not suspicious.
    #
    #     Kept rather than deleted because it is real signal on projects
    #     that supply geometry; check 6 (hard max_len) is the reliable
    #     path and runs above.
    budget = cfg.width_budget.get(string_type or "") if string_type else None
    if budget and display_width(stripped_src) >= cfg.min_width_for_ratio:
        ratio = width_ratio(stripped_src, stripped_tgt)
        if ratio > budget:
            findings.append(Finding(
                key=key, bug_type=BugType.LENGTH,
                severity=(Severity.LOW if cfg.width_ratio_advisory
                          else Severity.MEDIUM),
                message=f"{string_type} target renders "
                        f"{display_width(stripped_tgt)} columns vs source "
                        f"{display_width(stripped_src)} ({ratio:.1f}x, "
                        f"budget {budget}x) — UI overflow RISK, unverified: "
                        f"no per-widget width is known for this string, and "
                        f"expansion into English is normal. Confirm in-game "
                        f"before filing.",
                evidence=target[:80]))

    # 7. length-ratio sanity (loose; expansion tuning comes from style
    #    packs). Only runs when a hard UI budget (max_len) exists: without
    #    one, ratio outliers are dominated by legitimate logographic
    #    compression ("REFLECTIONS" → "反射"), and a truncation warning
    #    with no limit to check against is unactionable noise.
    src_len = len(_normalize(stripped_src))
    if max_len is not None and src_len >= cfg.min_len_for_ratio:
        ratio = len(_normalize(stripped_tgt)) / max(src_len, 1)
        low, high = cfg.length_ratio_bounds
        if not (low <= ratio <= high):
            findings.append(Finding(
                key=key, bug_type=BugType.LENGTH, severity=Severity.MEDIUM,
                message=f"Suspicious length ratio {ratio:.2f} (bounds {low}-{high}).",
                evidence=target[:80]))

    # 8. style-guide rules tagged "mechanical" — punctuation width, CJK
    #    spacing, length caps and the like. The rules are DATA loaded from
    #    the project's style guide for this language pair; this gate only
    #    executes them, so it stays language-agnostic.
    if cfg.style_guide is not None:
        from .style_guide import check_mechanical
        severities = {"high": Severity.HIGH, "medium": Severity.MEDIUM,
                      "low": Severity.LOW}
        for violation in check_mechanical(cfg.style_guide, source, target,
                                          domain=domain):
            findings.append(Finding(
                key=key, bug_type=BugType.PUNCTUATION,
                severity=severities.get(violation.severity,
                                        Severity.MEDIUM),
                message=f"[{violation.rule_id}] {violation.message}",
                evidence=violation.evidence[:120] or target[:60]))

    return findings
