# Pipeline assistant

A small, production-shaped app: it syncs deals from the **HubSpot CRM API** into **Postgres**,
serves pipeline numbers through a **FastAPI** backend, and puts an **LLM assistant with
read-only tools** on top. Built to run on **Azure Container Apps** with **Key Vault**,
**managed identity**, **App Insights** and **CI/CD**.

```
HubSpot API ──(scheduled sync job: paginate, back off, upsert)──▶ Postgres read model
                                                                     │
                     user ──▶ FastAPI ──▶ /pipeline/summary, /deals/stalled  (code does the maths)
                                    └──▶ /ask ──▶ LLM ⇄ read-only tools (scoped to the user)
                                                      └─▶ answer + deal IDs + model + as_of + trace_id
```

## Design decisions (and the trade-off for each)

| Decision | Choice | Why / trade-off |
| --- | --- | --- |
| How data arrives | Scheduled sync every 15 min (Container Apps job) | Simple and replayable. Trade-off: up to 15 min stale. Next step: HubSpot webhooks for freshness, keep the sync as a safety net |
| Duplicates and replays | Upsert on HubSpot ID; ignore older copies | A retried or repeated sync can't corrupt data |
| API limits and outages | Cursor pagination, honour `Retry-After`, exponential back-off; 4xx not retried | Survives rate limits; a bad token fails fast and loudly |
| Storage | Postgres, raw payload kept as JSON | Joins and reporting; raw copy lets us replay if parsing changes |
| Freshness is visible | Every sync recorded; every answer returns `as_of` | Users can see how old the number is; failed syncs don't count as fresh |
| Numbers | Calculated in `metrics.py`, never by the model | The model explains numbers, it can't invent them |
| Permissions | Owner scope forced onto every tool call in code | The model can't widen access by asking. Prompts steer; permissions enforce |
| Tools | Three read-only tools, allowlisted; unknown tools refused | No write or free-form query tool in v1 |
| Agent loop | ReAct-style, max 5 steps | Handles dependent lookups; step limit stops runaway cost |
| Traceability | One trace ID per request on every log line, returned to the client | A "this is wrong" report can be traced to the exact model and tool calls |
| AI outage | `/ask` returns 503; dashboard endpoints keep working | AI is an add-on, not a single point of failure |
| Secrets | Key Vault, read by managed identity | No secrets in code, config or GitHub |
| Deploy | GitHub Actions: test, build in ACR, roll the app; OIDC login | No Azure password stored in GitHub; rollback = activate previous revision |

## Run it locally (10 minutes)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q                                  # 16 tests
cp .env.example .env                       # leave HUBSPOT_TOKEN empty = sample data
uvicorn app.main:app --reload
curl -X POST localhost:8000/sync           # loads 12 sample deals
curl localhost:8000/pipeline/summary
curl "localhost:8000/deals/stalled?days=14" -H "X-Owner-Id: 101"
# with ANTHROPIC_API_KEY set in .env:
curl -X POST localhost:8000/ask -H "content-type: application/json" -H "X-Owner-Id: 101" \
  -d '{"question":"Which of my deals have gone quiet, and what are they worth?"}'
```

Open http://localhost:8000/docs for the interactive API docs.

**Real HubSpot data:** create a free HubSpot account, add a few deals, then create a
private app (Settings > Integrations > Private Apps) with only the `crm.objects.deals.read`
scope. Put its token in `HUBSPOT_TOKEN`. Least privilege: the app can read deals and nothing else.

## Saturday: deploy to Azure (quick path, about 2 hours)

Uses the Azure CLI (`az`). Names below assume the prefix `pipeline-jl`; change if taken.

**1. First deploy (SQLite inside the container, fine for a first look)**

```bash
az login
az group create -n rg-pipeline-jl -l uksouth
az containerapp up -n ca-pipeline-jl -g rg-pipeline-jl -l uksouth \
  --source . --ingress external --target-port 8000
```

It prints a URL. Try `/health`, `POST /sync`, `/pipeline/summary`.

**2. Key Vault + managed identity (no secrets in config)**

```bash
az keyvault create -n kv-pipeline-jl -g rg-pipeline-jl --enable-rbac-authorization true
KV_ID=$(az keyvault show -n kv-pipeline-jl --query id -o tsv)
ME=$(az ad signed-in-user show --query id -o tsv)
az role assignment create --assignee $ME --role "Key Vault Secrets Officer" --scope $KV_ID
az keyvault secret set --vault-name kv-pipeline-jl -n anthropic-api-key --value "<your key>"

az containerapp identity assign -n ca-pipeline-jl -g rg-pipeline-jl --system-assigned
APP_PRINCIPAL=$(az containerapp show -n ca-pipeline-jl -g rg-pipeline-jl --query identity.principalId -o tsv)
az role assignment create --assignee $APP_PRINCIPAL --role "Key Vault Secrets User" --scope $KV_ID

az containerapp secret set -n ca-pipeline-jl -g rg-pipeline-jl \
  --secrets "anthropic-key=keyvaultref:https://kv-pipeline-jl.vault.azure.net/secrets/anthropic-api-key,identityref:system"
az containerapp update -n ca-pipeline-jl -g rg-pipeline-jl \
  --set-env-vars ANTHROPIC_API_KEY=secretref:anthropic-key
```

Role assignments can take a few minutes to apply. If the secret fails to load, wait and retry.
Repeat for `hubspot-token` and `admin-key` the same way.

**3. CI/CD from GitHub with OIDC (no stored password)**

```bash
APP_ID=$(az ad app create --display-name gh-pipeline-assistant --query appId -o tsv)
az ad sp create --id $APP_ID
az ad app federated-credential create --id $APP_ID --parameters '{
  "name": "main", "issuer": "https://token.actions.githubusercontent.com",
  "subject": "repo:<github-user>/<repo>:ref:refs/heads/main",
  "audiences": ["api://AzureADTokenExchange"]}'
az role assignment create --assignee $APP_ID --role Contributor \
  --scope $(az group show -n rg-pipeline-jl --query id -o tsv)
```

In the GitHub repo, Settings > Secrets and variables > Actions > **Variables**, add:
`AZURE_CLIENT_ID` ($APP_ID), `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`,
`ACR_NAME` (`az acr list -g rg-pipeline-jl --query [0].name -o tsv`),
`APP_NAME` (ca-pipeline-jl), `RESOURCE_GROUP` (rg-pipeline-jl). Push to main and watch it deploy.

**4. Monitoring and a deliberate incident**

Logs from the container go to Log Analytics (Container App > Monitoring > Logs).
Break something on purpose: set `HUBSPOT_TOKEN` to a wrong value and call `POST /sync`.
You'll see a 401, a failed sync run, and the trace ID. Write a five-line incident note:
what failed, how you saw it, cause, fix, what would alert you next time.

**5. Clean up when done:** `az group delete -n rg-pipeline-jl` stops all charges.

## Stretch: the same setup in Terraform

`infra/` defines everything above plus Postgres Flexible Server, App Insights and the
scheduled sync job. It hasn't been run against Azure yet, so expect to fix a detail on
the first `terraform plan`. That debugging is good interview material too.

```bash
cd infra && terraform init && terraform plan -var subscription_id=<id>
```

## What I'd do next (v2)

- Real sign-in with Entra ID; map the user to their HubSpot owner ID server-side (the `X-Owner-Id` header is a stand-in)
- HubSpot webhooks with signature checks for near real-time updates
- Alembic migrations instead of `create_all`
- An eval set of real questions with known answers, run in CI as a release gate
- A thumbs-down button that saves the trace ID
