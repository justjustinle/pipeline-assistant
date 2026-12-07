# IFS exec dashboard: a working simulation

The case: 30 execs want to see **revenue at risk** for IFS and the company it acquired,
side by side, no more than **5 minutes old**. Revenue at risk = open renewal and upsell
value on accounts that have a service job **more than 48 hours past its SLA**.

There are no real systems to connect to, so this repo builds **fake ones that behave like
the real ones**, then builds the real design on top. The sync code can't tell the
difference: it talks HTTP to a Salesforce-shaped API and an IFS Cloud OData-shaped API,
and SQL to the jobs app's database over a read-only connection.

```
            THE OUTSIDE WORLD (simulated)                     OUR SYSTEM
 ┌─────────────────────────────────────────────┐
 │ Salesforce   REST/SOQL  /services/data/v60.0 │──┐
 │   accounts + renewal/upsell deals, both      │  │   sync worker, every minute
 │   businesses (Business_Unit__c)              │  │   ┌───────────────────────┐     ┌──────────────┐     ┌─────────┐
 ├─────────────────────────────────────────────┤  ├──▶│ lock · watermark ·     │────▶│ Postgres     │────▶│ screens │
 │ IFS Cloud    OData  .../WorkOrders           │──┤   │ validate · quarantine │     │ dashboard DB │     │ /       │
 │   IFS customers + work orders                │  │   │ · upsert · back off    │     │ + SQL views  │     │ /review │
 ├─────────────────────────────────────────────┤  │   └───────────────────────┘     └──────────────┘     │ /ops    │
 │ Jobs app     SQL, read-only, "read replica"  │──┘     matching job ─▶ account_links                    └─────────┘
 │   acquired company's customers + jobs        │        snapshots    ─▶ metric_snapshots
 └─────────────────────────────────────────────┘        nightly       ─▶ reconcile deletes
     ▲ simulator: 1 tick/min of business activity,
       deletes, broken records, 429s, outages
```

Assumption about who holds what: **Salesforce** is the sales CRM for both businesses
since the acquisition. **IFS Cloud** holds IFS's service jobs. The **jobs app** holds the
acquired company's jobs. If the case says otherwise, change `app/sources/simulator.py`.

## Run it

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload          # http://localhost:8000, three SQLite files, nothing to set up
python -m app.worker                   # optional: the scheduled sync, one cycle a minute
pytest -q                              # 78 tests, no API key needed
```

The dashboard has a **Live** switch (on by default) that runs one cycle a minute while the
page is open, so you don't need the worker for a demo. For the full stack on Postgres,
including the read-only jobs app user: `docker compose up --build`.

## Every design decision, where it lives, and how to show it

### Requirements

| Decision | Code | Show it |
|---|---|---|
| Data no more than 5 minutes old | `FRESHNESS_TARGET_MINUTES`, `metrics.freshness()` | Freshness chips top right; one per source |
| IFS and the acquired company side by side | `business` column on every row; `v_business_summary` | The two cards on `/` |
| Revenue at risk definition | `v_deals_at_risk` in `app/views.py` | Click a deal row: it lists the late jobs and the link that connects them |
| Open pipeline per company, by stage and type | `v_pipeline`, `metrics.pipeline` | Inside each company card: "Open pipeline by stage and type" (bars, red = at risk; type × stage table). One headline per company: revenue at risk |
| Every deal in one status: at risk, pending match, on track, won, lost | `v_deal_status` | "Deals by company": click the tabs; the header shows win rate |
| Every job against its SLA: open/done × on time/over | `v_job_status` | "Service jobs vs SLA": click the tabs; jobs over 48h are tagged "puts revenue at risk" |
| 30 execs, read-only, Entra ID | **Not built.** See "Limitations" | |

### Getting data out

| Decision | Code | Show it |
|---|---|---|
| Polling, every 1–2 minutes, incremental | `app/sync/engine.py: delta_sync`, `app/worker.py` | `/ops` → Sync runs: first run fetches ~170, later runs fetch a handful |
| Salesforce / IFS Cloud via their APIs | `app/sync/clients.py`; mocks in `app/sources/mock_api.py` | `GET /mock/salesforce/services/data/v60.0/query?q=SELECT Id FROM Account` with `Authorization: Bearer sim-salesforce-token` |
| Jobs app: read-only user, `WHERE updated_at > last_sync` | `JobsAppReader` (keyset paging on `updated_at, id`); `default_transaction_read_only` | `test_jobs_app_connection_is_read_only` (Postgres) |
| Watermark captured **before** fetching | `captured = now_fn()  # before fetching` | `test_watermark_is_captured_before_fetching` |
| Watermark and rows saved in one transaction | `session.commit()  # rows + watermark together` | `test_failure_rolls_back_rows_and_keeps_watermark` |
| Small overlap for clock skew, harmless because upserts | `WATERMARK_OVERLAP_SECONDS` | "Unchanged" column on `/ops` |
| Nightly reconciliation for deletes | `engine.reconcile`, `/api/cron/nightly` (Vercel Cron 02:00) | `/ops` → *Nightly reconciliation now*: "N deleted" |
| …with a guard against wiping the table | `MAX_DELETE_SHARE` | `test_reconciliation_refuses_to_wipe_the_table` |
| No queue: we pull at our own pace | — | Talking point: a queue arrives only if we move to webhooks/CDC |

### Data model

| Decision | Code |
|---|---|
| accounts, deals, jobs tagged by business, plus account_links, sync_state | `app/models.py` |
| `(source, source_id)` unique → idempotent upserts; a newer copy wins | `UniqueConstraint`, `upsert_rows`; `test_replaying_a_sync_changes_nothing` |
| Deals link to accounts by ID, not name | `Deal.account_source_id` |
| Jobs store facts; "late" is computed, never stored | `v_jobs.is_late`; `test_late_is_computed_not_stored` |
| Metrics are SQL views, recalculated on read | `app/views.py` (same SQL on Postgres and SQLite) |
| Soft deletes keep history | `deleted_at` |

### Account matching

| Decision | Code | Show it |
|---|---|---|
| Stored ID, then email domain, then name | `app/matching.py: best_candidate` | `/review` → Evidence column |
| 95+ auto-confirmed, 75–94 human review, below stays unmatched | `AUTO_CONFIRM_SCORE`, `REVIEW_SCORE` | `/review` status filter |
| Only confirmed links count | `risk_basis` in `v_deals_at_risk` | Acquired card: "+ $X more if N pending matches are confirmed" |
| Unmatched % on the dashboard | `v_business_summary.unmatched` | Third KPI on each card |
| People win: confirmed links never change, rejected pairs never come back | `run_matching` | Reject one on `/review`; the next-best appears |

The simulator makes the acquired company's data messy on purpose (no Salesforce IDs,
`.co.uk` vs `.com`, Gmail addresses, "CONTOSO LIMITED"), so its unmatched % is much higher
than IFS's. That is the case's main point: **the acquired company's risk is invisible until
someone confirms the matches.** The upstream fix is to store the Salesforce ID in the jobs app.

### Reliability

| Decision | Code | Show it on `/ops` |
|---|---|---|
| Lock so runs can't overlap | `SyncLock` lease with TTL (works on any SQL DB) | Open two tabs with Live on: one run says `skipped` |
| Validate; bad records to quarantine, pipeline keeps going | `app/sync/feeds.py` (pydantic), `Quarantine` | *Broken records: Often*, then watch Quarantine fill and later drain as the simulator "fixes" records |
| Back off on 429s (Retry-After), fail fast on other 4xx | `SourceHttp` | *Next 3 calls get 429*, run a cycle: Retries = 3 |
| One source down doesn't stop the others | per-source runs in `cycle.run_cycle` | *Source outage: Salesforce*: Salesforce fails, others stay green |
| Alert on staleness, independently | `GET /health/freshness` (503 when stale) + `.github/workflows/freshness.yml` | Leave the outage on for 5 minutes: the chip turns red and `/health/freshness` returns 503 |

### History

| Decision | Code | Show it |
|---|---|---|
| Daily metric snapshots | `snapshots.take_snapshot` (today's row overwritten each cycle, so no midnight job to miss) | "Daily snapshots" table on `/` |
| Rebuild missed weeks from job timestamps | `snapshots.rebuild_late_jobs` | `/ops` → *Rebuild history*: past days appear marked "(rebuilt)" |
| Revenue at risk history needs Salesforce opportunity history | documented in `snapshots.py` | Talking point |

## Ask the dashboard (chatbot)

A chat box on `/` answers questions like *"what's the biggest deal at risk and why?"*,
*"what's the win rate for each company?"* or *"how many IFS jobs met SLA?"*. Code:
`app/assistant.py`; endpoint `POST /api/ask`; tests `tests/test_assistant.py`.

**The rule that matters:** the model never produces a number on its own. It calls tools,
and the tools read the **same SQL views the screen reads**, so the chat and the cards
can't disagree.

### Architecture

```
 browser ──POST /api/ask {question, last 8 turns}──▶ FastAPI ──▶ loop (max 6 steps)
                                                                 │  Claude: answer, or ask for tools
                                                                 │  app: run tools ──▶ SQL views (read-only)
                                                                 └─ tool results back to Claude ─┘
 ◀── {answer, tool_calls, usage, trace_id} ──────────────────────
```

- **A loop I wrote myself, on the Messages API, inside the app.** The tools need the
  dashboard database, which lives next to the app, so the loop runs there too.
  Stateless: the browser sends the last 8 turns, and the server keeps nothing.
- **Model:** Claude Haiku 5.5 (`claude-haiku-5-5`), effort `low`, `max_tokens` 4096. Cheap
  and fast; the questions are lookups, not hard reasoning. `ASSISTANT_MODEL` swaps it.
- **Off without a key:** no `ANTHROPIC_API_KEY` → `/api/ask` returns 503 and the box says why.

### System prompt (`SYSTEM` in `assistant.py`)

- **Definitions:** revenue at risk, unconfirmed exposure ("would add $X if confirmed", not
  counted), unmatched %, the 5-minute freshness target.
- **Rules:**
  - Every number must come from a tool result in this conversation; never estimate or recall one.
  - Report the companies side by side; don't add them together unless asked.
  - Prefer the specific tools; use `run_sql` only when they can't answer.
  - Say so when a source is stale.
  - Be brief and lead with the answer.
  - It can only read. If asked to change something, point to the review or operations page.

### Tools

| Tool | Reads | For |
|---|---|---|
| `get_business_summary` | `v_business_summary` | the two headline cards |
| `get_pipeline_breakdown` | `v_pipeline` | open pipeline by stage and type, with the at-risk part |
| `list_deals_at_risk` | `v_deals_at_risk` | at-risk deals, confirmed vs pending match |
| `list_deals` | `v_deal_status` | deals by status: at risk, on track, open, won, lost; win rates |
| `list_jobs` | `v_job_status` | jobs against SLA; share of completed jobs that met SLA |
| `explain_deal` | `v_late_job_links` | why one deal is at risk: which late jobs, which link, what score |
| `search_accounts` | accounts, links, `v_jobs` | "what's going on with Contoso?" across all three systems |
| `get_data_freshness` | `sync_state` | "is this up to date?" |
| `get_metric_history` | `metric_snapshots` | "is it getting better?" |
| `run_sql` | allow-listed views and tables | anything the fixed tools don't cover |

### Guard rails and limits

| Area | What's in place |
|---|---|
| Tool inputs | `strict: true` schemas; fixed choices (enums) for business, status and metric; `limit` clamped to 1–50 |
| Tool output | results over 12,000 characters are cut, with a note telling the model to narrow the question |
| `run_sql` | SELECT/WITH only · one statement · no comments · a deny-list of write and system words (`insert`, `drop`, `pragma`, `pg_`, `into`…) · only allow-listed tables (internal ones such as locks are excluded) · wrapped as a subquery, which makes data-modifying CTEs invalid · read-only transaction and 3 s timeout on Postgres, `query_only` on SQLite · at most 50 rows |
| Loop | at most 6 model calls per question, then "try a more specific question" |
| History | last 8 turns, 4,000 characters each; question 2,000 characters max |
| Failures | tool errors go back to the model as `is_error` results so it can fix its query · a refusal gets a polite fallback · a `max_tokens` stop returns the partial answer with a note · parallel tool calls are answered in one message |
| Transparency | "How I got this" under each answer: every lookup and its inputs, the model, the tokens, and a trace ID that also appears in the server's JSON logs |

### Tests

A scripted fake Claude stands in for the API, so CI needs no key. The tests check:
- tool results equal the view numbers
- parallel tool calls, history trimming, the step cap, refusals and `max_tokens` stops
- 10 SQL attacks that must be rejected, and queries that must be allowed
- the database connection stays read-only even when the guard is bypassed

## Architecture tradeoffs

What I chose, what I chose against, and what it costs.

### Data pipeline

| Choice | Instead of | Why | What it costs |
|---|---|---|---|
| **Polling every minute, incremental by watermark** | Webhooks, CDC, platform events | Works the same for all three sources, including a jobs app that has no events. Easy to replay and reason about. Meets a 5-minute target with room to spare. | Up to a minute of lag. API calls even when nothing changed. Deletes are invisible to a delta query, hence the nightly reconciliation. |
| **No message queue** | Kafka / Service Bus between sources and the DB | We pull at our own pace, so there's nothing to buffer. One less system to run. | If we move to webhooks or CDC, a queue arrives with them. |
| **Our own read model in Postgres** | Querying the source systems live from the screen | 30 execs refreshing would hit Salesforce API limits. The sources can't be joined to each other live. Lets us keep history and soft deletes. | A copy that can be up to 5 minutes old, and a sync pipeline to run and watch. |
| **Watermark captured before fetching, minus a 30 s overlap** | Using the newest timestamp seen | A record changed mid-fetch can't be skipped. Clock skew between us and the source is absorbed. | A few rows are re-read every run; harmless because upserts are idempotent. |
| **Lease lock in a table** | Postgres advisory lock, or relying on the scheduler | Works on any SQL database, including SQLite in tests. A crashed run's lock expires (TTL). | A crashed run blocks syncing until the TTL (5 min) passes. |
| **Quarantine bad records and carry on** | Fail the whole run | One broken record can't freeze the dashboard. | Quarantined records are missing from the numbers until fixed; the Operations page shows how many. |
| **Reconcile deletes nightly, refuse to delete over 50%** | Hourly full scans | Full ID scans are the expensive call. A bad response can't wipe the table. | A deleted deal can count for up to a day. |

### Data model and metrics

| Choice | Instead of | Why | What it costs |
|---|---|---|---|
| **Metrics as SQL views, computed on read** | Stored or pre-aggregated tables | One definition used by the screen, the chatbot and a BI tool. Nothing to go stale. "Late" is always correct the second a deadline passes. | Every page load recomputes. Fine at this size; at millions of rows I'd move to materialized views refreshed after each sync. |
| **"Late" computed from `sla_deadline`, never stored** | An `is_late` column set by the sync | A stored flag goes stale the moment no sync runs. | The view has to do date maths each time. |
| **`(source, source_id)` unique; newer copy wins** | Inserting rows as they come | Replays and overlaps can't create duplicates; out-of-order copies can't overwrite newer data. | Relies on the source's modified timestamp being honest. |
| **Soft deletes (`deleted_at`)** | Hard deletes | Keeps history and makes a wrong reconciliation reversible. | Every query must filter `deleted_at IS NULL`; the views do it so callers don't have to. |
| **Only confirmed account links count toward revenue at risk** | Counting pending matches too | A wrong auto-match would show an exec risk that isn't real. | The headline number is understated until someone reviews matches. The card shows the gap ("+$X more if confirmed"). |
| **Match by stored ID, then email domain, then name; 95+ auto, 75–94 review** | Fuzzy-matching everything automatically | Mistakes are expensive and the review queue is small. People's decisions always win. | Someone has to work the review queue. Name matching is simple (normalised name similarity), so odd names need a person. |
| **Daily snapshots, today's row overwritten each cycle** | A snapshot job at midnight | Nothing breaks if the midnight run is missed. | Only one point per day. Revenue-at-risk history before the first snapshot can't be rebuilt without Salesforce opportunity history. Late-job history can be rebuilt from timestamps. |

### Hosting and front end

| Choice | Instead of | Why | What it costs |
|---|---|---|---|
| **Vercel (serverless Python) + Neon Postgres, free plans** | Azure Container Apps + Azure Database for PostgreSQL | Free, no credit card, deploys from GitHub in seconds: right for a demo. | Vercel's free plan schedules only once a day, so the minute-by-minute sync runs while a page is open (Live mode). Cold starts. One build at a time. |
| **Fake sources inside the same app** | Separate mock services | One deploy, nothing extra to host. The sync still talks real HTTP (status codes, paging, auth) and real SQL, so it can't tell. | Doesn't exercise network failures between hosts. The simulated IFS API is illustrative. |
| **Plain HTML + JavaScript pages** | React, or the company's BI tool | No build step, fast to change. The views are plain SQL, so a BI tool in DirectQuery mode can sit on them unchanged. | No component reuse or client-side routing; fine for three pages. |

### Chatbot

| Choice | Instead of | Why | What it costs |
|---|---|---|---|
| **Fixed tools over the views, plus a guarded SQL escape hatch** | Free text-to-SQL only | Most questions hit tested, business-rule-correct tools. SQL covers the long tail. | The SQL tool needs layered guards, and its answers are only as good as the model's SQL. |
| **Own loop on the Messages API, inside the app** | Managed Agents, where Anthropic hosts the loop | The tools need the dashboard database, which lives next to the app. Full control over limits and logging. No beta dependency. | We maintain the loop, retries and limits ourselves. |
| **Haiku 5.5 at low effort** | Sonnet or Opus | A fraction of a cent per question; the work is lookups and summarising. | Weaker at multi-step analysis and tricky SQL. Switching models is one setting. |
| **Stateless, history sent by the browser** | Server-side conversation store | Nothing to store or secure, and it fits serverless. | Conversations vanish on refresh, and a client could send fake history (it only affects its own answers). |
| **Whole answer at once** | Streaming tokens | Simpler, and answers are short. | A few seconds of "Looking it up…" with no partial text. |

## Limitations

### Not built (would be in production)

- **Login and access.** No Entra ID. Every page and endpoint is open, including the
  ones that change state: `/api/cycle`, the chaos controls and review decisions.
  Only reset can require `ADMIN_KEY`. In production: Entra ID sign-in (built-in auth on App
  Service / Container Apps, or MSAL), an "Exec Viewer" role for the 30 people, and the
  operations and review pages behind separate roles.
- **The BI tool.** The case uses the company's BI tool in DirectQuery mode over these views.
  This repo's pages stand in for it.
- **A real scheduler.** On the demo host, syncing every minute depends on someone having
  a page open. In production: a scheduled container job, or `python -m app.worker`, every minute.
- **Alerting.** `/health/freshness` returns 503 when stale, and a GitHub Actions workflow
  can poll it, but there's no paging or on-call.
- **Chatbot hardening:**
  - no rate limit or per-user cost cap on `/api/ask`
  - no eval set of real exec questions with known answers
  - token cost per question is logged but not totalled
  - no row-level security tied to who is asking

### Simplifications in the logic

- **Won vs lost** is read from the stage name (`Closed Won`). Real Salesforce also has an
  `IsWon` flag, which would be safer with custom stages.
- **"On track"** means open and not caught by the risk rule. The rule covers only Renewal
  and Upsell deals, so a New Business deal on an account with late jobs shows as on track.
- **Revenue at risk counts each deal once,** however many late jobs it has. A deal on an
  account matched to two service customers counts once.
- **The late threshold (48h) is global.** Real SLAs differ by contract and priority.
- **One currency.** Amounts are assumed to be USD; there's no FX conversion.
- **Times are UTC** in the database. The page shows local time for job deadlines only.
- **The SQL guard's deny-list is strict:** a query containing a word like `set` or
  `update` anywhere, even inside a string, is rejected. That's safe, but it can refuse
  an innocent query.

### Demo environment

- **The source systems are simulated.** Salesforce's API shapes are close to the real
  thing; IFS Cloud's OData fields are illustrative, modelled on public docs.
- **Data seeded before the close-date fix** has future close dates on some closed deals.
  Operations → Reset reseeds with the fix (it wipes the demo data).
- **Neon free tier** sleeps when idle, so the first request after a quiet spell is slow.
- **Single region** (Vercel `iad1`, Neon `us-east-1`); no failover.

## Swapping in a real source

Salesforce is the easiest: a free **Developer Edition** org has the real REST API. Add a
custom field `Business_Unit__c` on Account, then set `SALESFORCE_BASE_URL` to the org's
instance URL and `SALESFORCE_TOKEN` to an access token. The same client and sync code
run unchanged.

## Layout

```
app/
  sources/        the outside world: models, mock APIs, simulator
  sync/           clients (HTTP + SQL), feeds (validation + mapping), engine (lock, watermark, upsert, reconcile)
  models.py       dashboard tables        views.py     metrics as SQL views
  matching.py     account matching        metrics.py   reads for the screens
  snapshots.py    daily history + rebuild cycle.py     one pipeline pass
  assistant.py    the chatbot: tools + guarded SQL + loop
  worker.py       the scheduler           main.py      API + pages
  static/         index.html (exec), review.html, ops.html
tests/            78 tests; run on SQLite by default, Postgres with TEST_POSTGRES_URL
```
