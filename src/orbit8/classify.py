"""String classification — one authoritative label per string.

Classification is not cosmetic bookkeeping: it selects which style rules
apply, how strings are batched, and which review policy a string takes.
Before this module the label was re-derived in three places with three
different rules (context key-prefixes, external_lqa's LLM pass,
pe_form's location heuristic); now there is ONE decision, persisted with
its evidence.

Precedence (highest first) — the same shape as every other decision in
this system: a human ruling outranks a machine inference, and every
label records HOW it was decided.

  1. human      — an operator correction; never overwritten by a re-run
  2. location   — an engine folder says it (``/Game/Dialogue/…`` →
                  dialogue). UE msgctxt keys are opaque GUIDs, but the
                  ``#:`` comment is a structural signal. Whole folder
                  names only, checked against the text and the project
                  before it is trusted (#165, `check_path_rules`)
  3. key_rule   — a key naming convention (``DLG_``, ``SYS_``)
  4. llm        — semantic classification of the source text
  5. fallback   — UI at low confidence (below the MTPE threshold on
                  purpose: an unclassified string routes TO human review,
                  never away from it)
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .schemas import Domain

log = logging.getLogger(__name__)

#: Engine folder names → domain (#165). A rule matches a WHOLE folder of
#: the location, case-insensitively: the name, its plural, or the name
#: followed by "_", "-" or a digit (`Dialogue`, `Subtitles`, `Quest_01`).
#: Never a substring: `UIConfig`, `SkillData`, `LobbyWidget` or
#: `ObjectiveSystem` say nothing about the text, and the asset or file
#: name (`ST_UI_Item.ST_UI_Item`) is not a folder. When several folders
#: match, the deepest (most specific) one decides.
LOCATION_RULES: List[Tuple[str, Domain]] = [
    (r"dialog|dialogue|dlg|story|stories|quest|npc|conversation|subtitle",
     Domain.DIALOGUE),
    (r"item|weapon|armor|armour|equip|equipment|skill|ability|abilities"
     r"|buff|card", Domain.ITEM_DESC),
    (r"map|level|zone|area|region|location", Domain.MAP),
    (r"error|system|notif|notification|mail|log", Domain.SYSTEM),
    (r"store|shop|promo|marketing|steam|ad", Domain.MARKETING),
    (r"ui|widget|wdg|hud|menu|button|panel|popup", Domain.UI),
]
_FOLDER_RULES = [(re.compile(rf"(?:{names})s?(?:[_\-\d].*)?", re.I), domain)
                 for names, domain in LOCATION_RULES]

KEY_RULES: List[Tuple[str, Domain]] = [
    (r"^(DLG|DIALOG|STORY|CHAT|NPC)[_.]", Domain.DIALOGUE),
    (r"^(MAP|LOC|ZONE|AREA)[_.]", Domain.MAP),
    (r"^(ITEM|SKILL|WEAPON|DESC|CARD)[_.]", Domain.ITEM_DESC),
    (r"^(SYS|ERR|MAIL|NOTIF|MSG)[_.]", Domain.SYSTEM),
    (r"^(MKT|STORE|PROMO|AD)[_.]", Domain.MARKETING),
    (r"^(UI|BTN|MENU|HUD)[_.]", Domain.UI),
]

CONFIDENCE = {"human": 1.0, "location": 0.9, "key_rule": 0.85,
              "llm": 0.75, "fallback": 0.5}

# Below this, a string is treated as unclassified for style selection and
# routes to human review (design §8: uncertainty routes TO MTPE).
MIN_TRUSTED_CONFIDENCE = 0.7


@dataclass
class Label:
    key: str
    domain: Domain
    source: str                 # human | location | key_rule | llm | fallback
    confidence: float
    evidence: str = ""
    #: The engine folder whose rule decided (or was overruled), e.g.
    #: "UI". Not persisted; `evidence` says it in words.
    folder: str = field(default="", compare=False)

    @property
    def trusted(self) -> bool:
        return self.confidence >= MIN_TRUSTED_CONFIDENCE

    @property
    def note(self) -> Optional[str]:
        """What Source analysis should show beside the label: a path rule
        that was overruled (#165) or a doubt about the label."""
        if (self.folder and self.evidence != f"path folder {self.folder!r}"
                ) or "reads as" in self.evidence:
            return self.evidence
        return None

    def to_dict(self) -> dict:
        return {"key": self.key, "domain": self.domain.value,
                "source": self.source, "confidence": self.confidence,
                "evidence": self.evidence}

    @classmethod
    def from_dict(cls, raw: dict) -> "Label":
        return cls(key=raw["key"], domain=Domain(raw["domain"]),
                   source=raw.get("source", "llm"),
                   confidence=float(raw.get("confidence", 0.5)),
                   evidence=raw.get("evidence", ""))


#: Folders whose files mix kinds of text: a help, about, credits or tips
#: file holds page and section titles (ui), explanations (system) and
#: notes on game things (item_desc). No path rule decides these; the AI
#: does, and sees the path. #115 typed them all system by folder, and a
#: job of 66 such strings came back all system, headings included.
MIXED_PATHS = re.compile(
    r"/help|/tutorial|/tips?\b|/hints?\b|/faq|/readme|/about|/licen[cs]e"
    r"|/credits|/developers|/authors|/translators|/manual|/docs?\b")


#: Where a `#:` comment starts its next reference: after a gettext line
#: number (`menu.c:12 `, `Widget.cpp(674) `), or at a token that starts a
#: path (`/Game/…`, `../`, `C:\\`). Any other space belongs to the path
#: ("/Game/UI/Quest Log/ST_QL.ST_QL").
_REF_END = re.compile(r"(?::\d+|\(\d+\))$")
_REF_START = re.compile(r"[/\\]|\.\.?[/\\]|[A-Za-z]:[/\\]")


def _references(location: str) -> List[str]:
    refs: List[str] = []
    for token in location.split():
        if refs and not (_REF_END.search(refs[-1])
                         or _REF_START.match(token)):
            refs[-1] += " " + token
        else:
            refs.append(token)
    return refs


def _folders(location: str) -> List[str]:
    """The folder names of a location, outermost first. A `#:` comment
    may hold several references; the last part of each is the asset or
    file, not a folder."""
    out: List[str] = []
    for ref in _references(location):
        out.extend(part.strip() for part in re.split(r"[/\\]", ref)[:-1]
                   if part.strip())
    return out


def location_rule(location: str) -> Optional[Tuple[str, Domain]]:
    """(folder name, domain) of the deepest folder a rule matches."""
    if not location or MIXED_PATHS.search(
            location.replace("\\", "/").lower()):
        return None
    for folder in reversed(_folders(location)):
        for pattern, domain in _FOLDER_RULES:
            if pattern.fullmatch(folder):
                return folder, domain
    return None


def rule_name(domain: Domain) -> str:
    """The path rule of one type: every folder that says `domain`."""
    return f"folders → {domain.value}"


def classify_by_location(location: str) -> Optional[Tuple[Domain, str]]:
    hit = location_rule(location)
    if hit is None:
        return None
    return hit[1], f"path folder {hit[0]!r}"


def classify_by_key(key: str) -> Optional[Tuple[Domain, str]]:
    if not key:
        return None
    stripped = key.lstrip(",")
    for pattern, domain in KEY_RULES:
        if re.match(pattern, stripped, flags=re.I):
            return domain, f"key prefix {stripped.split('_')[0]!r}"
    return None


def classify_deterministic(key: str, location: str = "") -> Label:
    """Everything decidable without an LLM. Returns a fallback label
    (low confidence) when nothing structural matches — the caller can
    then send only those strings to the LLM pass."""
    hit = location_rule(location)
    if hit:
        return Label(key=key, domain=hit[1], source="location",
                     confidence=CONFIDENCE["location"],
                     evidence=f"path folder {hit[0]!r}", folder=hit[0])
    by_key = classify_by_key(key)
    if by_key:
        return Label(key=key, domain=by_key[0], source="key_rule",
                     confidence=CONFIDENCE["key_rule"], evidence=by_key[1])
    return Label(key=key, domain=Domain.UI, source="fallback",
                 confidence=CONFIDENCE["fallback"],
                 evidence="no structural signal")


# ------------------------------------------------- does the text fit?
#
# A label is doubted when the text does not fit its type: a sentence is
# never ui (#106 follow-up: help pages were labelled ui) nor a place name,
# and a heading is not a system message. These checks run on AI labels
# AND on folder-rule labels (#165), and they handle Chinese, Japanese and
# Korean: no spaces between words, sentence ends without a space after.

#: Latin text: prose is longer than this with two or more sentences.
PROSE_CHARS = 80
#: CJK text: prose is this many CJK characters with any clause or
#: sentence punctuation (，。！？；…：), or two or more sentences or lines
#: with at least CJK_MULTI_SENTENCE_CHARS characters in all.
CJK_PROSE_CHARS = 25
CJK_MULTI_SENTENCE_CHARS = 12
#: CJK heading: at most this many CJK characters, no sentence punctuation.
CJK_HEADING_CHARS = 12
#: A ui label or place name longer than this is "long for its type"
#: (CJK characters; Latin text uses LONG_LABEL_CHARS characters).
CJK_LONG_LABEL_CHARS = 20
LONG_LABEL_CHARS = 60

_SENTENCE_END = re.compile(r"[.!?。！？](?:\s|$)")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"
                  r"\uf900-\ufaff]")
#: Sentence ends in CJK text: CJK punctuation with no space after it, and
#: ASCII . ! ? (Korean writes "연결이 끊어졌습니다."); a "." only before a
#: space or the end, so "1.击杀全部Boss" and "v1.2" are not sentences.
_CJK_SENTENCE_END = re.compile(r"[。！？；…!?]|\.(?=\s|$)")
_CJK_CLAUSE = re.compile(r"[，,、。！？；…：!?]|\.(?=\s|$)")
_LINE_BREAK = re.compile(r"\\n|\n")
_SENTENCE_SPLIT = re.compile(r"[。！？；…!?]+|\.(?:\s|$)|\\n|\n")
#: Words that make a short CJK string a message, not a title: negation,
#: done/not yet, please, failure or success, a question or something about
#: to happen ("货币不足", "服务器配置值无效", "连接超时", "检测中",
#: "是否确定返回大厅", "召唤物达到上限").
_CJK_MESSAGE = re.compile(r"[不无未已请没勿将被了吗]|失败|成功|错误|异常|超时"
                          r"|过期|禁止|正在|缺少|停止|即将|达到|上限|可以"
                          r"|需要|是否|确认|确定|稍后|重试|中$")


def _cjk_count(text: str) -> int:
    return len(_CJK.findall(text))


def _sentence_count(text: str) -> int:
    return sum(1 for part in _SENTENCE_SPLIT.split(text)
               if len(part.strip()) >= 2)


def looks_like_prose(text: str) -> bool:
    """One or more full sentences, not a label."""
    text = text.strip()
    cjk = _cjk_count(text)
    if cjk >= 2:
        if cjk >= CJK_PROSE_CHARS and _CJK_CLAUSE.search(text):
            return True
        return cjk >= CJK_MULTI_SENTENCE_CHARS and _sentence_count(text) >= 2
    return (len(text) > PROSE_CHARS
            and len(_SENTENCE_END.findall(text)) >= 2)


def looks_like_heading(text: str) -> bool:
    """A title, not a sentence: a few words, no sentence end, not a
    lead-in ("Report it here:"). A short CJK string that says something
    happened or failed ("货币不足") is a message, not a heading."""
    text = text.strip()
    cjk = _cjk_count(text)
    if cjk >= 2:
        return (cjk <= CJK_HEADING_CHARS
                and not _CJK_SENTENCE_END.search(text)
                and "，" not in text and not _LINE_BREAK.search(text)
                and not text.endswith((":", "："))
                and "%" not in text and "{" not in text
                and not _CJK_MESSAGE.search(text))
    return (0 < len(text.split()) <= 5 and not _SENTENCE_END.search(text + " ")
            and not text.endswith(":") and "%" not in text)


#: A CJK string this long that ends a sentence (。！？) is a sentence;
#: Latin text needs SENTENCE_WORDS words and a sentence end.
CJK_SENTENCE_CHARS = 8
SENTENCE_WORDS = 6


def looks_like_sentence(text: str) -> bool:
    """At least one full sentence ("隐私政策内容缺失，请检查界面资产。"):
    the domain guide's "a sentence is never ui". Used on folder labels;
    a ui button with a full stop is rare, a message is not."""
    text = text.strip()
    if looks_like_prose(text):
        return True
    cjk = _cjk_count(text)
    if cjk >= 2:
        return (cjk >= CJK_SENTENCE_CHARS
                and bool(re.search(r"[。！？!?.]\s*$", text)))
    return (len(text.split()) >= SENTENCE_WORDS
            and bool(re.search(r"[.!?]$", text)))


def looks_long_for_label(text: str) -> bool:
    text = text.strip()
    cjk = _cjk_count(text)
    if cjk >= 2:
        return cjk > CJK_LONG_LABEL_CHARS or bool(_LINE_BREAK.search(text))
    return len(text) > LONG_LABEL_CHARS


#: Types whose strings are short names: labels and place names.
NAME_TYPES = (Domain.UI, Domain.MAP)


def doubt_reason(domain: Domain, text: str, *,
                 folder: bool = False) -> Optional[str]:
    """Why `text` does not read as `domain`, or None.

    For a folder-rule label (`folder=True`) one sentence is enough to
    doubt a ui label or place name, and headings are not checked: a
    system folder (Errors, Notifications) holds short messages without
    sentence ends, which no heading test tells apart from titles. The
    AI's labels keep the stricter prose test (it read the text) and the
    heading test."""
    if domain in NAME_TYPES and (looks_like_sentence(text) if folder
                                 else looks_like_prose(text)):
        return (f"labelled {domain.value} but reads as "
                f"{'a sentence' if folder else 'prose'}")
    if (not folder and domain == Domain.SYSTEM
            and looks_like_heading(text)):
        return "labelled system but reads as a heading"
    return None


def _misfit(domain: Domain, text: str) -> bool:
    """For the project-level check: a label or place name that reads as
    a sentence or is long for its type."""
    return domain in NAME_TYPES and (looks_like_sentence(text)
                                     or looks_long_for_label(text))


DOUBTED_CONFIDENCE = 0.6


# ------------------------------------- when a folder rule is not trusted
#
# #165: in one job path rules decided 85% of 1709 strings at trusted
# confidence and the AI never saw them; the `UI` folder alone held 43% of
# the project, much of it item, skill and place names in UI string tables
# and lore and wiki text. A folder says where a string is shown or
# stored, not always what it is. After the folder rules ran, each rule is
# checked on the strings it labelled; a rule that does not hold is
# rejected for this project, with a warning, and every string it labelled
# goes to the AI classifier (which still sees the path).

#: Only the ui and map folder rules are checked: those folders say where a
#: string is shown (a UI string table holds item, skill and place names
#: and lore), not what it is. A dialogue, subtitle, item or error folder
#: deciding most of a project is normal (a visual novel, an item table).
#: A rule is one type: `UI`, `UI_Common`, `Widgets`, `HUD` and `Menu`
#: all count for the ui rule, so splitting a UI tree does not hide it.
#: A rule is checked once it labelled at least this many strings.
MIN_RULE_STRINGS = 10
#: Rejected when at least this share of its strings read as sentences or
#: are long for a label or place name (short, one line, no sentences).
MAX_MISFIT_SHARE = 0.2
#: Rejected when it alone decided more than this share of the project:
#: one display folder rarely holds one kind of text, and a mistake that
#: big is worth the AI calls. Only on projects of MIN_PROJECT_STRINGS or
#: more.
MAX_RULE_SHARE = 0.4
MIN_PROJECT_STRINGS = 20
SWITCH_EXAMPLES = 3


class Labels(dict):
    """key → Label, plus `switched_to_ai`: the folder rules rejected for
    this project, each a dict {rule, domain, folders, strings, share,
    misfit_share, reason, examples} (#165)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.switched_to_ai: List[dict] = []


def _examples(misfits: List[Label], members: List[Label],
              texts: Dict[str, str]) -> List[str]:
    """The longest misfits first, then the longest other strings."""
    def longest(group):
        return sorted(group, key=lambda m: -len(texts.get(m.key, "")))
    rest = [m for m in members if m not in misfits]
    out: List[str] = []
    for m in longest(misfits) + longest(rest):
        text = " ".join(texts.get(m.key, "").replace("\\n", " ")
                        .split())[:120].strip()
        if text and text not in out:
            out.append(text)
        if len(out) == SWITCH_EXAMPLES:
            break
    return out


def _folder_counts(members: List[Label]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for m in members:
        counts[m.folder] = counts.get(m.folder, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def check_path_rules(labels: Dict[str, Label], texts: Dict[str, str], *,
                     others_total: int = 0,
                     others_by_rule: Optional[Dict[str, int]] = None,
                     rejected_before: Iterable[dict] = ()) -> List[dict]:
    """The folder rules that do not hold on this project, and why.

    `labels` may be part of a project (a new version's strings, #125):
    `others_total` is how many other strings the project has and
    `others_by_rule` how many of them each rule (by type) labelled, so the
    share is the project's. A rule in `rejected_before` (an earlier
    `switched_to_ai` entry) stays rejected for these strings too."""
    others_by_rule = others_by_rule or {}
    earlier = {entry["domain"]: entry for entry in rejected_before}
    total = len(labels) + others_total
    out = []
    for domain in NAME_TYPES:
        members = [lbl for lbl in labels.values()
                   if lbl.source == "location" and lbl.folder
                   and lbl.domain == domain]
        if not members:
            continue
        misfits = [m for m in members if _misfit(domain, texts.get(m.key, ""))]
        misfit_share = len(misfits) / len(members)
        in_project = len(members) + others_by_rule.get(domain.value, 0)
        share = in_project / total if total else 0.0
        reasons = []
        if domain.value in earlier:
            reasons.append("rejected earlier for this project: "
                           + earlier[domain.value]["reason"])
        if (len(members) >= MIN_RULE_STRINGS
                and misfit_share >= MAX_MISFIT_SHARE):
            reasons.append(
                f"{len(misfits)} of its {len(members)} strings "
                f"({misfit_share:.0%}) read as sentences or are long for "
                f"{domain.value}")
        if (in_project >= MIN_RULE_STRINGS and total >= MIN_PROJECT_STRINGS
                and share > MAX_RULE_SHARE):
            reasons.append(
                f"it alone decided {share:.0%} of the project "
                f"({in_project} of {total} strings)")
        if not reasons:
            continue
        out.append({
            "rule": rule_name(domain), "domain": domain.value,
            "folders": _folder_counts(members), "strings": len(members),
            "share": round(share, 3), "misfit_share": round(misfit_share, 3),
            "reason": "; ".join(reasons),
            "examples": _examples(misfits, members, texts)})
    return out


def merge_switches(old: Iterable[dict], new: Iterable[dict]) -> List[dict]:
    """An earlier version's dropped rules and this version's, one entry
    per rule: the first reason and examples are kept, the counts add up."""
    out: Dict[str, dict] = {}
    for entry in list(old) + list(new):
        entry = dict(entry)
        have = out.get(entry["rule"])
        if have is None:
            out[entry["rule"]] = entry
            continue
        have["strings"] += entry["strings"]
        folders = dict(have.get("folders") or {})
        for name, n in (entry.get("folders") or {}).items():
            folders[name] = folders.get(name, 0) + n
        have["folders"] = dict(sorted(folders.items(), key=lambda kv: -kv[1]))
        have["examples"] = (list(have.get("examples") or [])
                            + [e for e in entry.get("examples") or []
                               if e not in (have.get("examples") or [])]
                            )[:SWITCH_EXAMPLES]
    return list(out.values())


def describe_switch(entry: dict) -> str:
    """One sentence a person (or the chat agent) can read."""
    folders = ", ".join(f"{name} {n}" for name, n in
                        (entry.get("folders") or {}).items())
    return (f"The path rule {entry['rule']}"
            + (f" (folders {folders})" if folders else "")
            + f" was not used for its {entry['strings']} strings: "
            f"{entry['reason']}. They went to the AI classifier instead.")


#: Confidence of a folder's type kept when the AI gave no label for a
#: string sent to it from a path rule (AI down, or a dry run).
KEPT_FOLDER_CONFIDENCE = DOUBTED_CONFIDENCE


def classify_batch(entries: Iterable[Tuple[str, str, str]], *,
                   provider=None, batch_size: int = 40,
                   on_progress=None, rules: bool = True,
                   others_total: int = 0,
                   others_by_rule: Optional[Dict[str, int]] = None,
                   rejected_before: Iterable[dict] = ()) -> Labels:
    """Classify ``(key, source_text, location)`` triples. Deterministic
    signals win; only the leftovers cost an LLM call, and the AI sees each
    string's location too. ``rules=False`` sends everything to the AI (a
    person asked for these to be re-judged).

    A folder-rule label is checked against its text (#165): a sentence
    under a ui folder goes to the AI, and a rule that does not hold on the
    project is dropped for all its strings (see `check_path_rules`, which
    the `others_*` and `rejected_before` arguments are passed to). The
    result's `switched_to_ai` says which rules were dropped and why. A
    string sent to the AI from a path rule that gets no AI label keeps the
    folder's type below the trusted confidence: it goes to review, and is
    not counted as unclassified."""
    labels = Labels()
    texts: Dict[str, str] = {}
    locations: Dict[str, str] = {}
    for key, text, location in entries:
        labels[key] = (classify_deterministic(key, location) if rules else
                       Label(key=key, domain=Domain.UI, source="fallback",
                             confidence=CONFIDENCE["fallback"],
                             evidence="sent to the AI"))
        texts[key] = text
        locations[key] = location

    if rules:
        switched = check_path_rules(
            labels, texts, others_total=others_total,
            others_by_rule=others_by_rule, rejected_before=rejected_before)
        rejected = {entry["domain"]: entry for entry in switched}
        for entry in switched:
            log.warning("classify: %s", describe_switch(entry))
            if on_progress:
                on_progress("classify_switched", dict(entry))
        labels.switched_to_ai = switched
        for key, label in list(labels.items()):
            if label.source != "location":
                continue
            folder = f"path folder {label.folder!r}"
            if label.domain.value in rejected:
                why = (f"{folder}: path rule {rule_name(label.domain)} "
                       f"rejected for this project: "
                       f"{rejected[label.domain.value]['reason']}")
            else:
                doubt = doubt_reason(label.domain, texts[key], folder=True)
                if not doubt:
                    continue
                why = f"{folder} not used: {doubt}"
            labels[key] = Label(key=key, domain=label.domain,
                                source="fallback",
                                confidence=CONFIDENCE["fallback"],
                                evidence=why, folder=label.folder)

    needs_llm = [(key, texts[key], locations[key])
                 for key, label in labels.items()
                 if label.source == "fallback" and texts[key].strip()]
    if provider is not None and needs_llm:
        _ask_the_ai(labels, needs_llm, texts, provider, batch_size,
                    on_progress)

    # #165: a string a path rule sent to the AI that got no AI label keeps
    # the folder's type, for review. It is not "unclassified": the CONTEXT
    # stop for too many unclassified strings must not fire where it would
    # not have before the switch.
    kept = 0
    for key, label in list(labels.items()):
        if label.source == "fallback" and label.folder:
            labels[key] = Label(
                key=key, domain=label.domain, source="location",
                confidence=KEPT_FOLDER_CONFIDENCE,
                evidence=f"{label.evidence}; no AI label, so the folder's "
                         f"type is kept for review",
                folder=label.folder)
            kept += 1
    if kept and provider is not None:
        log.warning("classify: the AI gave no label for %d string(s) a "
                    "path rule sent to it; they keep the folder's type at "
                    "confidence %.1f and go to review", kept,
                    KEPT_FOLDER_CONFIDENCE)
    return labels


def _ask_the_ai(labels: Labels, needs_llm, texts, provider, batch_size,
                on_progress) -> None:
    from . import agents
    from .progress import current
    live = current()
    live.activity("Classifying string types",
                  total=-(-len(needs_llm) // batch_size))
    for start in range(0, len(needs_llm), batch_size):
        chunk = needs_llm[start:start + batch_size]
        items, failed, last_error = _classify_resilient(
            agents.classify_domains, provider, chunk)
        live.tick(failed=bool(failed))
        if failed and on_progress:
            on_progress("classify_failed",
                        {"size": len(failed), "error": last_error[:150]})
        for item in items:
            if item.key in labels:
                previous = labels[item.key]
                doubt = doubt_reason(item.domain, texts.get(item.key, ""))
                evidence = (f"{doubt}: check it" if doubt
                            else "semantic classification")
                if previous.folder:
                    evidence += f" ({previous.evidence})"
                labels[item.key] = Label(
                    key=item.key, domain=item.domain, source="llm",
                    confidence=(DOUBTED_CONFIDENCE if doubt else
                                min(CONFIDENCE["llm"], item.confidence)),
                    evidence=evidence, folder=previous.folder)
        if on_progress:
            on_progress("classify", {"size": len(chunk)})


#: Smallest batch worth splitting further (#91).
MIN_SPLIT_BATCH = 5


def _classify_resilient(classify, provider, chunk):
    """Classify a batch; on failure retry once, then split it in half and
    classify each half the same way, down to MIN_SPLIT_BATCH (#91).

    One malformed answer or a timeout used to cost a whole batch of 40,
    which then sat on the fallback label: one live job lost 80 strings
    that way. Returns (label items, the (key, text) pairs that still
    failed, the last error)."""
    last_error = ""
    for _attempt in range(2):
        try:
            result, _fp = classify(provider, chunk)
            return list(result.items), [], ""
        except Exception as err:          # retried, then split below
            last_error = f"{type(err).__name__}: {err}"
    if len(chunk) <= MIN_SPLIT_BATCH:
        return [], list(chunk), last_error
    half = len(chunk) // 2
    left = _classify_resilient(classify, provider, chunk[:half])
    right = _classify_resilient(classify, provider, chunk[half:])
    return (left[0] + right[0], left[1] + right[1],
            right[2] or left[2] or last_error)


# ------------------------------------------------------------- persistence

class LabelStore:
    """Labels live beside the corpus as a project asset, not inside a run
    folder: they are reused by translation, LQA and reporting, and human
    corrections must survive every re-run."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.labels: Dict[str, Label] = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.labels = {k: Label.from_dict(v)
                           for k, v in raw.get("labels", {}).items()}

    def merge(self, fresh: Dict[str, Label]) -> Dict[str, int]:
        """Add newly classified strings. A stored HUMAN label always wins
        — re-running the classifier must never silently undo a
        correction."""
        counts = {"added": 0, "updated": 0, "human_kept": 0}
        for key, label in fresh.items():
            existing = self.labels.get(key)
            if existing is None:
                self.labels[key] = label
                counts["added"] += 1
            elif existing.source == "human":
                counts["human_kept"] += 1
            elif (label.confidence > existing.confidence
                  or label.source != existing.source):
                self.labels[key] = label
                counts["updated"] += 1
        return counts

    def correct(self, key: str, domain: Domain, *, by: str = "operator",
                note: str = "") -> Label:
        label = Label(key=key, domain=domain, source="human",
                      confidence=CONFIDENCE["human"],
                      evidence=f"{by}{': ' + note if note else ''}")
        self.labels[key] = label
        return label

    def domain_of(self, key: str) -> Optional[Domain]:
        label = self.labels.get(key)
        return label.domain if label and label.trusted else None

    def counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for label in self.labels.values():
            out[label.domain.value] = out.get(label.domain.value, 0) + 1
        return out

    def by_source(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for label in self.labels.values():
            out[label.source] = out.get(label.source, 0) + 1
        return out

    def untrusted(self) -> List[Label]:
        return [lbl for lbl in self.labels.values() if not lbl.trusted]

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(
            {"metadata": {"total": len(self.labels),
                          "by_domain": self.counts(),
                          "by_source": self.by_source(),
                          "untrusted": len(self.untrusted())},
             "labels": {k: v.to_dict()
                        for k, v in sorted(self.labels.items())}},
            ensure_ascii=False, indent=1), encoding="utf-8")
        return self.path
