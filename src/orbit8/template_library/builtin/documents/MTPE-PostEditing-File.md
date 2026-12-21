# MTPE Post-Editing Queue · <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** MTPE queue · run <run_id> · <open | in-progress | closed>
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <editor name> · **Audience:** human post-editors

<!-- Stage 4 (translate): the MTPE queue is a first-class artifact = union of
     (a) strings unresolved after max repair iterations and
     (b) strings whose domain policy mandates human PE (dialogue, marketing
     by default; ui/system usually ship on machine+gate quality). -->

---

## Queue sheet (one row per string; one sheet per locale)

| Key | Domain | Source | MT/current target | Edited target | Glossary terms in play | Gate/Critic findings | Queue reason | Editor status | Editor comment |
|-----|--------|--------|-------------------|---------------|------------------------|----------------------|--------------|---------------|----------------|

Column notes:

- **MT/current target** — the engine's best candidate; **do not edit this
  column** (it is the immutable `mt_text` baseline; edit distance is computed
  against it).
- **Edited target** — the editor's cell; leave empty = accept as-is.
- **Glossary terms in play** — locked term → required rendering (+ sense_note
  when present); glossary is law, deviations need a comment.
- **Gate/Critic findings** — why the engine flagged it (bug_type · severity ·
  evidence span), from the LQA taxonomy.
- **Queue reason** — `unresolved_after_repair | domain_policy | manual_add`.
- **Editor status** — `pending | edited | approved | escalate` (dropdown).

## Rules

- Approved/edited strings write back to the TM as **human-confirmed** —
  they are never machine-retranslated in later runs.
- Placeholders/markup (`{0}`, `%s`, `<tag>…</>`) must survive editing —
  rows re-run the deterministic gate on import.
- `escalate` rows go to the G3 flagged-strings review with the findings
  attached, never silently dropped.

## Summary (footer sheet)

| Locale | Queued | domain_policy | unresolved | Edited | Accepted as-is | Escalated |
|--------|--------|---------------|------------|--------|----------------|-----------|
