# Deploying the API layer

> See `README.md` for what this system does, its known limitations,
> and the roadmap — this file is deployment and verification steps
> only.

`api/app.py` is a FastAPI wrapper around the existing pipeline and
query functions — everything in `pipeline/orchestrator.py` and
`storage/repository.py` is unchanged; this just exposes it over HTTP
so a separate frontend (e.g. hosted on Netlify) can call it.

## Local development

```bash
pip install -r requirements.txt
python main.py init-db
export API_ACCESS_TOKEN=dev-token
export ALLOWED_ORIGINS=http://localhost:3000
uvicorn api.app:app --reload
```

Visit `http://127.0.0.1:8000/docs` for interactive API docs (Swagger
UI, generated automatically from `api/models.py` — genuinely useful
for whoever builds the frontend, or for testing by hand without
Postman).

## Deploying to Railway — detailed walkthrough

### Step 1: Get the code onto GitHub

```bash
cd supplier_intel
git init
git add .
git commit -m "Initial commit"
```
Create a private repo on GitHub, then:
```bash
git remote add origin https://github.com/<you>/supplier_intel.git
git push -u origin main
```

### Step 2: Create the Railway project

1. railway.app → New Project → "Deploy from GitHub repo" → pick the repo.
2. Railway auto-detects Python from `requirements.txt` — no `Procfile` needed if you set the start command in Step 5.
3. Railway's default builder for this repo is **Railpack** (not the older Nixpacks — a `nixpacks.toml` at the repo root is silently ignored under Railpack, confirmed the hard way). `pip install -r requirements.txt` alone installs the `playwright` Python package but not the actual browser binary `collection.SiteCollector` needs. Railpack's own build log names the fix directly: set the env var `RAILPACK_PYTHON_PLAYWRIGHT_INSTALL=1` (Step 4 below) and it downloads Chromium during the build automatically. Without this, Collection Service fails on first *use*, not at build time — a silent trap if you don't check for it. Adds real build time (~1-2 min) and image size (~300MB) — expected, not a build error. Confirm it worked by checking build logs for `chromium` download lines.

### Step 3: Add persistent storage

1. In the service → **Settings → Volumes → New Volume**.
2. Mount path: `/data`.
3. Without this step, everything works right up until the next deploy, when the whole database silently vanishes — Railway's filesystem is otherwise ephemeral. This is the single most important step to not skip.

### Step 4: Environment variables

Service → **Variables** → add each of these:

| Variable | Value | Required? |
|---|---|---|
| `SUPPLIER_INTEL_DB_PATH` | `/data/suppliers.db` | Yes |
| `RAILWAY_RUN_UID` | `0` | Yes — volumes mount as root; without this a non-root container gets a permission error writing to `/data` |
| `API_ACCESS_TOKEN` | a long random string (`openssl rand -hex 32`) | Yes — API refuses all requests without it |
| `ALLOWED_ORIGINS` | `https://your-frontend.netlify.app` | Yes, once you have a frontend |
| `APIFY_TOKEN`, `QICHACHA_API_KEY`, `QICHACHA_SECRET_KEY`, `SERPAPI_KEY`, `OPENAI_API_KEY`, `GOOGLE_PLACES_API_KEY`, `AMAP_API_KEY` | your real keys | Only for the integrations you actually want live — anything left unset is skipped gracefully everywhere in this codebase, never silently broken |
| `COLLECTION_ARTIFACTS_DIR` | `/data/collection` | Yes, once you use Collection Service — same reasoning as `SUPPLIER_INTEL_DB_PATH`: only `/data` survives a redeploy, and `config.settings.DATA_DIR` itself has no env override, so Collection Service's HTML/screenshot artifacts are silently wiped on every deploy without this |
| `RAILPACK_PYTHON_PLAYWRIGHT_INSTALL` | `1` | Yes, once you use Collection Service — this is the actual mechanism that downloads the Chromium binary during build under Railway's Railpack builder (see Step 2 above). Without it, `playwright` (the Python package) installs fine but Collection Service fails at runtime with no browser to launch. |
| `WEBSHARE_PROXY_USERNAME`, `WEBSHARE_PROXY_PASSWORD` | your Webshare proxy credentials | Only if you want Collection Service routed through a rotating proxy — unset means direct connection (`COLLECTION_PROXY_PROVIDER=none`, the default) |
| `COLLECTION_PROXY_PROVIDER` | `webshare` | Only to actually enable the proxy above — Webshare is the only provider implemented so far (see `collection/proxy_provider.py`) |
| `COLLECTION_PAGE_TIMEOUT_MS`, `COLLECTION_JOB_MAX_SECONDS`, `COLLECTION_MAX_CONCURRENT_JOBS` | defaults are `25000`, `1200`, `1` | No — sensible defaults; only override if you've confirmed a `collect --pending` batch needs a different budget |

**Memory**: headless Chromium needs real headroom — a `collect`/`POST /collection/jobs` call that OOMs is a memory-plan problem, not a code bug. Recommend at least a 1GB Railway plan before relying on Collection Service at any real volume.

### Step 5: Start command

Service → **Settings → Deploy → Start Command**:

```
uvicorn api.app:app --host 0.0.0.0 --port $PORT
```

Railway injects `$PORT` automatically — don't hardcode a port number.

### Step 6: Deploy and verify

Railway deploys on push automatically once connected. Watch the build logs for:

```
Applied schema migration v8: pipeline_jobs table ...
INFO:     Uvicorn running on http://0.0.0.0:xxxx
```

That confirms the volume is writable and the app started. Then:

```bash
curl https://<your-app>.up.railway.app/health
# {"status":"ok"}
```

If that doesn't return immediately, check Railway's logs before anything else — a missing `RAILWAY_RUN_UID=0` shows up here as a database-write permission error on first request.

## Verifying every integration actually works

`doctor --live` exists specifically for this — not "is a key present," but "does it actually work." Run it against the deployed environment (Railway's own shell, via the project dashboard's "Connect" → shell, so it has real access to the volume and env vars):

```bash
python main.py doctor --live
```

It makes one minimal real call per configured integration and reports:

- **pass** — genuinely works
- **fail** — configured but broken (bad key, expired token, IP blocked) — shown with a specific reason
- **skipped** — not configured at all, not an error

It exits non-zero if anything failed, so it's safe to wire into a CI health check later. Cost is minimal by design (one account-info call for Apify, one tiny completion for OpenAI, etc.) but not zero — don't loop it.

**What it already found, before you've even deployed anywhere:** HKTDC, ImportYeti, and several exhibition-directory sources return HTTP 403 from this environment's IP — likely anti-bot blocking of datacenter traffic. Railway's IPs are datacenter IPs too, so expect these specific sources to keep failing there unless you add a residential/rotating proxy (Bright Data, Smartproxy) in front of them. This isn't a bug to fix in the code — it's a real, disclosed limitation of scraping those particular sites from any cloud host.

### Manual smoke test, end to end

```bash
TOKEN=<your API_ACCESS_TOKEN>
URL=https://<your-app>.up.railway.app

curl $URL/health

curl -H "Authorization: Bearer $TOKEN" "$URL/suppliers/search?product=wheel"

curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"query":"wheel bearings","run_capability_extraction":false}' \
  $URL/pipeline/jobs
# note the "id" in the response, then:

curl -H "Authorization: Bearer $TOKEN" "$URL/pipeline/jobs/<id>"
# poll every few seconds until "status": "completed"

# Collection Service -- pick a real supplier id that has a domain on file first
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"supplier_id": 1}' \
  $URL/collection/jobs
# poll the returned job id the same way; check collection_runs/artifacts_dir once complete
```

### Running the test suite against the deployed environment

The 674 automated tests all run against a temporary local SQLite file, not your production database — safe to run anywhere, including in a Railway shell, without touching real data:

```bash
python -m pytest -q
```

A green run here confirms the *logic* is correct. It does not confirm the *live* integrations work — that's what `doctor --live` is for. You need both: tests prove the code is right, `doctor --live` proves the deployed environment is configured right.

## Wiring up a Netlify frontend

The frontend calls the Railway API directly over HTTPS — Netlify
itself never runs any of this Python code. Every request needs:

```
Authorization: Bearer <API_ACCESS_TOKEN>
```

Production API: `https://supplierintel-production.up.railway.app`.
The direct form webhook below uses its own Netlify JWS authentication instead of
Authorization. Configure `NETLIFY_FORM_WEBHOOK_SECRET` (mandatory) and optionally
`NETLIFY_FORM_NAMES` (comma-separated; default `sourcing-brief`) on Railway after merge.
See [form intake setup](docs/FORM_EMAIL_INTAKE.md#post-merge-setup-saiclaude-applies-not-performed-by-this-pr)
for the exact outgoing hook body and rollout steps.

Core endpoints:

| Method | Path | Purpose |
|---|---|---|
| GET | `/suppliers/search` | The main query — `product`, `require` (repeatable), `manufacturers_only`, `country`, `min_score` |
| GET | `/suppliers/{id}` | Full detail incl. matched capabilities |
| POST | `/pipeline/jobs` | Trigger a pipeline run — returns immediately with a job id |
| POST | `/pipeline/enrichment-jobs` | Trigger find-websites/extract-capabilities/verify-facilities across every existing supplier needing it |
| POST | `/collection/jobs` | Trigger Collection Service (real headless browser) against one supplier or a batch — same job/poll pattern |
| POST | `/verification/jobs` | Trigger Verification Service (AI cross-check, `ai_confidence_score`) against one supplier or a batch |
| POST | `/discovery/jobs` | Trigger Discovery Service — AI-assisted supplier search, grounded entirely in real SerpAPI results |
| POST | `/suppliers/{id}/reverify` | Re-collect then re-verify one already-known supplier — changes append to its change log, never silently overwritten |
| GET | `/suppliers/{id}/verification-history` | Every verification_ai run for one supplier, newest first |
| GET | `/suppliers/{id}/change-log` | Every field-level change collection/verification_ai have made to one supplier, newest first |
| GET | `/pipeline/jobs/{id}` | Poll job status (`queued` -> `running` -> `completed`/`failed`) — shared by every job type above |
| GET | `/export/csv` | Download results as CSV |
| GET | `/export/excel` | Download results as `.xlsx`, with contact/address enrichment columns CSV omits |
| POST | `/customers/form-webhook` | Public Netlify outgoing submission intake; HS256 JWS required, no API bearer token; review cards or blank-only existing-enquiry updates |
| GET | `/health` | No auth — for uptime checks |
| POST | `/suppliers/{id}/public-pass` | Issue (or, with `regenerate: true`, reissue) a supplier's public "Verified" pass token |
| GET | `/suppliers/{id}/public-pass` | Current pass status for one supplier — token, share URL, created/revoked timestamps |
| DELETE | `/suppliers/{id}/public-pass` | Revoke a pass (the public page 404s; the token is kept, so Reinstating from the UI restores the same link) |
| GET | `/public/suppliers/{token}` | No auth — the curated public profile a scanned QR code or share link resolves to |
| GET | `/public/suppliers/{token}/qr.png` | No auth — QR code PNG for the same token, generated on the fly, not stored |

`POST /pipeline/jobs` returns immediately (202) because a full run
with capability extraction can take minutes — the frontend should
poll `GET /pipeline/jobs/{id}` every few seconds until `status` is
`completed` or `failed`, not wait on the original request.

## Known limitation, disclosed rather than hidden

Job execution runs in-process via FastAPI's `BackgroundTasks`, not a
real task queue. This is fine for a single Railway instance. If this
ever needs to run across multiple replicas, `BackgroundTasks` breaks
silently — a job created on instance A will never run if instance B
is the one that happens to poll for it. `storage.repository`'s
`pipeline_jobs` methods are the thing to replace with a real queue
(Celery + Redis, or Railway's own queue primitives) if that need
arises; nothing else in the API needs to change.

## RFQ mailbox configuration

Use a dedicated procurement mailbox rather than a personal mailbox. SMTP
submission uses STARTTLS on 587 or implicit TLS on 465; IMAP uses TLS. Gmail
and similar providers may require an app password. Credentials belong in
server environment variables, never frontend settings. `/rfq/status` reports
readiness and missing variable names, never passwords. These settings are
optional and do not affect `missing_api_keys()`.

| Environment variable | Default / purpose |
|---|---|
| `RFQ_SEND_ENABLED` | `false`; explicit delivery switch |
| `RFQ_DAILY_SEND_LIMIT` | `25`; rolling 24-hour cap across campaigns |
| `RFQ_SEND_DELAY_SECONDS` | `45`; spacing plus jitter |
| `RFQ_SEND_JOB_MAX_SECONDS` | `900`; send-job wall-clock budget |
| `RFQ_SMTP_HOST` | SMTP hostname; required to send |
| `RFQ_SMTP_PORT` | `587`; STARTTLS, or `465` for SSL |
| `RFQ_IMAP_HOST` | IMAP hostname |
| `RFQ_IMAP_PORT` | `993` |
| `RFQ_IMAP_FOLDER` | `INBOX` |
| `RFQ_EMAIL_USER` | Mailbox login |
| `RFQ_EMAIL_PASSWORD` | Mailbox password / app password; secret |
| `RFQ_FROM_ADDRESS` | Sender email address |
| `RFQ_BUYER_COMPANY` | Required buyer company |
| `RFQ_BUYER_NAME` | Required buyer name |
| `RFQ_BUYER_ADDRESS` | Required postal address |

Migration v34 creates campaigns, outbound messages, replies, quote tiers and
suppressions. Email sends reserve a database slot before SMTP; rows stuck in
`sending` consume capacity until reviewed by a human and are never retried.
The send semaphore is process-wide; database claims and the cap remain atomic
across processes. Long operations retain the existing single-instance
BackgroundTasks limitations. Check delivery before manually resolving an
ambiguous SMTP failure or interrupted send.

All RFQ endpoints require the same API bearer token as other private endpoints.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/rfq/status` | Readiness, remaining cap, interrupted sends |
| POST | `/rfq/check` | SMTP and IMAP login test from the server; sends nothing |
| GET | `/rfq/replies/pending` | Replies awaiting an agent read (`RFQ_QUOTE_PARSER=agent`) or a failed parse |
| POST | `/rfq/replies/{id}/quotes` | Submit agent-read quote candidates; validated against the reply before storing |
| POST | `/rfq/campaigns` | Create campaign and draft shortlisted suppliers |
| GET | `/rfq/campaigns` | List campaigns |
| GET | `/rfq/campaigns/{id}` | Campaign, messages and readable replies |
| PATCH | `/rfq/messages/{id}` | Edit subject, body or recipient of a draft |
| POST | `/rfq/campaigns/{id}/approve` | Approve email drafts; optional `message_ids` |
| POST | `/rfq/campaigns/{id}/send` | 202 background job; optional `limit` |
| POST | `/rfq/poll` | 202 inbox job; `since_days=14`, `limit=200` |
| POST | `/rfq/messages/{id}/mark-sent` | Human confirms assisted message sent |
| POST | `/rfq/messages/{id}/reply` | Paste reply as `text` and parse quote candidates |
| POST | `/rfq/campaigns/{id}/followups` | Draft unanswered follow-ups; `after_days=3` |
| GET | `/rfq/campaigns/{id}/compare` | Quote groups and unanswered messages |

Campaign creation accepts `title`, `product`, optional `product_zh`,
`specification`, `quantity`, `unit`, `target_incoterm`, `destination`,
`required_certifications` (array), `quote_deadline`, plus drafting options:
`supplier_ids` or `query`, `limit` (25), `channels`, and `all_channels` (false).
Default routing picks the first usable email / Alibaba / Made-in-China /
WhatsApp / WeChat / contact form route. Marketplace profile URLs are preferred;
otherwise assisted marketplace search links are provided.

CLI commands: `rfq create`, `list`, `show`, `approve`, `send`, `followups`,
`poll`, `reply`, `mark-sent`, `compare`, `check`, `test-email --to ADDRESS`.
`send` prints recipients and remaining cap and requires confirmation unless
`--yes`. `check` performs SMTP/IMAP logins without sending. `test-email` uses
the same sending enablement, buyer identity, MX, suppression and cap gates.
Follow-ups remain drafts until separately approved. Opt-outs (`unsubscribe`,
`退订`) and bounces suppress the recipient and bypass quote parsing.
No automated account interactions are used for assisted channels.


## Phone status and the optional second customer mailbox

The production frontend remains `frontend/index.html` (Netlify, no build step).
Railway stores the Status tab content; it remains available with the laptop off.
Schema migrations 42 and 43 run idempotently on startup, on both new and existing
SQLite databases. The Status endpoints use the existing fail-closed bearer token:

- `GET /status/{doc_id}`: current Markdown, author and timestamp; 404 when absent.
- `PUT /status/{doc_id}`: `content_md`, `updated_by`, `expected_updated_at` (explicit
  null on first creation). A stale timestamp returns 409; UTF-8 content is bounded
  to 200 KiB. Each successful save appends a full snapshot atomically.
- `GET /status/{doc_id}/versions`: latest 20 timestamps and authors, newest first.
  Full snapshots remain in SQLite for recovery; no deletion or pruning occurs.

After deployment, Sai or Claude should seed the document once from PowerShell:

```powershell
python scripts/push_status.py "C:\Users\HP\OneDrive\IK ENG Status\IK ENG - Live status.md" --doc live --by Sai
```

The script uses `SUPPLIER_INTEL_API_URL` (production by default) and
`SUPPLIER_INTEL_API_TOKEN` / `API_ACCESS_TOKEN`, or the linked Railway CLI token
lookup, just like `si.py`. It reads the current version before PUT and refuses a
concurrent edit. It never prints the token. The phone tab reads `live`, escapes
all HTML, offers raw Markdown copying and keeps a conflicting edit in the
textarea until the user chooses Reload or Cancel.

The existing `RFQ_ZOHO_*` configuration and `RFQ_FROM_ADDRESS` still select
`sai@ikeng.online`. The independent second account uses:

| Variable | Value / purpose |
|---|---|
| `CUSTOMER_ZOHO_REGION` | `eu` (default), the account's Zoho data centre |
| `CUSTOMER_ZOHO_ADDRESS` | `sai@ikeng.co.uk` (default) |
| `CUSTOMER_ZOHO_ACCOUNT_ID` | Numeric ID verified against that Zoho account |
| `CUSTOMER_ZOHO_CLIENT_ID` | Second account's OAuth Self Client ID |
| `CUSTOMER_ZOHO_CLIENT_SECRET` | Second account's OAuth client secret |
| `CUSTOMER_ZOHO_REFRESH_TOKEN` | Second account's refresh token |

Missing/incomplete second-account credentials skip that mailbox without a
startup error. A failed poll for one account does not prevent the other account
from being read; `/customers/poll` reports `mailbox_errors` by address only.
Both manual polling and the existing background worker use the same service.
Inbound Message-ID / fallback hash deduplication is shared across accounts.
Cards and customer activity retain mailbox attribution. Old rows with no mailbox
continue to mean the original `RFQ_FROM_ADDRESS` account.

No connect helper was present in the tracked repository at implementation time;
`scripts/zoho_connect.py` provides the interactive Self Client flow for both
accounts. **Sai must run it himself; it has not been run as part of this change.**
First run `railway login` and `railway link` in the checkout, selecting the correct
production project/service/environment, then:

```powershell
python scripts/zoho_connect.py --mailbox customer --region eu
```

Follow the numbered instructions in the terminal. Sign into the **ikeng.co.uk**
Zoho account, create/open a Self Client in the EU API Console and generate a
fresh code with these scopes:

```text
ZohoMail.accounts.READ,ZohoMail.folders.READ,ZohoMail.messages.READ,ZohoMail.messages.CREATE
```

The helper hides credential input, verifies the primary email/account ID, and
asks for `SAVE` before writing only the selected variable namespace. Values go
to the Railway CLI through stdin, never command arguments or logs. Writes use
`--skip-deploys`; redeploy once after all variables are saved. It sends no email.
If the existing online account's grant lacks `ZohoMail.folders.READ`, run the
same helper with `--mailbox rfq --region <its-current-region>` to reauthorize it;
without Sent access its customer sends are blocked and reply status is unknown.

Cards show the source mailbox and whether a later Sent message matches the
thread ID, or recipient plus normalized reply subject. These flags refresh on
each poll, including existing pending cards. A failed Sent check is shown as
unknown rather than claiming there has been no reply. Incoming supplier/bulk
filtering is unchanged; existing supplier cards still get their Sent check.

`Draft reply` creates a customer/enquiry if necessary and a draft tied to the
card's mailbox. The user must review, approve, then explicitly Send through the
existing `/customers/messages/{id}/approve` and `/send` endpoints. Nothing sends
from polling, draft creation, conversion, authorization or background work.
An unavailable original account never falls back to another sender.

Before each Zoho customer send, the application paginates that mailbox's Sent
folder, counts all messages sent during the current Europe/London calendar day
(including other tools), refuses at 30 and refuses an exact recipient + subject
already in Sent today. Local accepted sends cover provider indexing delay; a
process lock serializes check/claim/send, with the existing atomic claim and
no automatic retry after ambiguous failures. Sent lookup failures block sends.
This retains the application's documented single-instance limitation. Other
tools can send concurrently after the check; no app can lock an external tool's
mailbox send. The legacy SMTP transport retains its existing local ledger cap.

### Outreach health fields

`GET /health/outreach` is read-only. `last_tick_at` is a Unix timestamp for every
scheduler attempt (including busy/failed attempts); the 24-hour heartbeat warning
uses this field. `heartbeat.at` remains the legacy successful-tick timestamp.
`components` separates status and ISO `last_success_at` from errors;
`component_errors` lists component, last error and actual failure count in 24h.
Planning includes `source`, original `result`, Unix `retry_at`, and status
(`retrying`, `overdue`, `completed`); waiting does not increment failures.
Mailbox `sent` is renamed `sent_30d` (engine events). `sent_today_uk` combines
engine events and confirmed shared-ledger/Sent observations by provider ID;
`metric_source` describes coverage. Existing `cap` is the UK-day effective cap.
Health never fetches live Sent mail; manual mail predating ledger adoption is
visible only after a guarded sender observes it.

All senders must share the same database and `outreach_runtime` ledger. The
`rfq.send_cap.send_with_cap` wrapper reserves transactionally, confirms provider
acceptance, releases explicit rejections, and retains ambiguous outcomes for
human review. It applies regardless of `OUTREACH_SEND_ENABLED`; sj is bounded
at 5/day (possibly lower by policy), sai@ikeng.online at 30/day.

## Deal closer (cloud, schema migration 53)

The FastAPI lifespan starts the review-only DealCloserService on Railway, every
15 minutes (the first tick is after the initial interval). Keep one application replica and
the existing persistent SQLite volume. No laptop process is required.

Environment:
- DEAL_CLOSER_ENABLED=true (default true; false disables the new worker).
- DEAL_CLOSER_INTERVAL_MINUTES=15 (default 15).
- DEAL_CLOSER_DIGEST_TO=sai@ikeng.co.uk (default; internal digest recipient only).
- Existing CUSTOMER_ZOHO_CLIENT_ID, CUSTOMER_ZOHO_CLIENT_SECRET,
  CUSTOMER_ZOHO_REFRESH_TOKEN, CUSTOMER_ZOHO_ACCOUNT_ID, CUSTOMER_ZOHO_REGION,
  CUSTOMER_ZOHO_ADDRESS=sai@ikeng.co.uk must be configured for the customer mailbox.
- Keep existing RFQ_ZOHO_* / RFQ_FROM_ADDRESS=sai@ikeng.online for the other inbox.
- Keep NETLIFY_FORM_WEBHOOK_SECRET and NETLIFY_FORM_NAMES for signed webhook intake.
  CUSTOMER_FORM_SENDERS, if set, must allow the actual website alert sender.

Authenticated endpoints (existing Bearer API token):
- GET /deal-closer/summary: ordered digest text, review groups and counts.
- GET /health/deal-closer: last tick/digest, counts and sanitized errors.
- POST /deal-closer/digest: on-demand internal email (one attempt per UK minute).
- POST /enquiries/{id}/promises: text, due_at (ISO datetime), optional made_on/channel.
- PATCH /promises/{id}: status open|kept|missed|renegotiated, or confirmed=true
  to accept an automatically detected suggestion.
- GET /deal-closer/triage: existing new inbox cards.
- POST /deal-closer/triage/{id}/convert: optional name/title.
- POST /deal-closer/triage/{id}/dismiss.

Website submissions now automatically create/link enquiries. Unknown business mail
stays in triage. Existing customer facts remain in the activity timeline; extraction
only fills empty form fields. Test names starting with the word TEST (including 'TEST ...please ignore') are skipped.
Promise suggestions from email_out and manually logged whatsapp_out activities are
unconfirmed until a human accepts them. No WhatsApp transport is added.

Daily digest slots are 07:30 and 16:30 Europe/London, on the first tick at/after
the slot. Startup catches missed slots from the current UK day only. A durable
attempt marker prevents duplicate sends across restarts/concurrent workers.
An ambiguous/failed send is marked for manual review, never automatically retried;
check Zoho Sent before requesting a new manual digest. digest_sent_at is only set
on confirmed acceptance. Digests use the shared Zoho send-cap ledger.

Supplier chases use three Monday-Friday working days (no bank-holiday calendar),
linked via enquiry rfq_campaign_ids; unlinked campaigns cannot identify an enquiry.
Unsent linked RFQ drafts are also surfaced for review. The worker never approves,
sends or creates customer/supplier messages. Status -> Deal closer shows the same
content as the digest. Review triage in the existing Customers inbox UI.

Operational limits: Zoho customer intake paginates recent messages over 14 days,
with a 90-second fetch budget. Monitor mailbox volume and health; an outage longer
than 14 days needs a deliberate historical import. A saturated mailbox can exhaust
the fetch budget and will surface a mailbox error rather than claim successful intake. Worker health is only available while the Railway app is reachable; use
an external uptime monitor to detect a stopped Railway service.


## Ask IK ENG website chat (no deployment performed)

The separate public `/chat` router accepts only exact browser origins listed in
`CHATBOT_ALLOWED_ORIGINS` (comma separated, no wildcard; e.g.
`https://ikeng.co.uk,https://www.ikeng.co.uk`). Administrative review and file
retrieval still require the existing bearer token. Never put this token in the
widget. Configure these Railway environment variables before enabling the embed:

| Variable | Default / purpose |
| --- | --- |
| OPENAI_API_KEY | Optional; missing key or provider failure uses a polite handoff and still captures leads |
| CHATBOT_MODEL | `gpt-4o-mini` |
| CHATBOT_ALLOWED_ORIGINS | Empty, fails closed; exact website origins |
| CHATBOT_DAILY_TURN_CAP | `300`; durable reservation per UK calendar day; zero disables AI calls |

The caps are twelve replies per session, 400 output tokens, six message attempts
per session per minute, twenty per IP per minute, twenty new sessions per IP per
hour, and sixty mutations per session per minute. Daily reservations include
fallback attempts, so they err towards less spend. Limits persist in SQLite and
are atomically claimed. The application uses its existing single-instance model;
peer-IP limits may group visitors behind a reverse proxy. Do not trust arbitrary
forwarded-IP headers. Origin/honeypot/two-second checks deter basic abuse; origins
are not authentication for non-browser clients. Session IDs are random bearer
capabilities kept in browser memory, with no personal details in URLs or storage.

Conversation context sent to OpenAI is limited to 6,000 UTF-8 bytes plus at most
6,000 bytes of system/knowledge text; an oversized edited knowledge file fails
closed. Files and registration details are never attached to model requests.
Visitor-written chat text is sent to OpenAI, as stated in the notice.

No paid calls were made during development. Planning estimate only (pricing
assumption, not a live quote): at USD 0.15/million input and USD 0.60/million output
tokens, 100 fully capped twelve-turn chats cost at most about USD 2.60 using the
conservative 12,500 input-token allowance per call and 400 output tokens.
Typical short chats cost less. Recheck provider pricing before launch, especially
if changing the model. The 300 daily turn cap is a turn guard, not a dollar meter.

Serve `frontend/chat-widget.js` as `/chat-widget.js` on the customer Netlify site,
then paste this just before `</body>` on each customer-facing page:

```html
<script src="/chat-widget.js"
  data-api="https://supplierintel-production.up.railway.app" defer></script>
```

Repository/disk searches found the Supplier Intel Netlify frontend and customer
record HTML files, but did not identify the ikeng.co.uk customer website source.
Do not add the widget to the internal Supplier Intel application. The operator
should copy the script and snippet into the customer site's source branch.

Local preview (PowerShell, a temporary database; leave OPENAI_API_KEY empty):

```powershell
$env:SUPPLIER_INTEL_DB_PATH = "$PWD/data/chat-demo.db"
$env:CHATBOT_ALLOWED_ORIGINS = 'http://localhost:8080'
$env:OPENAI_API_KEY = ''
uvicorn api.app:app --host 127.0.0.1 --port 8000
# In another terminal:
python -m http.server 8080 --directory frontend
# Open http://localhost:8080/chat-demo.html
python -m pytest tests/test_chatbot.py -q
```

Edit `chatbot/knowledge.md` to maintain business facts, without changing Python.
Commercial questions are referred to Sai, including the visit/design fees; the
explicit prohibition on price figures takes precedence over listing those fees.
Files are restricted by extension, signature, size (15 MB) and count (ten), saved
under random names in `COLLECTION_ARTIFACTS_DIR/chat`, outside public static
serving. They are not executed, parsed or rendered server-side. Downloads require
admin auth and force attachment/octet-stream/nosniff. Signature checks are not
malware scanning; treat downloads as untrusted documents.

Privacy and retention: registration records the notice/contact consent timestamp
on the session. Transcript/style/file evidence is logged in the existing enquiry
timeline so the deal-closer worker and digest pick it up without sending a customer
message. Review via `GET /chat/sessions?since=<Unix timestamp>` (maximum 200 results).
File references in activities are token-protected `/chat/files/<random id>` links.
No transcripts are written to application logs or artifact files. The operator
must implement the stated retention schedule operationally: remove unregistered
sessions after 30 days; review registered chat/enquiry evidence and files twelve
months after last contact, retaining only records needed for orders/legal duties.
Include linked customer activities, inbox-lead evidence and backups when fulfilling
access/deletion requests. Automatic retention deletion is deliberately not enabled.
Ask Sai to approve the notice/retention period and OpenAI processing arrangement
before production launch.


## Zapier lead intake and daily digest

Set `ZAPIER_INTAKE_TOKEN` to a long random secret in Railway service **Variables**
and redeploy. Store the same secret in Zapier's `X-Intake-Token` header; never put
it in a URL. Both endpoints return 503 when unset and 401 for a missing/wrong token.
This credential only grants these two endpoints, not the general customer API.

```bash
curl -X POST https://supplierintel-production.up.railway.app/customers/intake/lead \
  -H "X-Intake-Token: $ZAPIER_INTAKE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Example Buyer","phone":"07700 900123","product_interest":"Kitchen","source":"Meta lead form","external_id":"meta-example-123"}'
curl https://supplierintel-production.up.railway.app/customers/digest/daily \
  -H "X-Intake-Token: $ZAPIER_INTAKE_TOKEN"
```

Supply a stable, globally unique `external_id` (prefix it with its source).
Retries return the existing IDs with `created: false`. Without an external ID,
customer/recent-open-product matching still applies, but each call records a note.
`created` indicates a new enquiry. Phone numbers normalize to E.164 with GB default;
email matching ignores case. Existing profile values are preserved; all submitted
fields including `raw` are retained in a note. Recent means 14 days; holding and
closed enquiries do not suppress a new enquiry. The bracketed title product is the
uppercased product interest, or ENQUIRY when omitted.

Schedule Zapier at 08:00 Europe/London and email the digest's `text` field.
Each section has `count` (before truncation) and up to 40 `items`. Sections overlap;
closed/won/lost enquiries are excluded, while holding enquiries remain visible.
Due dates use UK calendar days; NEW uses a rolling 24-hour UTC window. This endpoint
only reads data and does not send mail or install a schedule. Schema migration 55
adds durable intake receipts and product interest, applied by normal app startup.

## Deal Closer v2: cloud drafter and human WhatsApp reply desk

Migration **56** extends customer enquiries with the stage ledger and adds
supplier contacts, Chrome message intake, triage and a durable closer outbox.
This migration is unshipped; the abandoned first-run transport schema must not
be deployed. Existing manual screenshot intake remains available.

WhatsApp runs solely through a human-paced Claude-in-Chrome desk on the owner's
laptop. This repository contains no browser reader or WhatsApp sender.

Railway configuration (keep email off during the dry run):

- `EMAIL_SEND_ENABLED=false`
- `CLOSER_DAILY_AUTOSEND_MAX=30`
- `CLOSER_BALLPARK_AUTOSEND=false`
- `CLOSER_DESK_WA_MAX_PER_HOUR=15`
- `CLOSER_DESK_WA_MAX_PER_DAY=40`
- `DEAL_CLOSER_DIGEST_TO` = owner's digest email
- Existing `API_ACCESS_TOKEN`, Zoho mailbox and scheduler configuration apply.

Local runner configuration only: `DRAFTER=codex`, `CLOSER_RATECARD_DIR`,
`SUPPLIER_INTEL_API_URL`, `SUPPLIER_INTEL_API_TOKEN`. Keep rate cards and secrets
outside this repository. Railway now defaults to `claude_api`; see Amendment 2
below for its environment variables, budget controls and private card uploads.

All endpoints below require the existing `Authorization: Bearer <API token>`.
The desk POSTs this shape to `/deal-closer/whatsapp/ingest`:

```json
{"messages":[{"chat_key":"+447700900123","phone_e164":"+447700900123","chat_name":"Customer","direction":"in","ts":"2026-12-08T10:00:00Z","text":"Please call about my kitchen","attachment_names":["plan.pdf"]}]}
```

Use ISO timestamps with timezone. Keep the chat key and timestamp stable when
re-reading a row. Hash(chat key, direction, normalized timestamp, text) deduplicates
rows. Phone matches are exact after normalization; display names never match.
Groups use `phone_e164:null` and a stable key such as `group:Supplier Group A`, mapped
through `supplier_contacts.chat_id`. Seed supplier contacts only from the owner's
verified CSV and actual supplier IDs; labels alone cannot identify a supplier.
Unknown inbound contacts are recorded as customer enquiries and triage entries.
Only attachment filenames are retained; no media is downloaded.

Submit an empty `messages` list after a healthy scan with no new rows: each
successful ingest updates the desk heartbeat. `/deal-closer/today` includes desk
health and `/deal-closer/whatsapp/gaps` lists active deals without a row in 48h.
Two working hours without a heartbeat raises the desk-down flag on Today/digest.

The desk GETs `/deal-closer/desk/outbox`. Returned entries contain `id`,
`phone_e164`, `chat_key`, `text`, `deal_ref`. Routine safe messages become
`ready_for_desk`; approval messages reach it only after approval. Listing reserves
items as `sending`, atomically consuming hourly/daily capacity. Only one desk
should poll. Repeated GETs do not return reserved items. If a response is lost,
reconcile the reserved row manually; never blindly send again.

The server enforces Mon-Sat 08:00-20:00 UK, hourly/daily limits, global daily cap,
opt-outs, chaser limits, recipient and privacy rules. An inbound WhatsApp row or
an explicit form/Meta-lead source with matching phone is required. Never cold
message. Historic inbound consent does not override an opt-out.

After manually sending and verifying the last chat row, POST
`/deal-closer/desk/outbox/{id}/result`:

```json
{"status":"sent","sent_at":"2026-12-08T11:00:00Z","evidence_text":"Verified final outgoing row in the intended chat"}
```

Use `failed` or `ambiguous` when appropriate. Neither is automatically retried.
A `sent` result logs the message and evidence on the deal timeline. A crashed
reserved item remains visible for review. Do not report sent without verification.
No webhook URL or message templates exist or should be configured.

Other routes: GET `/deal-closer/queue`, POST `/deal-closer/moves`,
GET `/deals/{id}/timeline`, PATCH `/deals/{id}`, GET `/deal-closer/approvals`,
POST `/deal-closer/approvals/{id}`, POST `/deal-closer/approvals/routine`, and
POST `/deal-closer/approvals/bulk` with `{"command":"ok 1-5, 7 no"}`.
Blocked privacy/recipient/payment rules cannot be approved away. Approval reasons
such as prices and delivery wording require deliberate owner review.


## Amendment 2: always-on cloud drafter

The Railway worker drafts after intake and before its owner digest. The default
is now `DRAFTER=claude_api`. Owner sets `ANTHROPIC_API_KEY` directly in Railway;
never put it in the repo, logs or this document. Install requirements (includes
the official `anthropic` SDK). Apply migration 57 on normal startup. No deployment
or live API check was performed for this amendment.

| Variable | Default | Purpose |
| --- | --- | --- |
| ANTHROPIC_API_KEY | unset | Owner-managed Railway secret |
| DRAFTER | claude_api | Cloud drafter; `codex` disables cloud drafting for the optional laptop runner |
| CLOSER_LLM_MODEL | claude-opus-5-5 | Claude model |
| CLOSER_LLM_EFFORT | medium | output_config.effort |
| CLOSER_LLM_DAILY_USD_MAX | 5 | Stop new drafting calls when today's estimated USD reaches this amount |
| CLOSER_LLM_PRICE_IN | 4 | USD per million input tokens |
| CLOSER_LLM_PRICE_OUT | 20 | USD per million output tokens |
| CLOSER_LLM_MAX_DEALS_PER_TICK | 10 | Maximum changed or newly dwell-breached deals per tick |

Accounting uses UK calendar days and records input/output/cache tokens, request
IDs, outcomes and estimated cost per call in `closer_llm_usage`. Cache reads are
conservatively charged at full input price, five-minute cache writes at 1.25x.
The budget is checked before every request, including fallback. A completing
request can take usage above the threshold; this is an estimated stop threshold,
not a provider-enforced hard billing cap. The SDK retries transient failures twice.
Do not run multiple scheduler processes; this uses the existing single worker.

The stable system block (playbook, guardrails, company facts, cached rate-card
summaries) uses ephemeral caching. Deal-specific context is a user message.
Refusals try the server-side fallback once; persistent refusals or invalid JSON
produce approval cards with no send action. 429/5xx/connection failures remain
eligible next tick; other API errors surface a health alert in the close list and
digest. Routine valid moves still pass the same deterministic send guards:
email requires `EMAIL_SEND_ENABLED=true`, WhatsApp becomes `ready_for_desk`.
WhatsApp still needs the laptop/human Chrome desk; cloud drafting and email do not.

### Private rate cards on the persistent volume

`POST /deal-closer/ratecards` accepts multipart field `file` (xlsx, text-based PDF
or UTF-8 txt, maximum 10 MiB), authenticated with the existing API bearer token.
`GET /deal-closer/ratecards` returns IDs, names, sizes and parsed-at times only.
Files are stored in `closer-ratecards/` beside `SUPPLIER_INTEL_DB_PATH`; on Railway
this DB path MUST be on the mounted persistent volume. Never commit internal
workbooks. Cached compact summaries live in SQLite. Same-name uploads replace
the active prompt summary (previous files remain on the private volume).
XLSX parsing reads stored values, never executes formulas; scanned PDFs need a
readable txt replacement. Workbook summaries are bounded at 2,000 rows per sheet,
40 columns, 60,000 characters per card; PDF extraction uses the first 30 pages.
The combined system-prompt rate-card summaries are capped at 100,000 characters.
Uploads fail if the configured DB is inside the application checkout.
Internal supplier costs remain private: only explicitly customer-safe guide
ranges may support customer ballparks; uncertain pricing requires approval.

For local fallback only: set `DRAFTER=codex` and run
`scripts/closer_runner.py` (dry run) or its owner-authorized `--submit` mode with
the existing API URL/token and private `CLOSER_RATECARD_DIR`. Do not run both cloud
and laptop drafting for the same queue. Keep send switches disabled during review.

## Instant closer (migration 58)

- `CLOSER_FAST_POLL_SECONDS=120`: one-day inbox scan, limit 30; `0` disables scheduled fast scans. Authenticated kicks remain available.
- `CLOSER_ALERT_EMAIL`: explicit owner destination; unset stores alerts only.
- `CLOSER_APP_URL`: PWA base URL used with `#approve`.
- `ALERTS_ENABLED=false`: must explicitly enable owner alert email delivery.
- `CLOSER_ALERT_MAX_PER_HOUR=20`: coalesced alert email cap.
- `CLOSER_DESK_SEND_ENABLED=false`: additional server switch for WhatsApp desk reservations. Extension sending also defaults off.
- Keep `EMAIL_SEND_ENABLED=false` until owner authorizes operation. Existing LLM daily budget and per-tick limits still apply.

Zapier new Zoho email step: POST `/deal-closer/kick`, bearer token in Authorization header, empty JSON body. Responds 202; one process serializes full/fast runs, with one pending rerun and 20-second kick debounce. Single-instance deployment only.

Owner alerts: GET `/deal-closer/alerts?since=<ISO timestamp>`; stored regardless of delivery switch. Events wait 60 seconds to coalesce. Delivery attempts are final even on ambiguous provider errors. Alerts ignore quiet hours. Desk heartbeat: POST `/deal-closer/desk/heartbeat` with status and optional error; fast scans detect stale heartbeats after ten minutes. Alert and heartbeat checks depend on the running process; no external notification service is added.

Load `tools/wa-desk-extension` unpacked in the owner's Chrome; see its README. No WhatsApp Cloud API or BSP is used.
