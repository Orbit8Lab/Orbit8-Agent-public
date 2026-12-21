---
name: rerun-lqa
tools: [status, rerun_lqa, fix_gap, lqa_report, read_artifact]
summary: run LQA again on this job's translations, or on just what it missed
action: rerun_lqa
triggers: [bug report, 审校, 质检]
---

# Running LQA again

LQA checks translations mechanically, for consistency, and with an AI review plus a verifier. It runs once after translation, and again **by itself** after post-editing is written back. "Run LQA again" is for anything else.

## Choosing the call

- **One language, a scope:**
  - `post-edited` (what people changed, the default);
  - `pe` (everything sent to post-editing);
  - `all`.

  → `rerun_lqa` with `{"locale": ..., "scope": ...}`. Add `"reclassify": true` when the job facts show many unclassified strings.
- **Only what LQA missed:** the job facts list `lqa_unreviewed` (the AI batch failed, so only mechanical checks ran) or `lqa_stale` (changed since review) → `fix_gap` with that kind and locale. This touches only those strings and is much cheaper than a full re-run.

## After

The run writes a new LQA attempt and a client bug report (xlsx and summary under Files). It never changes approvals or string statuses. Report the coverage ("checked N of M, AI-reviewed K") and the findings by severity when it finishes.
