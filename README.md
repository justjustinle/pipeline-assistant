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
pytest -q                              # 71 tests, no API key needed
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
| 30 execs, read-only, Entra ID | **Not built.** See "What's not real" | |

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

A chat box on `/` answers questions like *"what's the biggest deal at risk and why?"* or
*"which customers have the most late jobs?"*. It runs on **Claude Haiku 5.5**
(`claude-haiku-5-5`, effort `low`) because it's cheap and a demo doesn't need more. Set
`ASSISTANT_MODEL` to use another model. To turn it on, set `ANTHROPIC_API_KEY`. Without
a key, the box says it's off and `/api/ask` returns 503.

**The rule that matters:** the model never produces a number on its own. It calls tools,
and the tools read the **same SQL views the screen reads**, so the chat and the cards
can't disagree. Under each answer, a "How I got this" section lists every lookup the
model made, plus the trace ID that appears in the logs.

| Tool | Reads | For |
|---|---|---|
| `get_business_summary` | `v_business_summary` | the two cards |
| `list_deals_at_risk` | `v_deals_at_risk` | the table, filtered by business / confirmed vs pending |
| `explain_deal` | `v_late_job_links` | why one deal is at risk: which late jobs, which link, what score |
| `search_accounts` | accounts, links, `v_jobs` | "what's going on with Contoso?" across all three systems |
| `get_data_freshness` | `sync_state` | "is this up to date?" |
| `get_metric_history` | `metric_snapshots` | "is it getting better?" |
| `run_sql` | allow-listed views and tables | anything the fixed tools don't cover |

**Guard rails on `run_sql`:**
- SELECT/WITH only, one statement, no comments, a deny-list of write and system words
- only allow-listed tables
- wrapped as a subquery, which also makes data-modifying CTEs invalid
- a read-only transaction with a 3s timeout on Postgres, or `query_only` on SQLite
- 50-row cap

**Other limits:**
- At most 6 steps per question.
- Tool errors go back to the model so it can fix its query. They don't crash the request.
- Refusals and `max_tokens` stops get handled.

Tests use a scripted fake Claude (`tests/test_assistant.py`), so CI needs no key.

What I'd add for production:
- Entra ID identity passed through to row-level rules
- an eval set of real exec questions with known answers from the views
- logging of token cost per question

## What's not real, and what I'd say about it

- **Login.** No Entra ID here. In production: Entra ID sign-in (App Service / Container Apps
  built-in auth, or MSAL), one app role "Exec Viewer" for the 30 people, read-only by
  construction because the screen only reads views.
- **The BI tool.** The case picks the company's BI tool in DirectQuery mode over these views.
  This repo's pages stand in for it. The views are plain SQL, so a BI tool can query them
  as they are.
- **Scheduling on the demo host.** Vercel's free plan can only schedule once a day, so the
  minute-by-minute sync runs while a page is open (Live mode), and the nightly
  reconciliation runs from Vercel Cron. In production: a scheduled container job (or the
  `app.worker` process) every minute.
- **IFS Cloud's API.** Modelled on its OData projections from public docs; field names are
  illustrative. Salesforce's shapes are close to the real thing.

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
tests/            71 tests; run on SQLite by default, Postgres with TEST_POSTGRES_URL
```
