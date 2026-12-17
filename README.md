# Supplier Payment Terms

I use FastAPI and Postgres to track supplier document revisions and answer one question with exact citations.

## Run locally

With Python 3.12, Docker Compose, and uv installed, run these commands from a clean checkout.

~~~sh
python scripts/dev_env.py
docker compose up --build -d
uv run --locked --env-file .env python scripts/replay.py http://127.0.0.1:8000 --smoke
docker compose --profile test run --build --rm test
~~~

I use a fresh Compose volume for a clean fixture replay. The script sends one request per line of `events.jsonl` and expects the last event to return `409`. Omit `--smoke` to replay without checking readiness or answers. The local Compose service also works when the hosted demo is offline.

## API

Open `/docs` for Swagger and `/readyz` to check database readiness. Both POST endpoints need bearer tokens. Each company has one feed token and separate Finance and Operations reader tokens.

- `POST /events` returns `applied`, `stale`, `retry`, or `duplicate_revision`. A changed event ID payload or conflicting revision returns `409`. Invalid payloads return `422`.
- `POST /answers` returns `answered`, `conflicting_evidence`, or `insufficient_evidence`. An unsupported question returns `400`. I match supplier names and the payment-terms question after trimming and ignoring case.
- Missing or invalid tokens return `401`. A valid token for the wrong endpoint returns `403`.

These curl examples use demo tokens already loaded in the shell environment.

~~~sh
curl -fsS http://127.0.0.1:8000/readyz
curl -fsS http://127.0.0.1:8000/events \
  -H "Authorization: Bearer $ALDER_FEED_TOKEN" -H 'Content-Type: application/json' \
  -d '{"event_id":"example-1","document_id":"terms-example","revision":1,"operation":"upsert","supplier":"Rook Fasteners","visibility":"operations","excerpt":"Payment terms: net 30 days."}'
curl -fsS http://127.0.0.1:8000/answers \
  -H "Authorization: Bearer $ALDER_OPERATIONS_TOKEN" -H 'Content-Type: application/json' \
  -d '{"supplier":"Rook Fasteners","question":"What are the payment terms?"}'
~~~

## Design

I lock one pre-seeded company row for each ingestion transaction. I check the event ID first, then the document revision. Accepted IDs refer to immutable revision records. A separate latest pointer only advances, including when the latest revision is a withdrawal. The history record, pointer and accepted ID commit together.

I join only the latest revision of each document before applying supplier and visibility filters. Every whole supporting line supplies a citation. If visible lines disagree, the response contains the citations and leaves the number of days unset.

## Deploy

I run migrations from a CLI shell with `DATABASE_URL_DIRECT` set to a direct Neon URL. Railway receives the pooled `DATABASE_URL` and the six token variables in [the environment template](.env.example). The app uses transaction-scoped locks and bound SQL parameters. It disables automatic statement preparation and needs no state between transactions. [Neon connection pooling](https://neon.com/docs/connect/connection-pooling)

With the Neon CLI authenticated, I rehearse the migration twice on a disposable branch before applying it to the demo branch. `NEON_PROJECT_ID` points to the disposable Neon project, and `NEON_PILOT_BRANCH` names its demo branch. [Neon CLI](https://neon.com/docs/reference/neon-cli)

~~~sh
neon branches create --project-id "$NEON_PROJECT_ID" --name migration-rehearsal --no-secrets
export DATABASE_URL_DIRECT="$(neon connection-string migration-rehearsal --project-id "$NEON_PROJECT_ID")"
uv run --locked python -m app.migrate
uv run --locked python -m app.migrate
export DATABASE_URL_DIRECT="$(neon connection-string "$NEON_PILOT_BRANCH" --project-id "$NEON_PROJECT_ID")"
uv run --locked python -m app.migrate
unset DATABASE_URL_DIRECT
~~~

In a linked Railway project with an empty `api` service, I pipe the pooled URL to the variable command and set six fresh demo tokens by stdin the same way. `railway.toml` sets the readiness probe. Reviewer tokens are shared privately. [Railway CLI](https://docs.railway.com/cli/deploying)

~~~sh
neon connection-string "$NEON_PILOT_BRANCH" --project-id "$NEON_PROJECT_ID" --pooled \
  | railway variable set DATABASE_URL --stdin --skip-deploys --service api
railway up --service api
railway domain --service api
~~~

## Operations

- I check `/readyz` first. It verifies that Postgres responds and the company rows exist. For repeated errors I compare `railway logs --lines 100` with the last healthy deploy and check the SQLSTATE, database endpoint and migration version.
- For an app regression I roll back to a compatible release with the same Neon branch and current credentials, then check readiness and a known citation. If Railway would restore outdated variables, I redeploy the last good source with the current variables. This preserves events committed to Neon. [Railway deployment actions](https://docs.railway.com/deployments/deployment-actions)
- To verify an answer I ask the customer to open the cited document and revision in their source system and compare the line verbatim.
- The main pilot limit is that writes for one company queue behind the same row lock. My next step would be to measure lock waits under a realistic feed burst.
