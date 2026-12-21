# Cadence on Docker Desktop

Keep Cadence-Services and Cadence-UI in sibling directories. Use Linux containers.
Run these commands from Cadence-Services with Python 3.12 and Docker Compose.

```powershell
python -m pip install cryptography python-dotenv
python init_compose.py
docker compose up -d
docker compose ps -a
```

Open http://127.0.0.1:5180. Sign in with the original account on a migrated stack. Create a new account on an empty stack.
Use this exact origin for CSRF validation. The Vite environment at localhost:5173
keeps its own accounts and documents. The new database contains only data created
in cadence-dev. No import runs automatically.

Initialization appends missing STACK_ values to the ignored .env and creates
.cadence-keys/compose. Preserve both with the volumes and keep them out of Git.
Avoid sharing the output of docker compose config because it expands secrets.
Use docker compose config --quiet to validate the file.

## Separate identity and business databases

The 5180 installation uses auth-db (identity) and core-db (cadence).
Their PostgreSQL credentials and named volumes are independent. Keep the
original .env, .cadence-keys/compose and all volumes private. Auth owns
password hashes, Google identifiers, OAuth tokens and session versions.
Business stores profile fields for membership, assignment and display.
On authenticated requests it checks the JWT, fetches the current profile
from Auth over the internal network and provisions a new user's workspace
on first access. If Auth is unavailable protected requests fail closed.
The BFF routes password, profile and Google disconnect writes to Auth.
Session families and BFF sessions still share Redis.

The optional legacy-google profile uses loopback port 8000 for the registered
callback only. Use http://127.0.0.1:5180 to log in. The legacy-db profile
retains the previous PostgreSQL volume for recovery. It is a frozen snapshot
and does not receive later changes. Do not rerun migrate_identity_split.py
on this installation. It is a one-time offline utility for empty target
databases and the specific imported source database cadence_import_20261218.
Dumps are under %LOCALAPPDATA%/Cadence/auth-snapshot-* and the pre-cutover
Compose file is in %LOCALAPPDATA%/Cadence/identity-split-20261218.

For rollback before any new writes, stop the split stack, retain both new volumes,
and restore compose.before.yaml from the backup as compose.yaml alongside .env.
Use the retained cadence-services:dev image with docker compose up -d --no-build
--pull never. After new writes, reconcile those changes before any rollback.
Never delete the database volumes to switch versions.

### Isolated account smoke test

Run these in PowerShell. The test writes synthetic accounts only in a separate project.

```powershell
docker compose -p cadence-identity-check up -d --no-build --pull never --no-deps --wait auth-db core-db redis
docker compose -p cadence-identity-check up -d --no-build --pull never --no-deps --wait auth api bff
Get-Content -Raw tests/smoke_identity_split.py | docker compose -p cadence-identity-check exec -T bff python -
docker compose -p cadence-identity-check stop
```

## Resume this Windows installation

After restarting Docker Desktop, run the following from Cadence-Services.

```powershell
& E:/PROGRAM/Anaconda/python.exe -B start_cadence.py
```

This reuses existing containers, local model caches, .venv-gateway and
the installed Transformers CLI. It starts cadence-tei-cpu and cadence-phoenix-local,
then checks the web, authentication and inference endpoints. The first model
request can take longer while weights load. Check cadence-inference-PORT.log
in the Windows temporary directory for local model failures.
Use docker compose up -d for intentional rebuilds or configuration changes.
Compose stop leaves host inference processes and the two external containers running.
Keep the original .env when updating configuration. A sample file cannot recover
credentials for existing volumes.

## Services

Nginx serves the React build and proxies browser requests to the BFF.
By default only the web port is published. The legacy Google profile adds the loopback callback. The BFF uses Redis and calls Auth and
Business API on the Compose network. Auth alone mounts the private signing key.
Business API uses the public JWKS. Each service has a dedicated PostgreSQL database. This is a local development configuration with a single Kafka broker.

The bootstrap job applies the application schema and vector extension, creates
the RustFS bucket and Kafka topic, and exits with code 0. The publisher sends
document events to Kafka. The indexer reads PDFs from RustFS and writes pages.
The vectors worker embeds pending pages. Keyword results can appear before
hybrid retrieval is ready.

## External services on this workstation

Keep these existing processes running for the corresponding features. Compose
starts the AI API but leaves model weights and inference processes on the host.
Containers access them via host.docker.internal.

| Service | Host port | Configuration in .env |
| --- | --- | --- |
| TEI | 8081 | CADENCE_TEI_MODEL must match the served encoder |
| LiteLLM | 4000 | CADENCE_LITELLM_API_KEY, CADENCE_LITELLM_MODEL and CADENCE_LITELLM_OUTPUT_MODE |
| Local generation | 8092 | Upstream of the host LiteLLM gateway |
| Optional reranker | 8093 | CADENCE_RAG_SECRET used by the host reranker |
| Optional Phoenix | 6006 | CADENCE_TRACE=1 and CADENCE_PHOENIX_KEY |

The internal API to AI credential is STACK_RAG. Browser login with Google
requires separate STACK_GOOGLE_CLIENT_ID and STACK_GOOGLE_CLIENT_SECRET and
the redirect URI http://127.0.0.1:5180/auth/google/callback in the OAuth client.
GitHub credentials and webhook routing are excluded from this local stack.

## Verification and shutdown

```powershell
python -m pip install httpx reportlab
python tests/smoke_compose.py
docker compose logs --tail 30 bootstrap indexer vectors
docker compose stop
```

The optional test creates a synthetic account, project and PDF on each run.
It checks the browser entry point, CSRF, login, hybrid retrieval, a page-one
citation and logout. It requires the local embedding and generation services.
Use docker compose up -d again to rebuild and start. Named volumes retain
PostgreSQL, Redis, Kafka and RustFS data across restarts.

## Independent retrieval database

Compose starts vector-db with its own volume. Run python init_compose.py
once before a fresh build to generate missing credentials. Keep STACK_VECTOR_PASSWORD,
STACK_VECTOR_READER and STACK_INDEX_KEY with the original .env. After configuration
changes use docker compose up -d --build. The Windows resume script reuses existing
containers and images.

* The core database owns project records, issues, extracted pages and the
  transactional retrieval_outbox. PostgreSQL triggers mark the old and new
  project when an issue changes projects. Updating document status and saving
  its pages happen in the same transaction.
* The publisher sends project and event IDs to cadence.retrieval.refresh.v1.
  The vectors consumer commits offsets after persisting refresh_jobs. It
  fetches a current project snapshot from the authenticated private API,
  embeds missing revisions with TEI and removes obsolete chunks in one
  transaction. Repeated events are safe. Failed jobs back off up to 300 seconds.
* Only the worker has owner credentials for vector-db. AI reads embeddings
  through cadence_search and returns revision and chunk pointers to the API.
  The business API scopes sources to the requested project and checks the
  revision before constructing excerpts. Keyword search stays in core-db.
  When vector search fails the search response reports keyword mode.
* Positive scope IDs denote projects. Negative IDs represent teams. The
  Kafka field project_id carries this signed scope ID. Team snapshots cover
  issues without a project, comments, replies and extracted comment files.
  Project snapshots cover project issues and project documents. Agent queries
  intersect these scopes with current team membership and verify source revisions.
* Project uploads and the comment-indexer support PDF, DOCX, XLSX, UTF-8
  TXT, Markdown and CSV. Word text is split into sections, not physical pages.
  Excel uses worksheet numbers and cached cell values. No macros, formula
  execution, OCR or legacy DOC/XLS support. Page zero in comment_pages
  denotes a failed extraction and is excluded from search. Other attachments
  remain available for authorized downloads.
  The prior core vector table is retained for recovery and receives no new
  writes from Compose. Do not run the legacy local vector_worker against
  the Compose business database.

### Check indexing

```powershell
docker compose exec -T core-db psql -U cadence -Atc "select count(*) from retrieval_outbox"
docker compose exec -T vector-db psql -U retrieval -Atc "select count(*) from refresh_jobs"
docker compose exec -T vector-db psql -U retrieval -Atc "select kind,count(*) from embeddings group by kind"
docker compose logs --tail 20 vectors
```

Rerun docker compose run --rm bootstrap to enqueue all current projects
after restoring an index or changing the encoder. Wait for both queues
to drain and compare indexed revisions with current source data. Empty
queues alone do not prove that Kafka has delivered all messages.

### Test workspace retrieval

The following isolated test uses generated DOCX and XLSX files, synthetic
users and the configured local model services. Install python-docx and
openpyxl in the host test environment. Run from Cadence-Services after building.

```powershell
docker compose -p cadence-retrieval-test up -d --no-build --pull never --wait api auth vectors ai bff indexer publisher comment-indexer
python tests/run_corpus_check.py
docker compose -p cadence-retrieval-test stop
```
