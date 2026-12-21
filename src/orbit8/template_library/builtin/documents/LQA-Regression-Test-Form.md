# LQA Bug-Fix Regression Form · <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** regression/fix-validation form · round <N> · build <build id> · <open | closed>
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** internal reviewers + client dev team

<!-- Final-round fix validation.
     Feedback principle: every deterministic or
     Verifier-confirmed MEDIUM/HIGH finding becomes a case in the per-game
     regression store — a bug found once is never shipped twice. Each
     validation round runs this form against the NEW build containing the
     previous round's fixes. -->

---

## Validation sheet(s) — one per locale (columns + Verdict)

| Bug # | Severity | Untranslated? | Category | Status | Comment | Location | Reported Buggy | Expected | Now in <build> | Verdict | Original <src> | <pivot> Translation | <src> Explanation |
|-------|----------|---------------|----------|--------|---------|----------|----------------|----------|----------------|---------|----------------|---------------------|--------------------|

Column rules:

- **Bug # / Severity / Category / Location** — carried over verbatim from the
  originating bug report (traceability to the round that found it).
- **Reported Buggy** — the target text as it was when the bug was filed.
- **Expected** — the fix we asked for (from the bug report's Expected column).
- **Now in <build>** — the actual string in the new build (rename per build/
  date, e.g. `Now in 20260520`).
- **Verdict** (dropdown): `Fixed | Not fixed | Regressed | New bug` —
  `Regressed` = previously-clean string broken by the fix; `New bug` spawns a
  fresh row in the next bug report, not an edit here.
- **Original <src> / <pivot> Translation / <src> Explanation** — source and
  pivot context columns so the dev team can judge without a reviewer.

## Companion: full localization diff report (what changed between drops)

Sheet `Summary`:

| File | <locale> Modified | <locale> Added | <locale> Removed | <…per locale> |
|------|-------------------|----------------|------------------|----------------|

One sheet per locale:

| File | Sheet | Id | Change Type | <src> | <pivot> | OLD | NEW |
|------|-------|-----|-------------|-------|---------|-----|-----|

## Rules

- Exit criterion per round (QA-plan pattern): 0 open CRITICAL/HIGH; every
  MEDIUM/LOW dispositioned (fixed or client-waived).
- Every `Fixed`-confirmed case stays in the regression store and is
  re-checked free in later LQA sweeps; `Not fixed`/`Regressed` rows carry
  into the next round's form.
- Regression cases seed Stage 6 in-game test cases (real defect history).
