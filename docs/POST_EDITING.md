# Post-editing workbench — design (v1)

Status: **agreed decisions**, implementation staged across the PRs below.
Epic: Orbit8Lab/orbit8-web#11 · this doc: Localization-Agent#30.

## 1. What it is, and what it is not

A web page where post-editors open a job's machine-translated strings and
post-edit them one segment at a time, with glossary, translation-memory
and AI help. Finished work is **approved** by a person, then flows back
into the job.

It is **not part of the agent**. The agent (controller, orchestrator, chat)
decides what happens next to a job; the workbench is a human editing tool:
deterministic, fast, multi-user, and auditable. It shares the backend
(same FastAPI app on Fly, same auth, same job lookup) and talks to the
pipeline only through **data**: it reads a job's segments when a session
starts and, once a session is approved, writes the results back.

## 2. Decisions

| # | Question | Decision |
|---|---|---|
| D1 | Where does post-edited text live? | A **separate PE store**. Drafts never touch pipeline state; the agent never sees half-edited text. Approved work is written back to the job (stage 6). |
| D2 | Storage | **SQLite, one shared database** for all jobs: `<project>/pe/pe.db` (on Fly: `/data/pe/pe.db`; override with `ORBIT8_PE_DB`). Same technology as the rest of the system, no new infrastructure. One database (not one per job) so training data is one query across jobs. All access goes through `orbit8.pe.store`, so moving to Postgres later is contained. |
| D3 | Why SQLite is enough | One Fly machine, one uvicorn worker, so one process owns the file. WAL mode + `busy_timeout`, short write transactions (`BEGIN IMMEDIATE`). Comfortable for tens of editors saving every few seconds. Revisit (Postgres) if we ever run several machines. |
| D4 | Training use | Every edit is kept **append-only** with enough context to train on (§4). Use is gated per tenant: `tenant_settings.allow_training` (default **off**); exports read only approved sessions of allowed tenants. |
| D5 | xlsx PE forms | Post-editors get platform accounts, so the **web page is the main path**. Existing xlsx forms are left as they are; no new xlsx import/export unless asked. |
| D6 | Is post-editing required? | **Optional per job** in v1. Making it a required step per job belongs to "choose gates at ingest" (#40). |
| D7 | Approval | A session is **submitted** by an editor and **approved** (or sent back) by someone signed in. Only approved sessions are written back to the job and count as training data. v1: anyone signed in may approve; roles come with #37. |
| D8 | G3 | The G3 panel shows PE status and warns about sessions that are not approved. It does not block G3. |
| D10 | What can be post-edited | **Sentences** (the job's translated strings) and **glossary terms**, as two session kinds sharing one editor. Any number of sessions may run side by side on one language, of either kind (two vendors, a second pass). Each keeps its own snapshot, and write-back (D18) skips a string or term the job changed after that snapshot, so of two sessions editing one string the first approved wins and the other's edit is reported as skipped; a term two sessions both *added* keeps the first translation. |
| D11 | Language pair | The session form asks for **source and target**. The source is the job's own source language, or a **pivot**: another target language of the job that editors read better. Its translations are shown as the source and the original is kept beside them (`original_source`). A string the pivot has no translation for keeps its original source. |
| D12 | Glossary after G1 | Glossary terms can be post-edited **at any time**. Write-back (stage 6): before G1 an approved glossary session updates the staged glossary; after G1 it writes a **new frozen version** (`glossary.v<N+1>.<locale>.json`, never editing the old one) and opens a **sentence review session** for every string whose source contains a changed term, because those translations may now be wrong. |
| D13 | Editing a glossary | In a glossary session editors can **add a term** (e.g. "Iron Lantern" split from "Lantern"), **remove a term** (`removed` — distinct from `rejected`, which means "cannot fix"), and **settle a conflict**: `same_term`, `separate_term` or `not_a_term`, required before a conflicted term can be confirmed. Any segment (sentences too) can carry a **note**; notes and resolutions are kept in the revision trail. Conflicted terms are listed first, and `has_findings` filters to them. Stage 6 applies added / removed / changed terms. |
| D14 | Glossary reference + QA (stage 3) | Reuse, never re-implement: terms a segment is subject to = `Glossary.brief_for` (longest match, as the pipeline's prompts); checks = `gate_checks.run_gate` (LQA Tier 1). Pivot sessions match and check against the original source. Glossary sessions skip the term check (the session *is* the glossary). QA runs on every save and is stored with the segment and the revision; confirming with a HIGH finding needs a note saying why it is fine. |
| D15 | TM suggestions (stage 4) | Two read-only sources: the job TM (`assets/tm.db`; G3 `human` pairs and accepted `machine` pairs) and sentences already **confirmed** in this job's PE sessions for the language (`pe` — before stage 6 writes them to the TM, so a fix made two rows up is offered at once). Word-based fuzzy score (CJK: one character per word): 100 only for identical text, ≥ 70 shown, top 5. Rank: score, then pe > human > machine, newest post-edit first; the machine pair that *is* the segment's MT and repeated translations are hidden. Inserting a match saves with origin `tm` and `origin_detail` {score, tm_origin}; editing it afterwards saves as `human` with the match kept in `origin_detail`. Pivot sessions match on the original source. No tenant/cross-job TM layer exists yet. |
| D16 | Similar strings together | Sentence sessions are listed **similar strings together** by default (`order=family`; `order=file` = job order). Families are `templates.build_families` over the original source — the grouping LQA batches by and, from this change, machine translation batches non-story text by — so `+10 HP` / `+20 HP`, `Save {0} items` / `Save {1} items`, `Open the door.` / `Open the Door!` are adjacent. A family sits where its first member appears. Grouping is display order only: each segment keeps its uid, keys and `seq`, and an edit changes that one string. Strings differing by a word are not a family (the TM panel covers them). Identical strings were already one segment (dedup at ingest); `keys` lists every place it is used. Schema v5 adds `family`, `family_size`, `family_seq`; older sessions list in file order. |
| D17 | AI suggestions (stage 5) | `POST /pe/segments/{id}/suggest` only — called by an editor's click, never by page load (`assist` reports the budget but calls no model; tested). A plain completion (`pe/ai.py`, provider `ORBIT8_PE_AI_PROVIDER`/`_MODEL`, else the agent's) returns ≤ 3 distinct translations with a one-line note. Prompt: source (+ pivot), MT, current target, the segment's glossary terms rendered exactly as the translator's prompt (`render_brief`), style brief, ±2 neighbouring strings with their current targets, top TM matches, current QA, and the editor's request. Each suggestion is QA-checked with the Tier-1 gate (`ok` = no HIGH); none is applied. Budget: tokens per session (`ORBIT8_PE_AI_SESSION_TOKENS`, 200k) and per user per 24 h (`ORBIT8_PE_AI_USER_DAY_TOKENS`, 100k), 429 once spent. An identical request (prompt version + model + prompt) is served from `ai_cache` at no cost. Using one saves with origin `ai`, `origin_detail` {model, instruction}; edited afterwards → `human` with `from: ai`. Schema v6 adds `ai_cache`, `ai_usage`. |
| D18 | Write-back (stage 6) | Approving a session writes it into its job, once (`written_back_at`; `POST …/write-back` retries, idempotently); refused (409) while the pipeline runs the job. **Sentences** (`Job.apply_post_edits`): confirmed → job target, status accepted / resolution `post-edited`, TM `human`, and the G3 verdict (accepted/edited vs. S4) G3 would record; rejected → untouched, still in the G3 queue; a string the job changed after the session snapshot is skipped and reported, never overwritten; once delivered, `s7/translated.<locale>.jsonl` is re-emitted and the manifest changelog notes the session. **G3** now writes TM `human` only for strings a person changed (else `machine`), and its stage detail shows "N of M MTPE strings post-edited". **Glossary** (`Job.apply_glossary_edits`): before G1 → staged glossary (confirm = locked; remove / `not_a_term` = dropped; added terms added) and the health check re-runs; after G1 → a new frozen `glossary.v<N+1>.<locale>.json` beside v1 (who, when, session, changes; none when nothing changed), read by the pipeline, tables and manifest (`glossary_versions.py`), plus a sentence session (scope `glossary_review`, finding `glossary_changed`) for strings whose source uses a changed term. Every write-back is also recorded in `jobs/<id>/post-edits/`. |
| D19 | Files (stage 6) | `pe/files.py`, reusing the pipeline's own formats. **Export** (`POST …/export {format}`): `xlsx` = the MTPE PE form **pre-filled with the session's progress** (confirmed → `Accept Translation`, rejected → `Reject&Cannot Answer`, glossary removed → `Remove Term`; `PE_Note` = the note; `Target_MT` = the current text) + `Orbit8_ID` / `Orbit8_Version` / `Orbit8_Status` / `Orbit8_Session` / `Orbit8_MT` (the machine text, so changes show) / `Orbit8_Added` / `Orbit8_TermType` / `Orbit8_Resolution`; `jsonl` = bilingual records (+ uid, status, version, session, note, MT; glossary: added, type, resolution), one per key; `po` = the .po sources patched with confirmed strings via `po_patch.deliver_from_review` (sanity-checked; `blocked` reported). Job-session exports are copied to `30-deliverables/` and listed in the job's Files; all are downloadable from `…/download`. **Vendor round trip** (`POST …/import`): rows matched by Orbit8_ID, else game key, else unique source; decisions → revisions with origin `import` by the importer; a string changed in Orbit8 since export is a conflict; a confirmation QA refuses is kept as a draft; undecided/unknown rows are reported, not guessed. A row without a decision comes back as a **draft** when it has text in `PE_Modification` or the export marked it `draft`. **Restore / reuse**: a file whose `Orbit8_Session` is ANOTHER session (half-done work carried to a new session, or one from the trash, or another job) ignores versions; it fills strings still untouched here, a string already edited here differently is a conflict, so is one whose source differs, and its uid counts only when the source agrees (uids are per job). Glossary sessions re-create terms the file marks `Orbit8_Added` and apply `Remove Term` and the resolution. Re-importing your own export changes nothing. **Standalone sessions** (`POST /pe/sessions/import`, listed by `GET /pe/sessions?kind=file`): from a PE form, .po or jsonl, one segment per distinct (source, target) with all its keys; no job behind them (job_id `file:…`), so no glossary, job TM or write-back — export when done. |
| D20 | Assignments, review, roles, activity (stage 7) | **Leads** = `ORBIT8_PE_LEADS` (unset → everyone is a lead, so a small team keeps today's behaviour). Leads split / assign / reassign, approve and send back sessions, and may edit or review anything. **Split** (`pe/assign.py`): `count` (N near-equal parts, never splitting a family of similar strings), `range` (1-based row ranges), `type` (one part per string type); preview first, then assign one person (+ optional reviewer, never the assignee) per part. Re-splitting is refused once a part is under review or accepted. **Enforcement** (store): an assigned segment is saved or locked only by its assignee or a lead (403 otherwise), and by nobody while its assignment is under review (409) — two editors on separate parts cannot overwrite each other. **Review**: the editor submits a part once every segment is decided → `submitted` (no reviewer → `accepted`). The reviewer accepts or returns segments (returning needs a note; every decision is a row in `reviews`), then finishes (optionally accepting the rest): any returned → part `returned`, those segments back to draft with the note; else `accepted`. Resubmitting sends the returned ones back as pending. Editing an accepted segment clears its review and reopens the part. **Session submit requires every part accepted** (review required). **Activity**: `GET …/activity` merges revisions, reviews and session events (newest first, filter by person) with per-person totals — edits, segments, confirmed, time, mean edit distance from MT, reviews accepted / returned — and `…/activity.csv` exports it. Schema v8: `assignments`, `reviews`, segment `assignment_id` / `review_status` / `review_note`. |
| D21 | Deleting a session | `DELETE /pe/sessions/{id}`, lead-only. The session's rows (segments, revisions, assignments, reviews, events, AI usage) leave the database in one transaction (`store.take_session`) into its organization's trash: `<jobs>/_trash/pe-<session id>-<utc>.json` (manifest: title, language, kind, status, decided, who, when) + `.pe.json.gz`. The Trash page lists it beside deleted jobs; a lead restores it (`store.import_sessions`, ids kept; refused until its job is back if the job was deleted too) or deletes it for good. Whatever an approved session already wrote into its job stays; one approved but **not yet written back** is refused (409), or its edits would never reach the job. A failed write puts the rows back. |
| D9 | Boundary | `orbit8/pe/` must not import `orchestrator`, `server.chat`, `controller` or `graphs`. A test enforces it. It may use `glossary`, `memory` (TM), `gate_checks`, `standards`, and (stage 5) a plain `llm` completion. |

## 3. Lifecycle

```
           create (from a job's segments)
                     │
                  [open] ◄────────── send back (with note)
                     │                       ▲
   editors save / confirm / reject segments  │
                     │                       │
           submit ── all segments decided ── │
                     ▼                       │
               [submitted] ──────────────────┘
                     │ approve
                     ▼
               [approved] ── stage 6: write back to RunDB + TM (once)
```

A segment is `untouched` → `draft` (saved, not final) → `confirmed` (final),
`rejected` (editor cannot fix it; needs attention) or — glossary only —
`removed` (drop the term). Submit requires every segment to be decided.
Several sessions may cover one job + locale at once (D10); a lead can
delete any session into the trash (D21).

## 4. Data model (`pe.db`)

```
sessions          one post-editing pass over a job's locale
  id TEXT PK (uuid) · tenant_id · job_id · locale · source_lang · title
  kind            sentence | glossary                          (v2)
  scope           sentence: mtpe_queue | all
                  glossary: staged | v1, v2… (the glossary it was made from)
  pivot_lang      language shown as the source, if not the job's own (v2)
  status          open | submitted | approved
  created_by/at · submitted_by/at · approved_by/at
  segment_count

segments          one row per string, snapshotted at session creation
  id INTEGER PK · session_id · seq (display order)
  uid             the pipeline's segment uid (RunDB) — write-back key
  keys_json       game keys · context · domain · string_type
  source          source text (in the pivot language, if any)
  original_source the job's original source when a pivot is shown (v2)
  mt_target       the machine target the editor started from (IMMUTABLE)
  mtpe_reason     why it was sent to post-editing (domain_policy, …)
  findings_json   LQA / gate findings at creation
  target          current text
  status          untouched | draft | confirmed | rejected | removed
  added           1 = term added by an editor in this session (v3)
  note            the editor's note (v3)
  resolution      glossary conflict: same_term | separate_term | not_a_term (v3)
  qa_json         deterministic QA findings of the current target (v4)
  version         +1 on every save (optimistic concurrency)
  lock_by · lock_until    soft edit lock
  updated_by/at · time_spent_ms (accumulated)

revisions         APPEND-ONLY, one row per save — the training record
  id INTEGER PK · segment_id · session_id · version
  previous_target · target · status
  origin          human | tm | ai | import
  origin_detail   JSON: TM match %, AI model + prompt id, …
  edit_distance   normalized Levenshtein, previous → new
  edit_from_mt    normalized Levenshtein, mt_target → new
  note · resolution   as saved with this revision (v3)
  qa_json         QA findings at this revision (v4)
  time_spent_ms   client-reported, capped
  by · at

session_events    created | submitted | approved | sent_back | written_back
  id · session_id · kind · by · at · note · detail JSON

tenant_settings   tenant_id PK · allow_training (0/1)
```

What a training row is made of: `source`, `mt_target`, final `target`,
the revision chain (how it got there and which suggestions were accepted),
`domain`/`string_type`, edit distances, time spent, editor, and the
glossary version used (stage 3 records the terms shown).

## 5. API (stage 1)

All routes require the same auth as the rest of the API; every write
records the signed-in user.

| Route | Purpose |
|---|---|
| `POST /jobs/{job_id}/pe/sessions` `{locale, kind, source_lang, scope}` | Create a session. `kind=sentence`: `mtpe_queue` = strings routed to post-editing or flagged by LQA; `all` = every string with a machine target. `kind=glossary`: the language's terms from the newest frozen glossary, or the staged one before G1; terminologist conflicts arrive as findings. `source_lang` other than the job's source = pivot (must be another target language). Other sessions on the same language do not block it (D10). |
| `GET /jobs/{job_id}/pe/sessions` | Sessions of a job, with progress. |
| `GET /pe/sessions/{id}` | One session with progress counts. |
| `GET /pe/sessions/{id}/segments?status=&q=&offset=&limit=` | Page through segments; filter by status, search source/target. |
| `GET /pe/segments/{id}` | One segment. |
| `GET /pe/segments/{id}/revisions` | Its full revision trail. |
| `PUT /pe/segments/{id}` `{target, status, base_version, origin?, origin_detail?, time_spent_ms?}` | Save. **409** if `base_version` is stale (someone saved in between — the response carries the current segment); **423** if another user holds the lock; only while the session is open. |
| `POST /pe/sessions/{id}/terms` `{term, target, type, context?, note?}` | Glossary sessions: add a term (draft). 409 if the term is already in the session (case-insensitive). |
| `GET /pe/sessions/{id}/segments?order=family\|file` | Segment list; `family` (default) puts similar strings next to each other, each segment carrying `family` and `family_size`. |
| `POST /pe/segments/{id}/suggest` `{instruction}` | ≤ 3 AI translations with notes and QA (`ok`), `model`, `cached`, `tokens`, `budget`. Click-only; 429 when the session or daily user budget is spent; 503 when no model is configured; 409 unless the session is open. |
| Stage 7 | `GET /pe/people` · `GET/POST/DELETE /pe/sessions/{id}/assignments` (+ `/preview`) · `PATCH /pe/assignments/{id}` · `POST /pe/assignments/{id}/submit` · `POST /pe/segments/{id}/review {verdict, note}` · `POST /pe/assignments/{id}/finish-review {accept_rest}` · `GET /pe/sessions/{id}/activity[.csv]` · `GET …/segments?assignment=` |
| `GET /pe/segments/{id}/assist` | Glossary terms the segment is subject to (locked/preferred, already in the target?), QA of its current target, and TM matches (`tm`: source, target, score, origin pe/human/machine, by, at, diff against this source). Also `ai_budget` — this endpoint never calls a model. |
| `POST /pe/segments/{id}/lock` · `DELETE …/lock` | Take/renew (2 min) or release the soft lock. |
| `POST /pe/sessions/{id}/bulk-confirm` `{segment_ids | statuses, q, has_findings, assignment; include_flagged, dry_run, expect}` | Batch confirm (#69). `dry_run` (default) changes nothing and returns `confirmed` (would), `versions` {id: version}, `already` and `skipped` [{reason, label, count, rows}]; send `versions` back as `expect` with `dry_run: false` to confirm exactly what was previewed. Only untouched and draft segments are confirmed, as they stand. Always skipped: rejected/removed, empty, unresolved glossary conflict, high QA without a note, locked by someone else, another editor's assignment (non-leads), under review, changed since the preview. Segments with LQA or QA findings are skipped unless `include_flagged`. Each confirmed segment gets a revision with `origin_detail` {bulk: true}; the action is one `bulk_confirmed` event. At most 5,000 segments; 409 unless the session is open. |
| `POST /pe/sessions/{id}/submit` | open → submitted; 409 lists undecided segments. |
| `POST /pe/sessions/{id}/approve` `{note?}` | submitted → approved. |
| `POST /pe/sessions/{id}/send-back` `{note}` | submitted → open. |
| `DELETE /pe/sessions/{id}` | Lead-only: the session goes to the trash (D21). 409 if approved but not yet written back. |

Deleting a job takes its PE sessions into the trash archive with it
(`take_job`); restoring it puts them back (`import_job`). Schema v2 (kinds, pivot), v3
(notes, resolutions, added terms) and v4 (QA findings) migrate older
databases in place.

## 6. Stages

| Stage | Scope | Issue |
|---|---|---|
| 0 | This document | #30 |
| 1 | `orbit8/pe/` store + API above, boundary test | #31 |
| 2 | Web: post-editing page (grid, keyboard, autosave, locks, submit/approve) | web #12 |
| 3 | Glossary panel + inline QA (deterministic) | #32, #35 |
| 4 | TM suggestions (exact + fuzzy) | #33 |
| 5 | AI suggestions (on demand, budgeted) | #34 |
| 6 | Write-back on approval: sentences → RunDB + TM; glossary → staged (before G1) or a new frozen version + review session for affected sentences (after G1); G3 panel status; training export | #36 |
| 7 | Assignments, review roles, activity view | #37 |

## 7. Not decided here

- Choosing which gates a job needs at ingest (incl. "post-editing required") — #40.
- Retention: how long PE data is kept after a job is deleted for training (today: kept in the trash until a lead deletes the entry for good).
