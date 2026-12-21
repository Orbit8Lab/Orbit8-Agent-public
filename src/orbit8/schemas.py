"""Artifact contract — the normative Pydantic models for every stage output.

Ported from localization-pipeline `locpipe/schemas.py` (the V2 step contracts,
docs/agents/README.md) and extended with the Orbit8 envelope from the design
doc §3: every artifact carries schema_version, job_id, stage, attempt,
produced_by, and (for agent-produced artifacts) a model_fingerprint.

Rule carried over: schema mismatch is a step failure, never best-effort
parsing. The Controller validates on write and refuses to advance the stage
on a validation failure.
"""
from __future__ import annotations

import warnings as _warnings
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = 1


class Strict(BaseModel):
    """Base for LLM-facing schemas: unknown keys are errors, not noise."""
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- envelope

class Envelope(Strict):
    """Design §3: the artifact wrapper. `produced_by` is either
    "code:<module>@<version>" or "agent:<name>@<prompt_version>";
    `model_fingerprint` (model id + prompt hash) is set for agents only —
    it is what makes a disputed translation attributable six weeks later.
    """
    schema_version: int = SCHEMA_VERSION
    schema_name: str
    job_id: str
    stage: int
    attempt: int = 1
    produced_at: datetime
    produced_by: str
    model_fingerprint: Optional[str] = None
    payload: dict


# ---------------------------------------------------------------- ingestion

class SourceString(Strict):
    """One source record, normalized from any ingest adapter."""
    key: str
    text: str
    context: Optional[str] = None
    max_len: Optional[int] = None
    file_ref: Optional[str] = None


class UniqueString(Strict):
    """A deduplicated source string with a stable synthetic id (`u0000`, …).

    ``keys`` holds every real game key sharing this source text; fan-out back
    to game keys happens only at emission.

    ``group_id``/``seq`` carry the conversation this string belongs to and
    its position in it (grouping.py). They are what lets story batching
    keep an exchange whole instead of slicing it every N strings — a
    translator that sees a whole scene keeps register and pronouns
    consistent; one that sees five lines from three scenes cannot.
    """
    uid: str
    text: str
    keys: List[str]
    context: Optional[str] = None
    group_id: Optional[str] = None
    seq: Optional[int] = None


class SourceBatch(Strict):
    records: List[SourceString]


class IngestReport(Strict):
    """Wordcount is load-bearing: it drives quoting at G0 revisions and
    tester-hour allocation in Stage 6."""
    total_records: int
    unique_strings: int
    total_chars: int
    dedup_ratio: float
    per_file: Dict[str, int] = Field(default_factory=dict)
    # What conversation grouping achieved (grouping.group_stats). Empty on
    # jobs ingested before grouping existed — the field is additive.
    grouping: Dict[str, int] = Field(default_factory=dict)
    # Keys two source files used for different text; each was renamed
    # "<file>::<key>" so neither string was lost. Additive.
    key_clashes: List[str] = Field(default_factory=list)


# ------------------------------------------------------------------ intake

class IntakeBrief(Strict):
    """Stage 0: the job's constitution. Everything downstream reads from
    here instead of re-asking the operator."""
    game: str
    genre: List[str] = Field(default_factory=list)
    engine: str = "unknown"
    source_lang: str
    target_locales: List[str]
    reference_titles: List[str] = Field(default_factory=list)
    volume_estimate: Optional[int] = None
    deadline: Optional[str] = None
    platforms: List[str] = Field(default_factory=list)
    client_lang: Optional[str] = None
    tenant_id: str = "default"
    notes: Optional[str] = None


class MarketAssessment(Strict):
    locale: str
    demand: str = "unknown"        # strong | moderate | weak | unknown
    comparable_titles: List[str] = Field(default_factory=list)
    recommendation: str
    notes: Optional[str] = None


class MarketReport(Strict):
    """Market Analyst output — advisory input to locale selection at G0."""
    assessments: List[MarketAssessment]
    summary: str


# ----------------------------------------------------------------- domains

class Domain(str, Enum):
    DIALOGUE = "dialogue"
    UI = "ui"
    MAP = "map"
    ITEM_DESC = "item_desc"
    SYSTEM = "system"
    MARKETING = "marketing"


# Domains whose policy mandates human post-editing regardless of gate results.
MTPE_DOMAINS = {Domain.DIALOGUE, Domain.MARKETING}

# Narrative/persuasive prose (docs/skills/lqa-batch-split.md). These batch
# small and by conversation; everything else batches large and by
# similarity. Defined ONCE here because translate and LQA both split on
# it, and two copies would drift the moment a domain is added.
STORY_DOMAINS = {Domain.DIALOGUE, Domain.MARKETING}
STORY_DOMAIN_VALUES = {d.value for d in STORY_DOMAINS}


class DomainLabelItem(Strict):
    key: str
    domain: Domain
    confidence: float = 1.0        # rules-based v0 sets <1.0 on weak matches
    #: How it was decided: human | location | key_rule | llm | fallback
    #: (classify.py). None on labels written before #38.
    source: Optional[str] = None
    #: Why the label is not the plain answer of its source, e.g. "path
    #: rule folders → ui rejected for this project: …" on an AI
    #: label, or a doubt (#165). None when there is nothing to say.
    note: Optional[str] = None


class PathRuleSwitch(Strict):
    """A path (folder) rule that did not hold on this project, so every
    string it labelled was classified by the AI instead (#165)."""
    rule: str                       # "folders → ui"
    domain: Domain                  # what the folder rule said
    #: the folders it matched here, with their string counts
    folders: Dict[str, int] = Field(default_factory=dict)
    strings: int                    # how many strings it labelled
    share: float                    # of the project's strings
    misfit_share: float = 0.0       # of its strings: prose or too long
    reason: str
    examples: List[str] = Field(default_factory=list)


class DomainLabels(Strict):
    """Per-string domain labels — drive prompt emphasis, MTPE routing, and
    test-case generation. Safety property (design §8): a low-confidence
    label routes TO MTPE, never away from it."""
    items: List[DomainLabelItem]
    #: Path rules dropped for this project and why (#165); empty on
    #: labels written before it and when every rule held.
    switched_to_ai: List[PathRuleSwitch] = Field(default_factory=list)


# ------------------------------------------------------------------- style

with _warnings.catch_warnings():
    # "register" is the linguistics term (formality level) — pydantic warns
    # that it shadows a BaseModel attribute, which we accept knowingly.
    _warnings.filterwarnings("ignore", message='Field name "register"')

    class StyleBrief(Strict):
        genre: List[str] = Field(default_factory=list)
        tone: str = "neutral"
        register: str = "standard"
        audience: str = "general"
        do: List[str] = Field(default_factory=list)
        dont: List[str] = Field(default_factory=list)
        per_locale_notes: Dict[str, str] = Field(default_factory=dict)
        confidence: str = "medium"
        sample_size: int = 0


# ---------------------------------------------------------------- glossary

class TermBrief(Strict):
    """One glossary term as presented to the Translator/Critic."""
    term: str
    translation: str
    type: str = "other"
    tier: int = 1                  # 1 game · 2 genre · 3 standard UI
    # Only a LOCKED term is law. Mined/draft entries are the termbase's
    # current best guess: presenting them to the reviewer as mandatory
    # makes it report "locked term violated" for a preference nobody
    # ratified, which is how correct strings end up on a bug report.
    locked: bool = False
    # Declared part-of-speech forms and casing policy (see gate_checks).
    forms: Dict[str, str] = Field(default_factory=dict)
    #: context (any casing; the style guide decides) | exact ("force
    #: capitalization") | sanctioned (any casing but ALL CAPS)
    case: str = "context"
    #: operator-approved alternate renderings, each as good as the main one
    variants: List[str] = Field(default_factory=list)
    en_anchor: Optional[str] = None
    sense_note: Optional[str] = None
    distinct_from: List[str] = Field(default_factory=list)
    examples: List[str] = Field(default_factory=list)
    #: do not translate: the term stays exactly as written (#143)
    dnt: bool = False


class ForbiddenRendering(Strict):
    """A rendering the client's glossary forbids (#143): for one source
    term, or everywhere in the locale when `term` is None."""
    term: Optional[str] = None
    text: str
    note: Optional[str] = None


class GlossaryBrief(Strict):
    """The per-batch glossary slice: only terms matched in the batch source.
    Merged T1 > T2 > T3 view — T1 wins conflicts."""
    game: str
    locale: str
    asset_version: int = 1
    terms: List[TermBrief] = Field(default_factory=list)
    forbidden: List[ForbiddenRendering] = Field(default_factory=list)


class TermProposal(Strict):
    term: str
    type: str = "other"
    frequency: int = 0
    proposed: Dict[str, str] = Field(default_factory=dict)   # locale -> term
    context_sample: Optional[str] = None


class TermConflict(Strict):
    term: str
    issue: str                     # variant_cluster | polysemy | collision
    variants: List[str] = Field(default_factory=list)
    recommendation: str


class GlossaryDelta(Strict):
    """Terminologist extraction — staged for the review sheet; nothing enters
    the locked glossary without human gate G1."""
    new_terms: List[TermProposal] = Field(default_factory=list)
    conflicts: List[TermConflict] = Field(default_factory=list)
    #: How the candidates were found and judged (#143): mined, judged,
    #: kept, left out for room, unanswered.
    stats: Dict[str, int] = Field(default_factory=dict)


#: Genre-neutral term types (#143): the old list (role, faction, phase,
#: prop…) fitted one kind of game and missed skills, characters and quests.
TERM_TYPES = ("character", "place", "group", "item", "ability", "quest",
              "mechanic", "stat", "currency", "feature", "other")


class TermJudgement(Strict):
    """The terminologist's verdict on one mined candidate (by index)."""
    i: int
    keep: bool
    type: str = "other"
    proposed: Dict[str, str] = Field(default_factory=dict)  # locale -> term
    note: Optional[str] = None

    @field_validator("type", mode="before")
    @classmethod
    def _known_type(cls, value):
        text = str(value or "").strip().lower()
        return text if text in TERM_TYPES else "other"


class TermJudgements(Strict):
    terms: List[TermJudgement] = Field(default_factory=list)


class HealthIssue(Strict):
    check: str
    term: Optional[str] = None
    message: str
    proposal: Optional[Dict[str, str]] = None


class HealthReport(Strict):
    """Non-empty ``blockers`` ⇒ the Controller refuses to pass G1."""
    blockers: List[HealthIssue] = Field(default_factory=list)
    warnings: List[HealthIssue] = Field(default_factory=list)
    stats: Dict[str, float] = Field(default_factory=dict)


class AuditedFixRequest(Strict):
    """The ONLY write path toward a locked glossary (design §7): an agent
    files this request; a human re-opens G1. Repair has no other tool."""
    term: str
    current: str
    proposed: str
    reason: str
    requested_by: str


class SkillCounterExample(Strict):
    """One case where a fix matching this signature did NOT work — the
    negative track (PLAN §6.3). `g3_overturned` cases are the strongest:
    our gate accepted the candidate and a human overruled it."""
    uid: str
    locale: str
    reason: str                    # ratchet_rejected | g3_overturned
    attempt: int = 1
    badness_before: Optional[int] = None
    badness_after: Optional[int] = None
    human_text: Optional[str] = None


class SkillPromotionRequest(Strict):
    """A learned repair skill proposed for activation (PLAN §5.8).

    Filing this does NOT activate anything. A promoted skill is new latent
    capability that would make silent decisions on every future job, and
    that is the class of change this architecture routes through a human —
    the same way a locked glossary only changes via `AuditedFixRequest`.

    It carries both tracks on purpose. A reviewer shown only `accepted`
    and an agreement rate has nothing to judge but a win count, which
    invites a rubber-stamp; shown `counter_examples`, they can see the
    skill's proposed BOUNDARY and ask whether it is drawn in the right
    place — which is the one question a human answers better than the log.
    """
    signature: str
    tenant_id: str
    fix_ref: str
    # positive track
    accepted: int
    distinct_strings: int
    mean_badness_delta: float
    g3_reviewed: int
    g3_agreement: float
    utility_score: float
    # negative track — the applicability boundary (PLAN §6.3)
    rejected: int = 0
    counter_examples: List[SkillCounterExample] = Field(default_factory=list)
    # provenance: which attempts of which jobs voted for this
    observed_at: List[Dict[str, object]] = Field(default_factory=list)
    blockers: List[str] = Field(default_factory=list)
    requested_by: str = "code:skill-registry@1"


# ------------------------------------------------------------- translation

class TranslationItem(Strict):
    key: str
    target_text: str
    term_decisions: Dict[str, str] = Field(default_factory=dict)
    notes: Optional[str] = None


class BatchTranslation(Strict):
    """Output of both the Translator and the Repair agent."""
    items: List[TranslationItem]


# ----------------------------------------------------------------- review

class BugType(str, Enum):
    PLACEHOLDER = "placeholder"
    MARKUP = "markup"
    TERMINOLOGY = "terminology"
    UNTRANSLATED = "untranslated"
    LEAKAGE = "leakage"
    MISTRANSLATION = "mistranslation"
    OMISSION = "omission"
    GRAMMAR = "grammar"
    REGISTER = "register"
    LENGTH = "length"
    PUNCTUATION = "punctuation"
    COMPLIANCE = "compliance"
    CONSISTENCY = "consistency"
    REGRESSION = "regression"
    #: a client rule's check (lqa_rules.py, #103)
    CUSTOM = "custom"


class Severity(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Finding(Strict):
    key: str
    bug_type: BugType
    severity: Severity
    message: str
    evidence: str
    suggested_fix: Optional[str] = None
    # Which LQA tier produced this finding (1/2/3). Stamped by the cascade
    # NODES, never by the LLM — it is provenance, not judgment. None outside
    # the S5 cascade (e.g. the S4 translate-loop critic).
    tier: Optional[int] = None

    def identity(self) -> tuple:
        """Identity used for repeat-detection across repair iterations."""
        return (self.key, self.bug_type, self.evidence)


class Review(Strict):
    """Findings from the deterministic gate OR the LLM Critic — same schema
    on purpose; consumers must not care which produced it."""
    findings: List[Finding] = Field(default_factory=list)


# -------------------------------------------------------------------- MTPE

class MTPEReason(str, Enum):
    DOMAIN_POLICY = "domain_policy"    # story/marketing route by policy
    FAILURE = "failure"                # hit max_iterations without converging
    LOW_CONFIDENCE = "low_confidence"  # classifier failed expensive (§8)
    # #125: a person post-edited this string's old text; its source
    # changed in a new version, so a person checks the revision too
    SOURCE_CHANGED = "source_changed"
    # #142: an earlier translation from a TM file used at the post-edit
    # level: a draft a person confirms
    TM_POST_EDIT = "tm_post_edit"


class MTPEItem(Strict):
    """Tagged distinctly (design §4): a translator post-editing by policy
    needs different framing from one repairing a 4x-failed string."""
    uid: str
    source: str
    target: str
    domain: Domain
    reason: MTPEReason
    findings: List[Finding] = Field(default_factory=list)


class MTPEQueue(Strict):
    locale: str
    items: List[MTPEItem] = Field(default_factory=list)


# -------------------------------------------------------------------- lqa

class VerdictDecision(str, Enum):
    CONFIRM = "confirm"
    OVERTURN = "overturn"
    UNCERTAIN = "uncertain"


class Verdict(Strict):
    decision: VerdictDecision
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str
    suggested_target: Optional[str] = None


class VerifiedFinding(Strict):
    finding: Finding
    verdict: Optional[Verdict] = None


class LQAItem(Strict):
    uid: str
    game_keys: List[str]
    source: str
    target: str
    findings: List[VerifiedFinding]


class LQAReport(Strict):
    """Tier cascade output (design §5). T3 precision beats recall — studios
    abandon LQA tooling that cries wolf."""
    job_id: str
    locale: str
    checked: int
    flagged_strings: int
    findings_total: int
    confirmed: int
    overturned: int
    uncertain: int
    block_ship: bool
    by_severity: Dict[str, int] = Field(default_factory=dict)
    by_bug_type: Dict[str, int] = Field(default_factory=dict)
    items: List[LQAItem] = Field(default_factory=list)
    # T3 observability: raw/kept/dropped-by-reason counts, plus the full
    # per-finding audit (kept + dropped, with verdicts) for calibration.
    t3_stats: Dict[str, int] = Field(default_factory=dict)
    t3_audit: List[dict] = Field(default_factory=list)
    # T3 batches whose LLM call failed: those strings were NOT reviewed.
    # A coverage gap must be visible in the artifact — "no findings" and
    # "never looked" are different claims.
    t3_errors: List[dict] = Field(default_factory=list)
    # Per-tier in/out counts recorded by the cascade nodes themselves.
    # The numbers must telescope (accepted → t1 → t2 → t3); verify_cascade
    # (graphs/lqa.py) refuses the report when they don't — proof the four
    # steps ran in order, independent of any agent's claims.
    cascade_ledger: Dict[str, int] = Field(default_factory=dict)
    # Coverage, stated in the artifact (#38): `checked` of
    # `segments_total` translated strings, drawn from these run-DB
    # statuses. None on reports written before it was recorded.
    scope: Optional[List[str]] = None
    segments_total: Optional[int] = None


# ---------------------------------------------------------------- testing

#: Words a model writes in a test case's `domain` when it means the KIND of
#: check, mapped to the domain that check belongs to (issue #22: "UI
#: Overflow" in every case threw away an 80-case plan).
_TEST_DOMAIN_WORDS = (
    (Domain.UI, ("ui", "overflow", "truncat", "button", "menu", "hud", "font",
                 "layout", "label", "screen", "界面", "按钮", "溢出", "截断")),
    (Domain.DIALOGUE, ("dialog", "subtitle", "conversation", "npc", "story",
                       "cutscene", "voice", "对话", "剧情", "字幕")),
    (Domain.ITEM_DESC, ("item", "skill", "tooltip", "equipment", "inventory",
                        "description", "道具", "技能", "物品")),
    (Domain.MAP, ("map", "quest", "level", "location", "world", "地图", "任务")),
    (Domain.SYSTEM, ("system", "setting", "tutorial", "error", "notification",
                     "save", "option", "系统", "设置", "教程")),
    (Domain.MARKETING, ("marketing", "store", "promo", "trailer", "listing",
                        "商店", "宣传")),
)


def normalize_test_domain(value):
    """An exact domain passes through; a label that names a kind of check
    maps to the domain it belongs to; anything else is left for the enum
    to reject (so a truly unknown value still fails loudly)."""
    if not isinstance(value, str):
        return value
    text = value.strip().lower()
    if text in {d.value for d in Domain}:
        return text
    for domain, words in _TEST_DOMAIN_WORDS:
        if any(w in text for w in words):
            return domain.value
    return value


class TestCase(Strict):
    id: str
    domain: Domain
    title: str
    steps: List[str]
    expected: str
    keys: List[str] = Field(default_factory=list)

    _normalize_domain = field_validator("domain", mode="before")(
        classmethod(lambda cls, v: normalize_test_domain(v)))


class TestPlan(Strict):
    game: str
    target_lang: str
    tester_hours: float
    cases: List[TestCase]
    coverage_note: str = ""


class TestCaseBatch(Strict):
    """One call's share of a test plan (#139): the whole plan in one
    answer ran past the output limit, and the repair dropped fields to
    fit."""
    cases: List[TestCase]
    coverage_note: str = ""


# ---------------------------------------------------------------- release

class StoreCopy(Strict):
    platform: str
    short_description: str
    long_description: str
    char_limit_short: int
    char_limit_long: int
    within_limits: bool = True


class MarketingKit(Strict):
    """Studio-voice materials only — never fabricated player reviews or
    comments presented as organic (platforms ban astroturfing)."""
    game: str
    target_locale: str
    key_messages: List[str]
    store_copy: List[StoreCopy]
    social_posts: List[str] = Field(default_factory=list)
    press_blurb: str = ""


class DeliverablesManifest(Strict):
    job_id: str
    locales: List[str]
    files: Dict[str, str] = Field(default_factory=dict)   # logical name -> path
    glossary_asset_version: int = 1
    changelog: List[str] = Field(default_factory=list)


# ------------------------------------------------------------ translate run

class SegmentRef(Strict):
    """Stage-4 graph state holds IDs, never full text (design §4) — text
    lives in the run DB; checkpointing 40k strings per superstep would bury
    the checkpointer."""
    uid: str
    domain: Domain = Domain.UI
    # The conversation this segment belongs to and where it sits in it.
    # Carried on the ref (not looked up per batch) because batching reads
    # it for every pending segment and a per-uid query would be N round
    # trips to decide one batch layout.
    group_id: Optional[str] = None
    seq: Optional[int] = None


class SmokeResult(Strict):
    """What a pre-flight smoke run found, per locale.

    Deliberately NOT a job artifact. A smoke run is a question about the
    configuration, not a step in the lifecycle, so nothing it produces is
    allowed to satisfy a `derive()` check or consume pending segments.
    """
    locale: str
    kind: str                       # translate | lqa
    sampled: int                    # strings actually put through the model
    pending_total: int              # what the real batch would process
    ok: bool
    # The configuration a reviewer needs to eyeball BEFORE the batch. A
    # wrong-locale or empty-glossary run is cheap to spot here and
    # expensive to spot in 400 findings.
    source_lang: str = ""
    target_lang: str = ""
    glossary_terms: int = 0
    glossary_source: str = "none"
    style_brief: bool = False
    provider: str = ""
    model: str = ""
    # Evidence, not just counts: real source→target pairs to read.
    samples: List[Dict[str, str]] = Field(default_factory=list)
    findings: List[Dict[str, str]] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    error: Optional[str] = None
    tokens_spent: float = 0.0
    elapsed_s: float = 0.0

    def cost_projection(self) -> float:
        """Tokens the full batch would cost at the observed per-string rate.

        The number that decides whether to launch, so it is computed from
        THIS run's measurements rather than a stored estimate."""
        if not self.sampled or not self.tokens_spent:
            return 0.0
        return self.tokens_spent / self.sampled * self.pending_total


class TranslateRunSummary(Strict):
    """Artifact emitted when a Stage-4 graph run completes; the Controller
    derives PILOT/PRODUCTION completion from it."""
    job_id: str
    locale: str
    kind: str                       # pilot | production | flagged
    segments_total: int
    accepted: int
    prefilled: int
    reused: int
    escalated: int
    mtpe_policy: int
    tokens_spent: float = 0.0
    iterations_max: int = 0
    #: The strings a pilot translated, in order (empty for production, and
    #: for pilots run before this was recorded).
    sample: List[str] = Field(default_factory=list)
