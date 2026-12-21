# Localization — issues to raise with the dev team · <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** dev team issue list · v1 · draft
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** dev team PM / tech lead

---

## Background: a standard localization export

<!-- Explain the standard workflow for their engine (UE / Unity / in-house)
     first, then compare it with what they have now. UE's three layers
     (source markup → Localization Dashboard → .po) can be swapped for the
     engine's own. Give a standard export example (.po or table columns). -->

### Standard export vs the current data

| Standard export | Current raw data |
|-----------------|------------------|
| Namespace + Key + SourceString | |
| Meaningful keys | |
| Resource path included | |

### Minimum needed if the export stays as it is

1. **Key** → a meaningful ID, not a hash
2. **Type** → UI / Item / Tutorial / Narrative
3. **Source text**
4. **Resource path** (optional, recommended)

## 1. Main problems

<!-- One subsection per problem: current state → example → problem (effect
     on translation or re-import) → what we need / recommend.
     Common ones from earlier projects:
     1.x Keys can't be traced (MD5 hashes)
     1.x Several text types in one table (UI phrases / sentences / rich
         text / bare numbers)
     1.x Duplicate text not removed (translating it as is wastes budget;
         give the duplicate share) -->

### 1.1 <problem title>

- Current state:
- Problem:
- What we need:

## 2. Recommendations for the build side

<!-- 2.x Confirm the standard workflow (checkboxes for candidate export
         methods)
     2.x Rich-text tag rules (which tags are translated, which are styling)
     2.x Placeholder / format parameter list ({0}, %s, {PlayerName})
     2.x Cleaning bare-number and symbol entries -->

## 3. Translation workload summary

| Measure | Value |
|---------|-------|
| Total entries | |
| To translate after removing duplicates | |
| Total words | |
| Suggested translation time | |

## 4. Questions for the dev team

1. <numbered questions they can answer one by one>

---

*Prepared by the localization side. Please have the dev team's PM or tech
lead confirm before we proceed.*
