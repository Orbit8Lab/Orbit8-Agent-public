# LQA Bug Report (client xlsx deliverable)· <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** LQA bug report · round <LQA-YYYYMMDD> · <draft | delivered>
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** client dev team

<!-- Build with openpyxl: styled headers, severity color-coding, sorted by
     severity. -->

---

## Main sheet(s) — one per locale

| Bug # | Date Reported | Category - Summary | Description | Location/String ID | Source Text | Current Translation | Expected Result / Suggested Translation | Severity | Status | Dev Feedback | Assigned To | Last Updated | Orbit8 Comment |
|-------|---------------|--------------------|-------------|--------------------|-------------|---------------------|------------------------------------------|----------|--------|--------------|-------------|--------------|----------------|

Column rules:

- **Bug #** auto-increment · **Date Reported** = run date.
- **Category - Summary** mapped from internal `category`
  (e.g. `Localization - Mistranslation`).
- **Description** = verdict reasoning; keep the raw category token for
  downstream parsing. Written in the client team's language (`client_lang`);
  when reviewer reasoning is in another language, add a
  `Description (<lang>)` column right after (cache translations — rebuilds
  must not re-pay the API).
- **Expected Result / Suggested Translation** — **required for untranslated**.
- **Severity** `CRITICAL / HIGH / MEDIUM / LOW` (color-coded, sort key).
- **Status** defaults `New`; Status · Dev Feedback · Assigned To ·
  Last Updated are the dev team's columns.
- **Orbit8 Comment** — reviewer-side column; **preserve across rebuilds**.

## Companion sheets

- **How to** — bilingual (EN + client_lang) column-by-column instructions +
  dropdown legend.
- **SummaryStatus** — dashboard: per-locale pairs / flags / confirm rate /
  top bug types; per-chapter confirmed / overturned / escalated.

## Rules

- Round-trip safe: the dev team edits Status/Feedback and returns the same
  file; re-import must not clobber their columns or `Orbit8 Comment`.
- Every confirmed MEDIUM/HIGH finding also enters the per-game regression
  store (see `LQA-Regression-Test-Form.md`).
- Confirmed defects loop back to Stage 4 repair **with findings attached** —
  never blind retranslation.
