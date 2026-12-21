# Store Copy Sheet · <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** store-copy localization sheet · v1 · <draft | judged | delivered>
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** internal + client marketing

<!-- Stage 7 (release): per-platform store copy under per-platform
     character limits, market report steering which selling points lead.
     Column pattern: multi-candidate + back-translation + judge verdict. One sheet per content block
     (store page, Steam event, artwork captions…). -->

---

## Sheet columns (repeat the locale group per target locale)

| Section | Source | Char limit | <LOC> · Candidate A | <LOC> · A back-translation | <LOC> · Candidate B | <LOC> · B back-translation | <LOC> · Judge's pick | <LOC> · Judge's comment | <LOC> · Final |
|---------|--------|------------|---------------------|----------------------------|---------------------|----------------------------|----------------------|-------------------------|---------------|

Column rules:

- **Section** — platform section (short description, about, feature bullets,
  capsule text, screenshots captions…), one row per block.
- **Char limit** — the *platform* limit for that field (Steam / Google Play /
  Epic differ); the deterministic check gates on it, not the judge.
- **Candidate / back-translation** — independent candidates (different models or prompts) each
  with a back-translation so a non-speaker can compare.
- **Judge's pick / comment** — judge's pick + reasoning (judge never edits, only
  picks/merges); **Final** is the human-approved final that ships.

## Rules

- Deterministic code owns the character-limit check; no LLM-counted lengths.
- Selling-point order per market follows the Stage 0 market report.
- No fake reviews/astroturf content — key messages, community-post templates
  under the studio's own name, and press blurbs only.
- Delivered copy → `30-deliverables/YYYYMMDD-<label>/`; row in PROJECT.md.
