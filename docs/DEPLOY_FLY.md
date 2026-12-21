# Step 3 — Deploy the API to Fly.io

Everything in the repo is written and verified. What remains needs your
Fly credentials, so the `fly` commands below are yours to run.

**Acceptance test:** `BASIC_AUTH=... ./scripts/smoke_api.sh https://orbit8-agent.fly.dev`
returns **19 passed, 0 failed**.

---

## Prerequisites

```bash
brew install flyctl      # not currently installed on this machine
fly auth login           # run with a leading ! in Claude Code
```

Docker is **not** needed locally — Fly builds remotely.

---

## Deploy

### 1. Create the app (does not deploy yet)

```bash
fly launch --no-deploy --name orbit8-agent --region sjc
```

Answer **no** to "copy config to a new app?" — `fly.toml` is already
written. If the name is taken, pick another and change `app` in
`fly.toml`.

### 2. Create the volume

The artifact tree lives here. `derive()` reads it on every request, so
**losing this volume loses the jobs** — state is the volume, not the
machine.

```bash
fly volumes create orbit8_data --region sjc --size 10
```

### 3. Set secrets

Never in `fly.toml` — the repo is public.

```bash
fly secrets set ORBIT8_BASIC_AUTH='alice:LONG_RANDOM,bob:LONG_RANDOM'
fly secrets set DEEPSEEK_API_KEY='sk-...'
fly secrets set ORBIT8_CORS_ORIGINS='https://orbit8-web.vercel.app'
```

Generate passwords with `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`.

`ORBIT8_BASIC_AUTH` seeds the team's accounts (organization `default`) on
every start. An account that's already there keeps its password, so a
password changed on the profile page survives restarts. Seeded accounts
take their role from `ORBIT8_PE_LEADS` (leads) and `ORBIT8_ADMINS`; if
`ORBIT8_PE_LEADS` is unset, every seeded account is a lead, as before
accounts existed. To add other organizations and their users, see
"Accounts and organizations" below.

`ORBIT8_CORS_ORIGINS` can wait until the web app exists; it defaults to
`http://localhost:3000`. Update it when you know the Vercel URL,
including any preview domains.

### 4. Deploy

```bash
fly deploy
```

### 5. Verify

```bash
curl https://orbit8-agent.fly.dev/health
BASIC_AUTH='alice:PASSWORD' ./scripts/smoke_api.sh https://orbit8-agent.fly.dev
```

The script creates a real job, runs it to gate G0, approves it, and
confirms it advances to G1. **19 passed, 0 failed** means the deployment
works end to end. It exits non-zero otherwise, so it can gate a release.

---

## What the config does, and why

| Choice | Reason |
|---|---|
| `min_machines_running = 1`, `auto_stop_machines = false` | A stopped machine kills an in-flight two-hour job. Idle cost is the price of not losing work. |
| One machine only | A Fly volume attaches to exactly one machine. Scaling out needs the object-storage backend first. |
| `--workers 1` | Run-state is in memory; a second worker would answer `/jobs/{id}` from a different view. Concurrency comes from the runner's threads. |
| Non-root user | The sandbox confines generated adapters; the process spawning them should not be root either. |
| `ORBIT8_ENV=production` | Turns on the fail-closed auth check and turns off `/docs`. |
| Health check unauthenticated | Fly's probe runs before secrets are available, and `/health` leaks nothing. |

**Fail closed:** with `ORBIT8_ENV=production` and no accounts at all
(no `ORBIT8_BASIC_AUTH` and none made with the CLI), the app **refuses to
boot**. Forgetting the secret is the likeliest way to publish an open API
that spends tokens, so it stops the deploy rather than serving
anonymously. If `fly deploy` fails with `no user accounts`, that guard
fired: set the secret.

### Guessing, floods and oversized requests

`orbit8/server/limits.py` runs before every route except `/health`.
The defaults suit the beta team, and every limit has an override:

| What | Default | Override |
|---|---|---|
| Failed sign-ins per address | 5 *different* wrong passwords in 15 min → locked 1 min, doubling per lock that day up to 1 h | `ORBIT8_LOGIN_MAX_FAILURES`, `ORBIT8_LOGIN_WINDOW_SECONDS`, `ORBIT8_LOGIN_LOCK_SECONDS`, `ORBIT8_LOGIN_MAX_LOCK_SECONDS` |
| Failed sign-ins per account | 20 different wrong passwords from anywhere in 15 min → locked 15 min, except for addresses that signed in to it in the last day | `ORBIT8_LOGIN_ACCOUNT_FAILURES`, `ORBIT8_LOGIN_ACCOUNT_LOCK_SECONDS` |
| Requests per address | 30/s, bursts of 300 | `ORBIT8_RATE_PER_SECOND`, `ORBIT8_RATE_BURST` |
| AI actions per user (create job, chat, run, LQA rerun, gap fix, AI scripts, PE suggest) | 30 per minute | `ORBIT8_AI_REQUESTS_PER_MINUTE` |
| Upload request body (multipart) | 500 MB, checked before sign-in reads it | `ORBIT8_MAX_REQUEST_BYTES` |
| Other request bodies (JSON) | 10 MB | `ORBIT8_MAX_JSON_BYTES` |
| Unpacked size of an uploaded zip / xlsx / docx | 1 GB | `ORBIT8_MAX_UNPACKED_BYTES` |

- **Responses:** refusals are `429` with `Retry-After` and a sentence the web app shows as is; an oversized body is `413`.
- **Repeated wrong passwords:** the same wrong password repeated (an open tab still using an old password) counts once.
- **Logs:** lockouts are logged at WARNING (`fly logs | grep "sign-in locked"`) and each failed sign-in at INFO, with the address and username, never the password.
- **Short passwords:** a password under 12 characters is named in a startup warning.
- **Client address:** on Fly the address is the `Fly-Client-IP` header. Elsewhere it is the socket peer, unless `ORBIT8_CLIENT_IP_HEADER` names a header the proxy in front sets.
- **State:** all of this is kept in memory, so a restart clears it.

---

## Operating it

```bash
fly logs                       # tail
fly status                     # machine + volume health
fly ssh console                # shell in the container
fly ssh console -C "ls /data/jobs"
fly secrets list               # names only, never values
fly scale vm shared-cpu-4x     # if jobs are CPU-bound
```

**Back up the volume.** Fly takes daily snapshots, but they are not a
tested restore. Before anything real:

```bash
fly ssh console -C "tar czf - /data" > backup-$(date +%F).tgz
```

### Accounts and organizations (#154, #155)

What lives on the volume:

| Path | What |
|---|---|
| `/data/jobs/` | the `default` organization's jobs (the team; every job from before #154) |
| `/data/tenants/<id>/jobs/` | every other organization's jobs, and its `30-deliverables/` and `40-reference/` |
| `/data/accounts/accounts.db` | organizations, users (scrypt password hashes) and sessions (token hashes) |
| `/data/pe/pe.db` | post-editing, all organizations, each row tagged with its own |

`accounts/`, `pe/` and `tenants/` carry a `.orbit8-private` marker, which
stops the agent's file tools from reading or writing there, even for the
default organization, whose project folder is `/data`.

Until the admin console (#156) exists, manage accounts from a shell. The
CLI asks for passwords on the terminal, so they never go on the command
line:

```bash
fly ssh console -C "python -m orbit8.server.accounts_cli list"
fly ssh console   # then, interactively:
python -m orbit8.server.accounts_cli add-tenant acme --name "Acme"                   # a client
python -m orbit8.server.accounts_cli add-tenant linguists --kind contractor         # a contractor
python -m orbit8.server.accounts_cli add-user lena --tenant acme --role lead
python -m orbit8.server.accounts_cli set-role lena member
python -m orbit8.server.accounts_cli reset-password lena  # ends their sessions
python -m orbit8.server.accounts_cli disable lena         # ends their sessions
```

Session settings: `ORBIT8_SESSION_DAYS` (default 7) and
`ORBIT8_SESSION_IDLE_HOURS` (24). Sign-in guessing is throttled by the
same `LoginGuard` as Basic auth (above).

---

## Known limits of this deployment

Carried forward deliberately, not oversights:

| Limit | Consequence | Fix lands in |
|---|---|---|
| **No self-serve sign-up or admin console** | Accounts are made with `accounts_cli` over `fly ssh console` | #159 (demo sign-up), #156 (admin console) |
| **No token cap** | The verifier is ~80% of LLM calls and uncapped; a large upload is a cost incident | Step 5 — the real blocker before non-authors run big files |
| **Single machine** | Deploy or crash interrupts a running job (artifacts survive; `POST /jobs/{id}/run` resumes) | Object storage phase |
| **No cancel endpoint** | A runaway job needs `fly ssh console` | Step 5 |

The token cap is the one to watch during the beta.

---

## If something breaks

**`fly deploy` fails with `no user accounts`**: that's the fail-closed
guard. Run the `fly secrets set` above.

**Health check failing** — `fly logs`. Usually the volume is not mounted:
`fly volumes list` should show `orbit8_data` attached.

**Job stuck in `waiting_gate`** — expected. A gate needs a human;
`POST /jobs/{id}/approve`.

**Job shows `run_state: idle` mid-lifecycle** — the machine restarted.
The artifacts survived; `POST /jobs/{id}/run` resumes from where
`derive()` says the job is.

**CORS errors in the browser** — `ORBIT8_CORS_ORIGINS` must list the
exact Vercel origin, scheme included. Preview deploys get their own
domains.
