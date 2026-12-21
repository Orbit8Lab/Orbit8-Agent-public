# Orbit8 Agent — HTTP API Contract (v0.1)

The interface `orbit8-web` builds against. Generated from the running
app, not written from memory: every field below appears in the live
OpenAPI schema at `GET /openapi.json` (interactive docs at `/docs`).

**Base URL** — beta: `https://orbit8-agent.fly.dev`; local: `http://127.0.0.1:8000`

---

## The one idea that shapes everything

**There is no job table.** Status is computed by `Job.derive()`, which
reads the artifact tree on every request. A job's stage is therefore a
*derived* value, not a stored one, and it cannot disagree with the
artifacts that produced it.

Two consequences for the front end:

1. **Poll `GET /jobs/{job_id}`.** It is cheap and always truthful. Do not
   cache a stage and assume it holds.
2. **A job is never "lost."** If the server restarts mid-run, the next
   request re-derives the same stage from the artifacts on disk. Call
   `POST /jobs/{job_id}/run` to resume.

---

## Two different "states" — do not conflate them

This trips people up, so it is worth being explicit.

| Field | Source | Meaning | Survives restart |
|---|---|---|---|
| `stage` | `Job.derive()`, from artifacts | **Where the job is in the lifecycle** | yes — durable |
| `run_state` | in-memory runner | **What the server is doing right now** | no — resets to `idle` |

`stage` is the truth. `run_state` is a live hint for spinners and error
banners. After a restart, a job mid-LQA shows `stage.phase = "LQA"` with
`run_state = "idle"` — that is correct, not a bug, and the UI should
offer a "Resume" button.

---

## Errors every endpoint can return

- **`401`**: missing or wrong credentials.
- **`429`**: too many failed sign-ins from this address or for this account, too many requests from this address, or too many AI actions by this user in the last minute.
  - `detail` is a sentence to show the user.
  - `Retry-After` gives the seconds to wait.
  - While an address is locked, even the right password gets `429`.
- **`413`**: the request body is over its cap, or an uploaded archive or Office file unpacks past `ORBIT8_MAX_UNPACKED_BYTES`.

Limits and overrides: `docs/DEPLOY_FLY.md`, "Guessing, floods and oversized requests".

## Endpoints

### `GET /health`
```json
{ "ok": true, "jobs_root": "/data/jobs" }
```

### `POST /jobs` → `201`

`multipart/form-data`. **Upload directly to this API** — do not proxy
through Next.js, whose 4.5MB body cap is smaller than real game exports.

| Field | Req | Default | Notes |
|---|---|---|---|
| `file` | yes | — | source file; cap `ORBIT8_MAX_UPLOAD_BYTES` (100MB) |
| `game` | yes | — | title, shown in the job list |
| `source_lang` | yes | — | e.g. `zh` |
| `target_locales` | yes | — | comma-separated: `en,ja,ko` |
| `tenant_id` | — | — | **ignored** (#154): the job belongs to the caller's organization |
| `engine` | no | `"unknown"` | |
| `genre` | no | `""` | comma-separated |
| `job_id` | no | generated | `job-YYYYMMDD-xxxxxxxx` |
| `autostart` | no | `true` | `false` to create without running |

Returns **JobDetail**. Returns as soon as intake is written — a
two-hour job does not hold the request open.

Errors: `400` no valid locale · `409` duplicate `job_id` ·
`413` over the size cap (refused *while streaming*; no partial job is left)

### `GET /jobs` → `JobSummary[]`

The caller's organization's jobs. A `tenant_id` query parameter is ignored.

### `GET /jobs/{job_id}` → `JobDetail` · `404` unknown · `400` bad id

**This is the polling endpoint.** Suggested interval: 2–5s while
`run_state = "running"`, back off when `waiting_gate` or `idle`.

Live progress rides on this response:
- `locales[]`: per target locale, `{locale, total, done, by_status}` counted
  from `runs/<locale>.db`. The pipeline commits each string as it goes, so
  these move *during* a long translate or LQA step. A locale with no run
  database yet is omitted.
- `run`: `{started_at, step_started_at, steps_done}` for the background run
  since the agent last started; `null` if none has run since.
- `progress.target`: the locale the current step works on, when it has one.

### `GET /jobs/{job_id}/chat/history?limit=200` → `{messages: HistoryMessage[]}`
The job's shared conversation, oldest first, persisted in
`jobs/<id>/chat/history.jsonl` — survives refreshes and deploys. A new
assistant session replays the last 20 messages, so follow-ups keep context
after a restart.

### `GET /jobs/{job_id}/chat/activity` → `ActivityOut | null`
While a `POST /chat` is pending: the asking operator, the message, when it
started, the tool running now (`null` while the model thinks) and tools
already finished with their durations. `null` when idle. Poll ~1–2s while
waiting for a reply.

### `POST /jobs/{job_id}/approve` → `JobDetail`

```json
{ "gate": "G1", "by": "lena", "note": "optional" }
```

Clears a gate and resumes the job. **`409` if `gate` is not the pending
one** — the controller refuses out-of-order approval, so the API cannot
be used to skip G1 and translate against an unfrozen glossary. Surface
that 409 as a real message; it means the UI's view was stale.

### `POST /jobs/{job_id}/run` → `JobDetail`
Resume an idle job (after a restart, a crash, or `autostart=false`).
Idempotent: calling it on a running job is a no-op, so a retrying client
cannot start two workers on one artifact tree.

### `DELETE /jobs/{job_id}` → `204`
Moves the job to the trash: its folder and its post-editing sessions are
compressed into `<jobs>/_trash/<id>-<utc>.tar.gz` and the job leaves
every list and route. Lead-only (`403` otherwise). `409` while the job
is running. `404` unknown job.

### `GET /trash?tenant_id=` → `TrashEntry[]`
Deleted jobs, newest first: `{id, job_id, kind, game, tenant_id,
deleted_by, deleted_at, size_bytes, original_bytes, pe_sessions}`.
`kind` is `archive`, or `folder` for a job deleted before the trash
existed (moved to `_deleted/`, its sessions already erased:
`pe_sessions` is `null`). Lead-only.

### `POST /trash/{entry_id}/restore` → `JobDetail`
Puts the job back as it was, post-editing sessions and their history
included (same ids). `409` while another job has its id. Lead-only.

### `DELETE /trash/{entry_id}` → `204`
Deletes the entry for good. Lead-only. `404` unknown entry.

### `PUT /jobs/{job_id}/source` → `JobDetail`
`multipart/form-data` with `file`. Replaces the uploaded source file
("renew"). `409` if the job is running or the source was already
ingested (`s1/strings` exists) — later changes belong to the
incremental-drop flow. Same size cap as `POST /jobs`.

### `GET /jobs/{job_id}/artifacts` → `ArtifactRef[]`
### `GET /jobs/{job_id}/artifacts/{stage}/{name}?attempt=` → JSON file
`attempt` is only meaningful for stages 4 and 5 (the attempt-versioned
ones); elsewhere omit it.
Stage JSON only; kept for older clients. New clients use `/files`.

### `POST /jobs/{job_id}/glossary/review` → import summary
`multipart/form-data` with `file`: the filled-in `s3/glossary_review.xlsx`.
Only while G1 is pending and the job is idle.

- The workbook has one row per source term, with every language side by side:
  `<loc> proposed` (read-only), `<loc> final` (editable), plus **Decision**
  (`Approve` = lock · `Remove` = drop · blank = keep unlocked; 批准/删除 also
  accepted) and **Notes**. Add new terms as rows at the bottom.
- **All or nothing:** `422 {"detail": {"problems": ["row 7 (Lantern): …", …]}}`
  lists every problem and writes nothing.
- `200 {changed, removed, added, approved, unchanged, details[], blockers{}}`:
  the staged glossaries are rewritten, the health check re-runs (its blockers
  keep G1 shut), and the workbook is regenerated.
- `409` when G1 is already approved (the glossary is locked), the glossary is
  not staged yet, or the job is running.

At G1 approval, `s3/glossary.v1.xlsx` (the locked glossary, all languages) is
written beside the frozen JSON.

### `POST /jobs/{job_id}/glossary/tables` → `{paths: string[]}`
(Re)generates whichever glossary table applies now: the review workbook before
G1, the locked table after. For jobs created before tables existed. `409` if
there is no glossary yet.

### `GET /jobs/{job_id}/pilot` → `{locales: PilotLocale[], waiting: string[]}`
What G2 reviews: per target language whose pilot has run, `rows` (`uid`, `key`,
`type`, `source`, `translation`, `status`, `outcome`, `notes[]`, `terms[]` as
"term → rendering") and counts: `strings`, `accepted`, `post_editing`,
`with_notes`, `types` {type: n}, `tokens`, `tokens_per_string`, `remaining`
(strings still to translate) and `remaining_tokens_at_most` (a ceiling: the
pilot reviews every string and samples twice, production does not).
`sample_recorded` is false for a pilot run before its sample was saved; its
strings are then found by outcome. `waiting` lists languages with no pilot yet.

### `GET /jobs/{job_id}/pilot/export` → xlsx
The pilot review workbook: a Summary sheet, then one sheet per language with
Verdict (OK / Fix), Correction and Comment columns to fill. A real pilot also
saves it as `s4/…/pilot_review.xlsx`, listed with the job's files.

### Post-editing workbench (`/jobs/{job_id}/pe/…`, `/pe/…`)
Sessions → segments → append-only revisions, in one shared SQLite database
(`<project>/pe/pe.db`). Full route table, lifecycle and data model:
`docs/POST_EDITING.md` §3–§5. Key behaviors for clients:
- `PUT /pe/segments/{id}` takes `base_version`; a stale one is `409` with
  `detail.current` (the segment as it is now) — show both, never overwrite.
- `423` with `detail.lock_by` when another editor holds the segment;
  take/renew the lock with `POST /pe/segments/{id}/lock` (2-minute lease).
- `POST /pe/sessions/{id}/submit` is `409` with `detail.undecided` counts
  until every segment is confirmed or rejected.

### Undo an approval (`/jobs/{job_id}/approvals/{gate}/…`, #39)

One gate at a time: only the most recently approved gate can be undone.
Approving a gate snapshots the job first (`jobs/<id>/snapshots/<gate>-<utc>/`:
run DBs, TM, observation log, stage artifacts), and undo returns to it.
Lead-only (`ORBIT8_PE_LEADS`).

- `GET …/undo-preview?best_effort=false` → `{gate, can_undo, refused,
  allowed (is a lead), running, snapshot, snapshot_at, approved,
  restore_dbs, archive_dbs, archive, restore_files, reapply [{id, kind,
  locale, written_back_at}], not_reversed, best_effort}`. `refused` says
  why when `can_undo` is false: not approved, not the latest approval, or
  no snapshot without `best_effort`.
- `POST …/undo` `{reason, best_effort?}` → `{job: JobDetail, revocation}`.
  - It archives stage files that are new or changed since the snapshot to
    `jobs/<id>/revoked/<gate>-<utc>/files/`, restores the snapshot's files
    and DBs, and removes the approval.
  - Post-editing sessions written back after the snapshot are applied
    again. If one can't be, the job is rolled back and the call returns
    `409`, with nothing changed.
  - `best_effort` is for approvals made before snapshots existed. It only
    removes the approval and archives files written after it, and
    `revocation.not_reversed` lists what stays.
  - `403` for a non-lead, `409` while the job is running or when the undo
    is refused, `422` without a reason.
- `JobDetail.revocations` lists every undo: `{gate, by, at, reason,
  approved, snapshot, best_effort, archived_to, archived, restored,
  reapplied_pe, not_reversed}`.

### `POST /jobs/{job_id}/lqa/rerun` → `202` (#80)

Body `{locale, scope: "post-edited" | "pe" | "all", reclassify: bool}`. Runs
LQA again for one locale in the background, in the job's run slot (`409`
while the job is running). Lead only (`403`). `409` when no string matches
the scope; `422` for an unknown locale or scope. Never changes a string's
status or an approval. When it finishes, `GET /jobs/{id}` shows
`progress.result` = `{attempt, checked, segments_total, flagged_strings,
findings_total, by_severity, xlsx, summary, reclassified}`; the bug
report xlsx and summary are in `30-deliverables/<date>-lqa-report/` and
list under the job's files, also when there are no findings.

**After post-editing (#85).** Approving a sentence PE session that changes strings marks that locale's post-edited text "LQA due" and starts the same re-run by itself (`scope: post-edited`; re-classifying first when most strings were never classified). The session's `write_back.post_edit_lqa` says `started` or why not. G3 is refused while any locale's post-edited text has not been reviewed; any LQA re-run covering it clears that.

`JobDetail` also carries `gate_warnings[]` (LQA coverage below 80%,
mostly-unclassified strings) and `gate_blockers[]` for the pending gate.
Approving G3 returns `409` with the blocker while a post-editing session
of the job holds decided strings not written back (#81).

### Source analysis review (`/jobs/{job_id}/source-analysis…`, #66)

Gate **SA** sits between CONTEXT and G1 on jobs that opt in
(`POST /jobs` form field `source_review`, default `true` for web jobs). It
is approved through `POST /jobs/{id}/approve` by the assigned reviewer or
a lead (`403` otherwise).

- `GET /jobs/{id}/source-analysis` → `{settings: {enabled, reviewer},
  can_edit, is_lead, pending, approved, approval, report, corrections,
  types, style_brief_editable}`. `report` is null before CONTEXT ran.
- `GET …/strings?type=&source=&key_prefix=&file=&q=&offset=&limit=` →
  `{total, offset, items: [{uid, key, keys, text, type, source,
  confidence, file, location, max_len}]}`. `source` is how the label was
  decided: `location`, `key_rule`, `llm`, `fallback` (unclassified),
  `human`.
- `POST …/labels` `{domain, selection: {type?, source?, key_prefix?, file?,
  q?, uids?}, note}` → the overview plus `{selected, changed}`. Sets the
  selection's type as a human label (never overwritten by a re-run).
  Reviewer or lead; `422` for an empty selection or unknown type; `409`
  while the job runs.
- `PUT …/style-brief` (a `StyleBrief`) → the overview. Reviewer or lead;
  `409` once translation has started.
- `PUT …/settings` `{enabled?, reviewer?}` → the overview. Lead only;
  turning the review on or off is refused once the glossary step started.

### Gaps and stage facts (#91)

- `GET /jobs/{id}/stages` → `{gaps: Gap[], facts}`. A `Gap` is `{kind, stage,
  locale, count, label, fix, reason, ai_calls, sample}`; kinds:
  `unclassified` (CONTEXT, job-wide), `untranslated` (PRODUCTION),
  `lqa_unreviewed` and `lqa_stale` (LQA), `pe_skipped` (FLAGGED: accepted
  at G3 unedited). `facts` has per-stage numbers: CONTEXT labels by source
  and type, PRODUCTION status counts per locale, LQA coverage and findings
  per locale.
- `POST /jobs/{id}/gaps/fix` `{kind, locale?}` → `202 {status, label,
  count}`. Lead only. Touches only that gap's strings: re-classify them
  with AI, LQA on them (a new attempt and bug report), resume translation,
  or open a PE session holding just them (`session_id`). `409` when the
  gap is already closed or the job is running.
- `POST /jobs/{id}/source-analysis/reclassify` `{selection, include_human}`
  → `202 {label, count, ai_calls}`. Reviewer or lead. Asks the AI to
  classify the selected strings again; other labels, and people's
  corrections unless `include_human`, are kept.

### Template library (`/templates/…`, #56)

Built-in templates plus the caller's organization's own versions (a
`tenant_id` parameter is ignored, #154). Listing and downloading need
sign-in; changing needs a lead, as in post-editing.

- `GET /templates` → `{tenant_id, editable, templates: Template[]}`. Each
  `Template` has `id, title, kind, stage, gate, language, audience,
  description, formats, required, client_editable, builtin {version,
  format}, current ("builtin" | "client"), override (the active client
  version or null), history (client versions, newest first), events`.
- `GET /templates/{id}` → one `Template`.
- `GET /templates/{id}/download?version=current|builtin|<n>` → the file,
  with `X-Template-Source` and `X-Template-Version` headers. The project
  skeleton downloads as a .zip.
- `POST /templates/{id}` (multipart `file`, `note`) → `201 Template`.
  `422` with the reason when the file can't serve as this template (wrong
  type, missing `# ` title or required section, bad .zip), `413` past the
  size cap, `403` for a non-lead or an Orbit8-owned prompt.
- `POST /templates/{id}/restore` (form `version`) → `Template`; makes an
  earlier client version current.
- `DELETE /templates/{id}/override` → `Template` back on the built-in;
  `404` if it already was. Client versions stay downloadable.

### `GET /jobs/{job_id}/files` → `JobFile[]`
Every file of the job, in any format: stage artifacts (all attempts,
including `.jsonl`), the source upload (`10-received/`), `exports/`, and
the deliverables its chat tools wrote elsewhere in the project — LQA bug
reports and summaries, glossary sheets, PO deliveries. Those live in
shared project folders (`30-deliverables/`, `40-reference/`, a custom
`out_dir`), so each job keeps a manifest (`jobs/<id>/outputs.json`) of the
files ITS tool calls wrote, and only those are listed. Runtime state
(`job.json`, `runs/`, `assets/`, `smoke/`, `chat-traces/`) is not listed.

### `GET /jobs/{job_id}/files/download?path=` → the file
`path` is a `JobFile.path`. Served with its real content type and
filename (`Content-Disposition`). `404` for anything not listed for this
job — another job's deliverable, runtime state, a traversal.

---

## Types

```ts
type HistoryMessage = {
  id: string; ts: string;
  role: "user" | "assistant" | "error";
  content: string;
  operator: string | null;          // who sent a user message
  actions: { tool: string; summary: string }[];
  pending: { token: string; tool: string; description: string } | null;
  model: string | null;
  confirm: boolean;                 // a user message that confirmed an action
};

type ActivityOut = {
  operator: string | null; message: string; started_at: string;
  tool: string | null; tool_started_at: string | null;
  tools_done: { tool: string; seconds: number }[];
};

type JobFile = {
  path:        string;        // relative to the project folder; the download id
  filename:    string;
  ext:         string;        // "xlsx", "md", "json", "jsonl", …
  kind:        "glossary" | "lqa_report" | "delivery" | "translation"
             | "source" | "export" | "stage";
  stage:       number | null; // set for files under sN/
  attempt:     number | null; // set for stages 4 and 5
  locale:      string | null;
  size:        number;        // bytes
  modified_at: string;        // ISO 8601
  tool:        string | null; // chat tool that wrote it, for manifest entries
};

type Stage = {
  phase:  "INTAKE" | "INGEST" | "CONTEXT" | "ASSET" | "PILOT"
        | "PRODUCTION" | "LQA" | "FLAGGED" | "TESTING" | "RELEASE"
        | "INCREMENTAL";
  action: string;          // human-readable next action — render verbatim
  gate:   "G0"|"G1"|"G2"|"G3"|"G4"|"G5" | null;   // non-null ⇒ needs a human
  target: string | null;   // locale, when the step is per-locale
  detail: string | null;   // why, when a gate is blocked
};

type RunState = "idle" | "running" | "waiting_gate" | "error";

type JobSummary = {
  job_id: string; tenant_id: string;
  created_at: string | null; game: string | null;
  stage: Stage; run_state: RunState; run_error: string | null;
};

type JobDetail = JobSummary & {
  source_lang: string | null;
  target_locales: string[];
  approvals: Record<string, { by: string; note: string|null; at: string }>;
  progress: Record<string, unknown> | null;
};

type ArtifactRef = { stage: number; name: string; attempts: number[] };
```

**Render `action` verbatim.** It is written to be shown to an operator
("dev team reviews + locks the glossary"). Do not map it to your own
strings — it will drift from the controller.

---

## The six gates

A gate is a ledger row a human flips, **not a paused thread**. A gate may
stay open for a two-week legal review; nothing is holding a process.

| Gate | Meaning | Who |
|---|---|---|
| `G0` | scope sign-off | PM / client |
| `G1` | asset lock (freezes the glossary) | dev team |
| `G2` | pilot sign-off | PM |
| `G3` | flagged-strings review | linguist |
| `G4` | test sign-off | QA |
| `G5` | delivery sign-off | PM / client |

`G1` will not open while glossary health blockers remain; `stage.detail`
says so. Show it.

---

## Typical flow

```
POST /jobs                        → job_id, autostart
GET  /jobs/{job_id}  (poll)           → running … → waiting_gate, gate=G0
POST /jobs/{job_id}/approve {G0}      → resumes; runs INGEST→CONTEXT→ASSET
GET  /jobs/{job_id}  (poll)           → waiting_gate, gate=G1
POST /jobs/{job_id}/approve {G1}      → glossary frozen; translation begins
   … PILOT → G2 → PRODUCTION → LQA → G3 → TESTING → G4 → RELEASE → G5
GET  /jobs/{job_id}/files             → download the bug report
```

---

## Not in v0.1 — plan around these

| Gap | Today | When |
|---|---|---|
| **Progress detail** | `progress` is coarse (`phase`/`action`) | the agent emits `verify_progress`; not yet surfaced |
| **Streaming** | poll only | SSE later |
| **Token caps** | none — the verifier is ~80% of calls and uncapped | Step 5, before non-authors run large files |
| **Cancel** | no endpoint | — |

---

## Sign-in and organizations (#154, #155)

Every route except `/health` and `/auth/login` needs a credential:

- **`Authorization: Bearer o8s_…`**: a session from `POST /auth/login`.
  The web app uses this.
- **`Authorization: Basic …`**: username and password, for scripts and the
  CLI. It's checked against the same accounts.

| Route | Does |
|---|---|
| `POST /auth/login` `{username, password}` | `{token, expires_at, user}`; `401` wrong, `429` locked out |
| `POST /auth/logout` | ends this session (`204`) |
| `POST /auth/logout-all` | ends every session of mine, `{ended}` |
| `GET /auth/me` | `{username, display_name, email, ui_language, tenant_id, tenant_name, tenant_kind, role, …}` |
| `PATCH /auth/me` `{display_name?, email?, ui_language?}` | the same; role and organization are not changeable here |
| `POST /auth/password` `{current, new}` | `204`; ends my other sessions; `400` wrong current / weak new |
| `GET /auth/sessions` | my live sessions `{id, created_at, last_seen_at, expires_at, user_agent, ip, current}` |
| `DELETE /auth/sessions/{sid}` | ends one (`204`, `404` not mine) |
| `GET /orgs` | `[{id, name, kind}]`: every organization for the operator, else only my own |
| `POST /jobs/{id}/organization` `{tenant_id}` | move a project to another client (operator lead; `409` while running) |
| `GET /pe/my-work` | `[{assignment, role: assignee\|reviewer, session}]`: the parts I edit or review |

A session lasts `ORBIT8_SESSION_DAYS` (7) and ends after
`ORBIT8_SESSION_IDLE_HOURS` (24) unused. After that the API answers `401`
with `WWW-Authenticate: Bearer`, and the client should sign in again.

**Organizations are enforced.** A user belongs to one organization (the
`tenant_id` on jobs and sessions), set from the signed-in user. Any route
with a job, post-editing session, segment or assignment id in its path
answers `404` for an id the caller may not see, the same as for one that
doesn't exist.

An organization has a **kind** (`tenant_kind`):

- **`operator`** (Orbit8, the `default` organization) sees every
  organization's jobs. `GET /jobs` lists them all, each with `tenant_name`
  (narrow with `?tenant_id=`). `POST /jobs` may name the client in the
  `tenant_id` form field (an existing client or operator organization,
  never a contractor). The trash and `/unmet` cover every organization.
- **`client`**: its own jobs only. A `tenant_id` it sends is ignored.
- **`contractor`**: only the post-editing assignments its users edit or
  review, through an allow-list of routes (`CONTRACTOR_ROUTES` in
  `server/app.py`): their account, `/orgs`, `/pe/my-work`, `/pe/people`,
  and the session, segment and assignment routes of their own parts.
  - Segment lists, assignment lists and bulk confirm are cut down to
    their own parts.
  - `tenant_id` comes back empty, so they don't learn the client.
  - Every other route is `403`, or `404` for an id.

`GET /pe/people?session_id=…` lists who may be assigned in that session:

- the session's organization's people, plus Orbit8 staff and every
  contractor when the caller is the operator (`contractors` names which)
- for a client, only its own people
- for a contractor, only themselves

Creating or changing assignments with anyone else is `400`.

Roles: `member`, `lead` and `admin` (for now an admin has a lead's rights;
cross-organization admin tools arrive with the admin console, #156). New
accounts are members, and a contractor is always treated as a member.
Leads split, assign, approve reviews, delete jobs and change templates.
The full matrix is in the web repo's `docs/PERMISSIONS.md`.

---

## Testing the API

Three layers, cheapest first.

**1. Automated tests — no server, no network, 1.4s.** 24 tests against a
`tmp_path` job root with a dry-run runner.

```bash
.venv/bin/python -m pytest tests/test_server_api.py tests/test_server_runner.py -q
```

Run these on every change. They cover the refusals a browser can
trigger: path traversal in a job id and artifact name, oversized upload
(refused *while streaming*, leaving no partial job), duplicate job id,
out-of-order gate approval, and double-start of a running job.

**2. Smoke script — against a running server, local or deployed.**

```bash
./scripts/smoke_api.sh                              # localhost:8000
./scripts/smoke_api.sh https://orbit8-agent.fly.dev # deployed
BASIC_AUTH=user:pass ./scripts/smoke_api.sh https://...
```

19 checks: health, create, read, eight refusals, and the real lifecycle
(background run stops at G0 → approve → advances to G1). Exits non-zero
on first failure, so it can gate a deploy. **This is the post-deploy
verification for Step 3** — same script, different URL.

**3. Interactive docs — click-to-test in a browser.**

`GET /docs` (Swagger UI) · `GET /redoc` · `GET /openapi.json`

Swagger UI has a "Try it out" button per endpoint, including file
upload. This is the fastest way for someone else to explore the API
without writing a client. Turn it off in production once there are real
customers.

**Front-end development without a backend:** a runner built with
`dry_run=True` advances stages with no API key and no model calls.

## Local development

```bash
uv pip install -e ".[server]"
ORBIT8_JOBS_ROOT=./jobs python -m orbit8.server      # :8000, /docs
```

Env: `ORBIT8_JOBS_ROOT` · `ORBIT8_CORS_ORIGINS` (comma-separated;
defaults to `http://localhost:3000`) · `ORBIT8_MAX_UPLOAD_BYTES` ·
`ORBIT8_PROVIDER` · `ORBIT8_MODEL` · `ORBIT8_PORT`

A runner built with `dry_run=True` advances stages with **no API key and
no model calls** — use it for front-end development.
