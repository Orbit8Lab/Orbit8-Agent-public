---
name: reclassify
tools: [status, reclassify, relabel, fix_gap]
summary: re-run classification on this job's strings, or correct types by hand
action: reclassify
triggers: [classification, string type, string types, domain label, unclassified, source analysis, 分类, 归类, 类型]
---

# Re-classifying this job's strings

Every string has a **type** (dialogue, ui, map, item_desc, system, marketing), decided in the CONTEXT step from its engine path, its key name, or the AI. The type picks the translation style, which strings go to post-editing, and how LQA reviews them. A string no rule or AI call could place sits on the **fallback** ("unclassified", treated as ui).

## What to do

1. **Look first.** The job facts say how strings were typed (by AI, engine path, key name, unclassified, corrected by a person) and whether there is an `unclassified` gap.
   - A fact like "The path rule folders → ui (folders UI 739, Widget 17) was not used for its 756 strings: it alone decided 44% of the project" means CONTEXT stopped trusting those folders for this job and the AI typed those strings instead (a UI folder often holds item, skill and place names and lore, not only labels). When asked why strings were classified by the AI, quote that rule, its reason and its examples. Each such string's label has a note saying the path rule was not used; if the AI gave no label, the note says the folder's type was kept for review. A later version of the sources keeps the rule dropped.
2. **Pick the scope the operator asked for:**
   - "the unclassified ones" or "the ones it missed" → `reclassify` with `{"scope": "unclassified"}` (the default), or `fix_gap` with `{"kind": "unclassified"}`;
   - "all source text" → `reclassify` with `{"scope": "all"}`. People's corrections are kept unless the operator says to redo them too (`include_human: true`);
   - "the strings in file X" or "keys starting with DLG_" → `reclassify` with `{"scope": "filter", "filter": {...}}`.
3. **Call the action.** The system shows the operator the number of strings and AI calls and asks them to confirm; do not ask first yourself.
4. **After it starts,** say it is running and that progress shows on the job page.
5. **If LQA has already run,** new types change how strings should be reviewed: suggest `rerun_lqa` (or `fix_gap` for `lqa_unreviewed`) afterwards.

## Never

- Ask for source files. The job has its strings; `analyze` is for files outside the job.
- Claim the types changed before the background run has finished.

## By hand

"Set these to dialogue" → `relabel` with the type and a filter. This is a person's correction, which no later re-classification overrides.
