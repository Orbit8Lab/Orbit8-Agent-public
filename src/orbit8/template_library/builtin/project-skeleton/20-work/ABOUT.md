# 20-work

Working area. Nothing client-received (that is `10-received/`), nothing final
(that is `30-deliverables/` / `40-reference/`). `WORKLOG.md` indexes everything
in here, one line per folder.

Two kinds of folders, both named `YYYYMMDD-<slug>/` (date = start):

## 1. Job workspaces (localization engagements — the normal case)

A localization engagement is run by the Orbit8 agent. Its folder is a
**job workspace**: copy
`_job-template/`, fill `job.yaml`, and let the stage artifacts accumulate at
their canonical paths (`intake.json`, `strings.json`, `style_brief.json`,
`glossary/`, `runs/`, `tm/`, `lqa/`, `testing/`, `release/` — the full map is
in the template's `JOB.md`).

The controller derives the job's phase **from artifacts on disk** — so the
layout is a contract, not a suggestion: don't rename or relocate stage
artifacts, and record human gate approvals (G0–G5) in `job.yaml`, never just
in chat/email.

Lifecycle boundaries with the rest of the project:

- inputs: `10-received/<drop>/` (immutable)
- G5 delivery: sent files → `30-deliverables/YYYYMMDD-<label>/`;
  locked Localization Asset (T1 glossary + TM + style brief) → `40-reference/`
- an incremental delta = a new intake drop, re-entering INGEST in the **same**
  job workspace (INCREMENTAL phase) — not a new folder.

## 2. Freeform streams (everything else)

One-off work that isn't a pipeline engagement (market/competitive analysis,
tooling experiments, ad-hoc client asks): copy `_stream-template/`, fill
`STREAM.md` (inputs → outputs lineage), work inside the folder.

Rules of thumb:

- Work only on **copies** of received files — never edit under `10-received/`.
- If freeform work grows into a real engagement, promote it: start a job
  workspace and cite the stream as an input.
