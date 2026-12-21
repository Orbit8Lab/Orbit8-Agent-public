# Resources needed from the dev team · <Game Title>

**Project:** P00N-<slug> · <Client>
**Doc:** resource checklist · v1 · draft
**Date:** YYYY-MM-DD (updated: YYYY-MM-DD)
**Owner:** <name> · **Audience:** dev team

<!-- Stage 0 INTAKE: once this list is complete, the project details can be
     filled in. Every file received goes into 10-received/. -->

---

## 1. Required (before work starts)

- [ ] **Strings to translate** (.po / .xlsx / .csv / .json; say which engine and how they were exported)
- [ ] **Basic game information**: genre and setting, size (hours of play), target languages, release date, platforms
- [ ] **Placeholder and rich-text tag rules** (which of `{0}`, `%s`, `<tag>…</>` must not change)
- [ ] **Existing glossary / earlier translations** (if any — the baseline for consistent terms)
- [ ] **Do-not-translate list (DNT)**: brand names, proper nouns, text kept in the original language

## 2. Strongly recommended

- [ ] **Style references**: world and story summary, character profiles (personality, way of speaking), reference titles
- [ ] **Screenshots or a playable build**: main UI screens, how dialogue appears in game (font size, line breaks, text box width)
- [ ] **String context**: what keys mean, resource paths, where each string is triggered
- [ ] **UI length limits**: which controls are sensitive to text length

## 3. Needed in later stages

- [ ] **A testable build** (before in-game LQA rounds start, including builds with earlier fixes)
- [ ] **Store page source copy** (Steam / Google Play / Epic, for the release stage)
- [ ] **Export rules for incremental updates** (version numbers, how changes are marked)

---

*The localization side checks what arrives and replies with anything
missing. The schedule starts once everything is in.*
