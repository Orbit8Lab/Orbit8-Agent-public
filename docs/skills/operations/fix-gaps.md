---
name: fix-gaps
tools: [status, fix_gap, reclassify, rerun_lqa]
summary: fix only the strings a step missed
action: fix_gap
triggers: [lqa_stale, lqa_unreviewed, pe_skipped, untranslated]
---

# Gaps: what a step missed

The job facts list open gaps per language. Each one names a fix that touches **only** those strings.

| Gap | Meaning | `fix_gap` does |
|---|---|---|
| `unclassified` | Strings still on the fallback type | Re-classifies them with AI |
| `lqa_unreviewed` | LQA's AI never reviewed them (batch failed, or mechanical checks only) | LQA on just them |
| `lqa_stale` | Text changed after LQA reviewed it | LQA on just them |
| `untranslated` | No translation yet | Resumes translation |
| `pe_skipped` | Sent to post-editing but accepted at G3 unedited | Opens a PE session with just them |

Call `fix_gap` with `{"kind": ..., "locale": ...}`. The operator is shown the count and AI cost and confirms. Prefer this over a full re-run whenever the request is about what was missed.
