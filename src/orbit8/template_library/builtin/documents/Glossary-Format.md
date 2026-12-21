# Glossary formats — <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** glossary format spec · v1 · <draft | locked>
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** internal + dev team (review sheet)

<!-- Glossary subsystem.
     Lifecycle: extract → review → LOCK (G1, human) → consolidate (canonical term) →
     pivot (EN anchor) → emit (per-locale RAG) → fix (audited).
     Three canonical shapes below — keep all three in sync. -->

---

## A. Rich JSON (source of truth — `glossary/glossary_<game>_<locale>.json`)

```json
{
  "metadata": {"game": "<game>", "locale": "<tgt>", "total_terms": 0,
               "locked_at": "", "locked_by": "", "asset_version": 1},
  "terms": {
    "<source term>": {
      "translation": "<locked target>",
      "type": "character | faction | item | skill | location | ui | lore",
      "confidence": "draft | reviewed | reviewed_locked",
      "en_anchor": "<English semantic pivot>",
      "frequency": 0,
      "unified_from": ["<merged variants — canonical-term decisions, audited>"],
      "distinct_from": ["<deliberately-separate near-terms>"],
      "sense_note": "<disambiguation guidance when polysemous, else null>",
      "audit": [{"date": "", "change": "", "reason": ""}]
    }
  }
}
```

`distinct_from` and `sense_note` are not optional decoration — they encode the
two failure modes flat glossaries can't (variants deliberately kept separate;
polysemous terms whose lock applies to one sense only).

## B. Review / lock sheet (`glossary/review.xlsx`, sheet `terms`)

Columns of the review/lock sheet — the dev team edits this at G1:

| Source term | Type | Count | Note | Keep | Dev reply | Canonical term | Translation (<locale>) | <…one per target locale> |
|---|---|---|---|---|---|---|---|---|

Rules: sorted by frequency desc; `keep` + `dev reply` are the dev team's cells;
`Canonical term` captures consolidation decisions (source column itself is never
altered); sheet state at G1 approval is archived with the asset.

## C. Emitted per-locale RAG sheet (`<game>_<src>-<tgt>_RAG.xlsx`, sheet `review`)

Deterministic emit for translation-time retrieval and client review:

| Key | Source | Translation | SourceLocation |
|-----|--------|-------------|----------------|
