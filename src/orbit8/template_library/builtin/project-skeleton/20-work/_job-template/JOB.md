# Job workspace — <name>

This folder is an **Orbit8 job workspace**: one engagement / one game / one
delivery cycle. The controller
derives the current stage **from the artifacts below**, so files must live at
their canonical paths, named as specified.

## Stage → artifact map (what lives where)

| Stage | Artifacts (workspace-relative) | Gate after |
|-------|-------------------------------|------------|
| 0 INTAKE | `intake.json` (IntakeBrief), `market_report.md` | **G0 scope** |
| 1 INGEST | `strings.json` (SourceString[]), `ingest_report.json` — from raw files in `../../10-received/<drop>/` | — |
| 2 CONTEXT | `style_brief.json`, per-string domain labels (run DB) | — |
| 3 ASSET | `glossary/` (layered T1>T2>T3), `glossary/review.xlsx`, `health_report.json` | **G1 asset lock** |
| 4 TRANSLATE | `runs/<run_id>/` (manifest.json, state.db, output JSONL), `tm/`, MTPE queue | **G2 pilot** |
| 5 LQA | `lqa/` — LQA report + client bug xlsx | **G3 flagged strings** |
| 6 TESTING | `testing/test_plan.xlsx`, bug list | **G4 test sign-off** |
| 7 RELEASE | `release/` — store copy, marketing kit, deliverables manifest | **G5 delivery** |

INCREMENTAL: a new client drop is received into `../../10-received/`, then re-enters INGEST against the locked asset; new terms
re-open G1 for the delta only.

## Boundaries with the project folders

- **Inputs** come from `../../10-received/` (immutable; cite the exact drop
  folder in `intake.json` / here).
- **At G5**, sent files are copied to `../../30-deliverables/YYYYMMDD-<label>/`;
  the locked Localization Asset (T1 glossary + TM + style brief) is copied to
  `../../40-reference/`.
- T2 (genre) and T3 (standard UI) glossary libraries are cross-game assets and
  are kept centrally, **not** in this project.

## Notes / log

- YYYY-MM-DD — <decisions, gate reviews, client feedback>
