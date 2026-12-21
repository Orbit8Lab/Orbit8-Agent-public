# Style guide — zh-CN → en
version 1

Starter guide for Chinese→English game localization. Mechanical rules are enforced by the T1 gate; llm rules are cited by the T3 reviewer; advisory rules only steer the translator.

12 rules — 2 advisory, 6 llm, 4 mechanical

## Morphology (glossary compliance)

- strategy: `suffix` — suffixes ['s', 'es']
- capitalization is NOT part of term identity (see the style rules)
- irregular forms: child, die, dwarf, elf, foot, goose, knife, leaf, life, man, mouse, person, staff, thief, tooth, wolf, woman
- Alternate WORDINGS ("Source of Plague" for "Plague Source") are not morphology: record them as `variants` on the glossary entry so the decision is explicit and auditable.

| id | rule | applies to | enforcement | severity |
|---|---|---|---|---|
| `ZH-EN-01` | No CJK full-width punctuation in English targets. | all | mechanical | high |
| `ZH-EN-02` | No untranslated Han characters left in the target. | all | mechanical | high |
| `ZH-EN-03` | Sentence-final punctuation must match the source: if the source ends a sentence, so must the target. | all | mechanical | low |
| `ZH-EN-04` | No double spaces. | all | mechanical | low |
| `ZH-EN-10` | UI strings are imperative and terse — verb-first, no articles where they can be dropped. | ui | llm | medium |
| `ZH-EN-11` | Title Case for buttons, item names, skill names, place names and headings; sentence case for descriptions, dialogue, system messages and body text — a glossary term inside a sentence follows the sentence ("open the map"), unless the glossary marks it EXACT CAPITALIZATION. | all | llm | medium |
| `ZH-EN-12` | Dialogue keeps the speaker's register and personality; do not flatten colloquial Chinese into neutral English. | dialogue, marketing | llm | medium |
| `ZH-EN-13` | System and error messages are neutral and impersonal; state what happened and what to do, never blame the player. | system | llm | medium |
| `ZH-EN-14` | Chinese four-character idioms (成语) are rendered by MEANING, never literally. | all | llm | high |
| `ZH-EN-15` | Prefer the noun-compound form over an of-phrase when both are natural (Plague Source, not Source of Plague), unless the glossary rules otherwise. | all | llm | low |
| `ZH-EN-20` | Chinese omits subjects freely; restore the implied subject in English rather than writing fragments. | all | advisory | low |
| `ZH-EN-21` | Vary sentence length in narration; Chinese source often uses even, comma-linked clauses that read monotonously if mirrored. | dialogue, marketing | advisory | low |

## Notes and examples

**ZH-EN-01** — No CJK full-width punctuation in English targets.
  - why: A Chinese comma in an English string is the most common copy-paste artifact and looks broken in game.
  - ✓ Restore Health, then attack.
  - ✗ Restore Health，then attack。

**ZH-EN-03** — Sentence-final punctuation must match the source: if the source ends a sentence, so must the target.
  - why: UI labels without a period read as buttons; descriptions with one read as prose. Follow the source's intent.

**ZH-EN-10** — UI strings are imperative and terse — verb-first, no articles where they can be dropped.
  - ✓ Equip Weapon
  - ✗ You can equip the weapon here

**ZH-EN-12** — Dialogue keeps the speaker's register and personality; do not flatten colloquial Chinese into neutral English.
  - ✓ Tch — you'll pay for that.
  - ✗ The character says that he is angry.

**ZH-EN-13** — System and error messages are neutral and impersonal; state what happened and what to do, never blame the player.
  - ✓ Connection lost. Retrying…
  - ✗ You broke the connection!

**ZH-EN-14** — Chinese four-character idioms (成语) are rendered by MEANING, never literally.
  - why: Literal renderings of 成语 are the most visible machine-translation tell in EN builds.

**ZH-EN-15** — Prefer the noun-compound form over an of-phrase when both are natural (Plague Source, not Source of Plague), unless the glossary rules otherwise.
  - why: Keeps compound game terms scannable and consistent with sibling terms.

