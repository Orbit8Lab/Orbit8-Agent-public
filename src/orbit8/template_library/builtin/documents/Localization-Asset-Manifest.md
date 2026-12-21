# Localization Asset Manifest · <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** Localization Asset manifest · asset_version <N> · <draft | locked | delivered>
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** client dev team + internal

<!-- Stage 7 (G5 delivery). The Localization
     Asset is the reusable, compounding deliverable: glossary + TM + style
     brief + DNT + changelog. Locked copy lives in 40-reference/; the
     delivered copy in 30-deliverables/YYYYMMDD-<label>/. -->

---

## Lock metadata (mirrors the glossary JSON `metadata` block)

| Field | Value |
|-------|-------|
| game | |
| locales | |
| total_terms | |
| asset_version | |
| locked_at / locked_by | (G1 approval — must match `job.yaml`) |

## Package contents

| # | Item | File | Format | Version |
|---|------|------|--------|---------|
| 1 | T1 game glossary (locked) | `glossary_<game>_<locale>.json` | rich JSON (see `Glossary-Format.md`) | |
| 2 | Glossary review sheet (as locked) | `<game>_LocalizationAsset_review_lock.xlsx` | xlsx | |
| 3 | Translation memory export | `tm_<src>-<tgt>.sqlite` / `.tmx` | | |
| 4 | Style brief | `style_brief.json` / `.md` | | |
| 5 | DNT (do-not-translate) list | `dnt_<game>.yml` | | |
| 6 | Version changelog | `CHANGELOG.md` | per-version, incl. `glossary fix` audit entries | |

## Version changelog

| asset_version | Date | Change | Reason | By |
|---------------|------|--------|--------|-----|
| | | | | |

## Rules

- After G1 the glossary changes **only** through audited fixes
  (`(term, lang, old, new, reason)`); every change bumps `asset_version`.
- Run manifests record the `asset_version` they translated against — any
  output is traceable to the exact asset state.
- Incremental deltas reuse this asset; only new terms re-open G1.
- Stable T1 terms may be promoted to the cross-game T2/T3 libraries
  at engagement close.
