"""Client LQA rules: a person's request or correction becomes a check that
runs on every later LQA (#103, #125 PR 6).

Two kinds, written the same way:

- **check** — "flag UI strings over 20 characters": every string that
  matches gets a finding in its own category (`custom`), in the bug report
  under "Client rule".
- **suppress** — "this terminology finding is wrong: 金币 is fine as
  'coins'": findings that match are dropped, so a false positive a person
  has already rejected does not come back.

A rule is data, not code: conditions over a string (its source, target,
type, language, lengths) and, for a suppress rule, over the finding (its
type, message, evidence). All conditions must hold. The AI writes the
conditions from the person's words; nothing it writes is executed.

## The review (review.py)

1. **Proposal.** From a request in words, or from one finding and why it
   is wrong. The rule comes with sample matches from this job: strings it
   would flag, or findings it would drop, with counts per language.
2. **Correct.** The person marks samples that should not match and/or
   says what is wrong; marked samples are excluded by their source text
   at once, and the AI revises the rule for the words. New samples follow.
3. **Confirm**, for this job or for the client (every job of the tenant,
   `tenants/<id>/lqa_rules.json`), or **discard**. A confirmed rule can be
   turned off later.

Confirmed rules run in the LQA cascade: checks in tier 1 (they are
mechanical), suppressions on every tier's findings. Each report's ledger
counts what rules flagged and dropped.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, field_validator

from . import prompts
from .review import CONFIRMED, DISCARDED, PENDING, Review, ReviewError

FILENAME = "lqa_rules.json"
#: What a condition can look at. `finding_*` only in a suppress rule.
ROW_FIELDS = ("source", "target", "type", "locale", "source_length",
              "target_length")
FINDING_FIELDS = ("finding_type", "finding_message", "finding_evidence")
TEXT_OPS = ("eq", "ne", "in", "not_in", "contains", "not_contains",
            "matches", "not_matches")
NUMBER_OPS = ("gt", "ge", "lt", "le", "eq", "ne")
MAX_PATTERN = 200
MAX_CONDITIONS = 8
SAMPLES = 8
TYPES = ("dialogue", "ui", "map", "item_desc", "system", "marketing")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RuleError(ValueError):
    """A rule that cannot be written, revised or decided; says why."""


class Condition(BaseModel):
    field: str
    op: str
    value: Any

    @field_validator("field")
    @classmethod
    def _field(cls, v: str) -> str:
        if v not in ROW_FIELDS + FINDING_FIELDS:
            raise ValueError(f"unknown field {v!r}")
        return v

    def check(self) -> None:
        numeric = self.field.endswith("_length")
        ops = NUMBER_OPS if numeric else TEXT_OPS
        if self.op not in ops:
            raise RuleError(f"{self.field} cannot use {self.op!r} "
                            f"(one of {', '.join(ops)})")
        if numeric and not isinstance(self.value, (int, float)):
            raise RuleError(f"{self.field} compares with a number")
        if self.op in ("in", "not_in"):
            if not isinstance(self.value, list) or not all(
                    isinstance(v, str) for v in self.value):
                raise RuleError(f"{self.op} takes a list of texts")
        elif not numeric and not isinstance(self.value, str):
            raise RuleError(f"{self.field} {self.op} takes a text")
        if self.op in ("matches", "not_matches"):
            if len(self.value) > MAX_PATTERN:
                raise RuleError(f"pattern longer than {MAX_PATTERN}")
            try:
                re.compile(self.value)
            except re.error as err:
                raise RuleError(f"pattern {self.value!r}: {err}") from None


class RuleSpec(BaseModel):
    """What the AI writes (and a person can read)."""
    kind: Literal["check", "suppress"]
    name: str = Field(max_length=120)
    conditions: List[Condition] = Field(min_length=1)
    #: check: the finding's severity and message
    severity: Literal["high", "medium", "low"] = "medium"
    message: str = Field(default="", max_length=300)
    #: languages it applies to; empty = every language
    locales: List[str] = Field(default_factory=list)

    def check(self) -> None:
        if len(self.conditions) > MAX_CONDITIONS:
            raise RuleError(f"at most {MAX_CONDITIONS} conditions")
        for c in self.conditions:
            c.check()
            if self.kind == "check" and c.field in FINDING_FIELDS:
                raise RuleError("a check rule looks at strings, not "
                                "findings")
        if self.kind == "check" and not self.message.strip():
            raise RuleError("a check rule needs a message for its findings")


class Rule(RuleSpec):
    id: str
    request: str
    scope: Literal["job", "client"] = "job"
    active: bool = True
    by: Optional[str] = None
    at: str = Field(default_factory=_now)
    #: where a client rule was confirmed
    job_id: Optional[str] = None
    #: written without the AI (dry run): the person should check it
    written_by: str = "ai"
    review: Review = Field(default_factory=lambda: Review(kind="lqa_rule"))
    samples: Dict[str, Any] = Field(default_factory=dict)

    def spec(self) -> RuleSpec:
        return RuleSpec(**{k: getattr(self, k) for k in RuleSpec.model_fields})


# ------------------------------------------------------------ evaluating

def _row_value(field: str, row: dict, locale: str):
    if field == "source":
        return row.get("text") or ""
    if field == "target":
        return row.get("target") or ""
    if field == "type":
        return str(row.get("domain") or "")
    if field == "locale":
        return locale
    if field == "source_length":
        return len(row.get("text") or "")
    if field == "target_length":
        return len(row.get("target") or "")
    return None


def _finding_value(field: str, finding) -> str:
    get = (finding.get if isinstance(finding, dict)
           else lambda k: getattr(finding, k, None))
    if field == "finding_type":
        value = get("bug_type")
        return getattr(value, "value", value) or ""
    if field == "finding_message":
        return get("message") or ""
    return get("evidence") or ""


def _holds(c: Condition, value) -> bool:
    op, want = c.op, c.value
    if op == "eq":
        return value == want
    if op == "ne":
        return value != want
    if op in ("gt", "ge", "lt", "le"):
        return {"gt": value > want, "ge": value >= want,
                "lt": value < want, "le": value <= want}[op]
    if op == "in":
        return value in want
    if op == "not_in":
        return value not in want
    if op == "contains":
        return want in value
    if op == "not_contains":
        return want not in value
    found = re.search(want, value) is not None
    return found if op == "matches" else not found


def applies_to(rule: RuleSpec, locale: str) -> bool:
    return not rule.locales or locale in rule.locales


def row_matches(rule: RuleSpec, row: dict, locale: str) -> bool:
    if not applies_to(rule, locale):
        return False
    return all(_holds(c, _row_value(c.field, row, locale))
               for c in rule.conditions if c.field in ROW_FIELDS)


def finding_matches(rule: RuleSpec, row: dict, locale: str,
                    finding) -> bool:
    """A suppress rule against one finding of one string."""
    if not row_matches(rule, row, locale):
        return False
    return all(_holds(c, _finding_value(c.field, finding))
               for c in rule.conditions if c.field in FINDING_FIELDS)


def check_findings(rules: Iterable[RuleSpec], row: dict, locale: str):
    """The findings check rules raise on one string (tier 1)."""
    from .schemas import BugType, Finding, Severity
    out = []
    for rule in rules:
        if rule.kind == "check" and row_matches(rule, row, locale):
            out.append(Finding(
                key=row["uid"], bug_type=BugType.CUSTOM,
                severity=Severity(rule.severity), tier=1,
                message=f"{rule.message} (client rule: {rule.name})",
                evidence=(row.get("target") or "")[:80]))
    return out


def suppressed_by(rules: Iterable[RuleSpec], row: dict, locale: str,
                  finding) -> Optional[RuleSpec]:
    for rule in rules:
        if rule.kind == "suppress" and finding_matches(rule, row, locale,
                                                      finding):
            return rule
    return None


# --------------------------------------------------------------- storage

def _job_path(job) -> Path:
    return job.store.job_dir / FILENAME


def _client_path(job) -> Path:
    tenant = job.control.get("tenant_id") or "default"
    return job.store.root / "tenants" / tenant / FILENAME


def _load(path: Path) -> List[Rule]:
    if not path.exists():
        return []
    return [Rule(**r) for r in json.loads(path.read_text("utf-8"))]


def _save(path: Path, rules: List[Rule]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps([r.model_dump(mode="json") for r in rules],
                              ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(path)


def job_rules(job) -> List[Rule]:
    return _load(_job_path(job))


def client_rules(job) -> List[Rule]:
    return _load(_client_path(job))


def active(job, locale: Optional[str] = None) -> List[Rule]:
    """The rules the LQA runs: this job's confirmed ones and the client's,
    switched on, for `locale` when given."""
    out = [r for r in job_rules(job)
           if r.review.state == CONFIRMED and r.active and r.scope == "job"]
    out += [r for r in client_rules(job) if r.active]
    return [r for r in out if locale is None or applies_to(r, locale)]


def _get(job, rid: str) -> Tuple[List[Rule], Rule]:
    rules = job_rules(job)
    for r in rules:
        if r.id == rid:
            return rules, r
    raise RuleError(f"no rule {rid!r} on this job")


# --------------------------------------------------------------- samples

def _locales(job, rule: RuleSpec) -> List[str]:
    every = job._intake().target_locales
    return [loc for loc in every if applies_to(rule, loc)]


def _rows(job, locale: str) -> List[dict]:
    if not job.store.run_db_path(locale).exists():
        return []
    return [r for r in job._run_db(locale).all_segments()
            if (r.get("target") or "").strip()]


def samples(job, rule: RuleSpec, *, limit: int = SAMPLES) -> Dict[str, Any]:
    """What the rule would do on this job: strings it flags (check) or
    findings of the latest LQA reports it drops (suppress)."""
    counts: Dict[str, int] = {}
    shown: List[dict] = []
    for locale in _locales(job, rule):
        n = 0
        if rule.kind == "check":
            for row in _rows(job, locale):
                if row_matches(rule, row, locale):
                    n += 1
                    if len(shown) < limit:
                        shown.append(_sample(row, locale))
        else:
            report = (job._latest_lqa_report(locale)
                      if job.store.find_attempt(5, f"lqa_report.{locale}")
                      else None)
            db = job._run_db(locale) if report else None
            for item in (report.items if report else []):
                row = db.get(item.uid) or {"uid": item.uid,
                                           "text": item.source,
                                           "target": item.target}
                for vf in item.findings:
                    if finding_matches(rule, row, locale, vf.finding):
                        n += 1
                        if len(shown) < limit:
                            shown.append({
                                **_sample(row, locale),
                                "finding": {
                                    "bug_type": vf.finding.bug_type.value,
                                    "message": vf.finding.message}})
        counts[locale] = n
    return {"counts": counts, "total": sum(counts.values()),
            "items": shown, "at": _now()}


def _sample(row: dict, locale: str) -> dict:
    return {"uid": row["uid"], "locale": locale,
            "source": row.get("text") or "",
            "target": row.get("target") or "",
            "type": str(row.get("domain") or "")}


# ------------------------------------------------------------ the writer

#: The rule format the writer is told: kinds, fields and operators.
GUIDE = prompts.text("lqa_rules.guide", types=", ".join(TYPES),
                     max_pattern=MAX_PATTERN)


def _ai_spec(provider, *, task: str) -> RuleSpec:
    from .llm import complete_json
    system = prompts.text("lqa_rules.system") + " " + GUIDE
    spec = complete_json(provider, system, task, RuleSpec, temperature=0.0,
                         max_tokens=1200)
    spec.check()
    return spec


def _plain_spec(request: str) -> RuleSpec:
    """Without the AI (dry run): the common shapes, else a contains rule
    on the quoted text. Marked, so the person checks it."""
    conditions: List[Condition] = []
    m = re.search(r"(over|more than|longer than|>)\s*(\d+)\s*char", request,
                  re.I)
    if m:
        conditions.append(Condition(field="target_length", op="gt",
                                    value=int(m.group(2))))
    for t in TYPES:
        if re.search(rf"\b{t.replace('_', '[ _]')}\b", request, re.I):
            conditions.append(Condition(field="type", op="eq", value=t))
            break
    quoted = re.findall(r"[\"“'‘]([^\"”'’]+)[\"”'’]", request)
    if quoted:
        conditions.append(Condition(field="target", op="contains",
                                    value=quoted[0]))
    if not conditions:
        raise RuleError("could not read a rule from that without the AI; "
                        "say it like 'flag UI strings over 20 characters'")
    return RuleSpec(kind="check", name=request[:120], conditions=conditions,
                    message=request[:300])


def _new(job, spec: RuleSpec, *, request: str, by: Optional[str],
         written_by: str) -> Rule:
    rule = Rule(**spec.model_dump(), id=f"rule-{uuid.uuid4().hex[:8]}",
                request=request.strip()[:1000], by=by,
                written_by=written_by,
                review=Review(kind="lqa_rule", created_by=by))
    rule.samples = samples(job, rule)
    rules = job_rules(job)
    rules.append(rule)
    _save(_job_path(job), rules)
    return rule


def propose(job, request: str, *, by: Optional[str], provider=None,
            locale: Optional[str] = None) -> Rule:
    """A check (or suppress) rule from a request in words."""
    if not (request or "").strip():
        raise RuleError("say what to check")
    if provider is None:
        spec, written = _plain_spec(request), "plain"
    else:
        task = (f"Target languages of this job: "
                f"{', '.join(job._intake().target_locales)}"
                + (f" (the person is looking at {locale})" if locale else "")
                + f".\nThe reviewer asks: {request.strip()}")
        spec, written = _ai_spec(provider, task=task), "ai"
    return _new(job, spec, request=request, by=by, written_by=written)


def propose_from_finding(job, locale: str, uid: str, finding: dict,
                         reason: str, *, by: Optional[str],
                         provider=None) -> Rule:
    """A suppress rule from one finding a person says is wrong."""
    if not (reason or "").strip():
        raise RuleError("say why the finding is wrong")
    row = job._run_db(locale).get(uid)
    if row is None:
        raise RuleError(f"no string {uid} in {locale}")
    bug_type = str(finding.get("bug_type") or "")
    if provider is None:
        conditions = [Condition(field="finding_type", op="eq",
                                value=bug_type),
                      Condition(field="source", op="eq",
                                value=row["text"])]
        if finding.get("evidence"):
            conditions.append(Condition(field="finding_evidence", op="eq",
                                        value=str(finding["evidence"])))
        spec = RuleSpec(kind="suppress", name=f"not a {bug_type} issue: "
                        f"{row['text'][:60]}", conditions=conditions,
                        locales=[locale])
        written = "plain"
    else:
        task = (f"Language: {locale}.\nString: source {row['text']!r}, "
                f"target {row.get('target')!r}, type {row.get('domain')}.\n"
                f"LQA finding: type {bug_type}, message "
                f"{finding.get('message')!r}, evidence "
                f"{finding.get('evidence')!r}.\n"
                f"The reviewer says this finding is wrong because: "
                f"{reason.strip()}\nWrite a suppress rule.")
        spec, written = _ai_spec(provider, task=task), "ai"
        if spec.kind != "suppress":
            raise RuleError("the AI wrote a check, not a suppress rule; "
                            "try again with a clearer reason")
    return _new(job, spec, request=f"{bug_type} finding on {uid}: "
                f"{reason.strip()}", by=by, written_by=written)


def correct(job, rid: str, *, by: Optional[str], note: str = "",
            wrong: Iterable[str] = (), provider=None) -> Rule:
    """Revise a proposal: samples marked wrong (by uid) are excluded by
    their source text; the note goes to the AI."""
    rules, rule = _get(job, rid)
    wrong = [u for u in wrong if u]
    if not note.strip() and not wrong:
        raise RuleError("mark samples that should not match, or say what "
                        "is wrong")
    try:
        rule.review.correct(by=by, note=note,
                            change={"wrong": wrong} if wrong else None)
    except ReviewError as err:
        raise RuleError(str(err)) from None
    spec = rule.spec()
    if wrong:
        texts = sorted({s["source"] for s in rule.samples.get("items", [])
                        if s["uid"] in wrong})
        if texts:
            spec.conditions.append(Condition(field="source", op="not_in",
                                             value=texts))
    if note.strip() and provider is not None:
        task = ("Current rule:\n" + spec.model_dump_json() + "\n"
                "Its samples:\n" + json.dumps(rule.samples.get("items", []),
                                              ensure_ascii=False)[:4000]
                + f"\nThe reviewer says: {note.strip()}\n"
                  "Write the revised rule (keep the kind).")
        spec = _ai_spec(provider, task=task)
    spec.check()
    for key, value in spec.model_dump().items():
        setattr(rule, key, value if key != "conditions" else spec.conditions)
    rule.samples = samples(job, rule)
    _save(_job_path(job), rules)
    return rule


def confirm(job, rid: str, *, by: Optional[str],
            scope: str = "job") -> Rule:
    if scope not in ("job", "client"):
        raise RuleError("scope is 'job' or 'client'")
    rules, rule = _get(job, rid)
    try:
        rule.review.confirm(by=by)
    except ReviewError as err:
        raise RuleError(str(err)) from None
    rule.scope = scope
    if scope == "client":
        rule.job_id = job.job_id
        kept = [r for r in client_rules(job) if r.id != rule.id]
        _save(_client_path(job), kept + [rule])
    _save(_job_path(job), rules)
    return rule


def discard(job, rid: str, *, by: Optional[str]) -> Rule:
    rules, rule = _get(job, rid)
    try:
        rule.review.discard(by=by)
    except ReviewError as err:
        raise RuleError(str(err)) from None
    _save(_job_path(job), rules)
    return rule


def switch(job, rid: str, *, on: bool) -> Rule:
    """Turn a confirmed rule on or off (a client rule for every job)."""
    found = None
    # A client rule confirmed here is in both files; both change.
    for path in (_job_path(job), _client_path(job)):
        rules = _load(path)
        hit = next((r for r in rules if r.id == rid), None)
        if hit is None:
            continue
        if hit.review.state != CONFIRMED:
            raise RuleError("only a confirmed rule can be switched")
        hit.active = on
        _save(path, rules)
        found = hit
    if found is None:
        raise RuleError(f"no rule {rid!r}")
    return found


def overview(job) -> Dict[str, Any]:
    """This job's proposals and rules (a client rule confirmed here is
    listed with the client's), and the client's rules."""
    mine = job_rules(job)
    return {"rules": [r.model_dump(mode="json") for r in mine
                      if r.review.state != DISCARDED
                      and not (r.review.state == CONFIRMED
                               and r.scope == "client")],
            "client_rules": [r.model_dump(mode="json")
                             for r in client_rules(job)],
            "pending": sum(1 for r in mine if r.review.state == PENDING)}
