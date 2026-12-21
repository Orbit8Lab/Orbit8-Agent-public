# In-Game Test Plan · <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** in-game test plan (`testing/test_plan.xlsx`) · round <N> · build <id>
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** human testers

<!-- Stage 6 (testing): generated from domain labels + string counts +
     placeholder inventory, sized to the tester hours allocated at intake.
     Filed bugs loop back to Stage 4 repair; regression-store cases seed
     test cases here. Gate after: G4 test sign-off. -->

---

## Test case sheet

| Test ID | Domain | Area / Screen | Test case | Locale | Build | Result | Bug # | Tester | Notes |
|---------|--------|---------------|-----------|--------|-------|--------|-------|--------|-------|

Column rules:

- **Domain** — `dialogue | ui | map | item_desc | system | marketing`
  (Stage 2 labels); each domain gets its own checklist block.
- **Test case** — concrete and per-domain, e.g.:
  - `ui`: overflow/truncation at each supported resolution; imperative
    phrasing on buttons; font rendering
  - `dialogue`: character voice in context; line breaks; pronoun consistency
    across a scene
  - `map`: label fit on zone names
  - `item_desc`: stats/placeholders rendered with live values
  - `system`: error/mail/notification triggers fire localized
- **Result** — `pass | fail | blocked | n/a` (dropdown); a `fail` REQUIRES a
  **Bug #** filed in the round's bug report.
- **Build** — the build under test; a new round on a new build = a new copy
  of this plan (rounds per the QA plan: full pass → regression+edge → final
  verification).

## Sizing summary (header block, from Stage 1/intake)

| Domain | Strings | Est. cases | Est. tester-hours | Allocated |
|--------|---------|------------|-------------------|-----------|

## Rules

- Plan size must fit the tester-hour budget from the intake — cut cases by
  domain risk (dialogue/marketing last to cut), and `log` what was dropped.
- Seed cases from the regression store (real defect history) before writing
  new ones.
- Exit for G4: all rounds executed, 0 open CRITICAL/HIGH, fails dispositioned.
