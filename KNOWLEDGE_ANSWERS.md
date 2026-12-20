# Project answers

**Projects → Documents → Ask project** answers questions using passages from the current project's issues and indexed PDF pages. It uses the existing project authorization and hybrid retrieval. Keyword retrieval also works when semantic indexing has not been configured.

## Local AI service and tracing

The Business API verifies membership, simplifies common English question prefixes,
reranks hybrid results by term overlap, and sends only selected passages to a
loopback AI process. It rechecks access and citations after generation.
Compare mode uses up to three distinct sources, one page per document.
Weekly reports cover seven rolling days in UTC. Counts and risk flags are
calculated from current issue records. The AI can suggest one listed issue.
The report still works during AI outages.

Set CADENCE_RAG_URL=http://127.0.0.1:8100 and a private random CADENCE_RAG_SECRET
of at least 32 bytes in the backend environment. Without a URL the legacy
single-answer path still works. Encrypted Redis entries expire after five
minutes and depend on the user, workspace, project, model, mode and evidence.
Wording changes require a matching normalized question and cosine similarity
of at least 0.96. Retrieval and permission checks still run for cached answers.

For a fresh environment install the backend dependencies and then run

    python -m venv --system-site-packages .venv-otel
    .\.venv-otel\Scripts\python.exe -m pip install -r requirements-tracing.txt

On the configured Windows installation start Docker, the document workers
and the model stack below. Start the AI and business processes in separate
terminals in Cadence-Services. Skip any process already running.

    docker start cadence-phoenix-local
    .\.venv-otel\Scripts\python.exe -m uvicorn rag_service:app --host 127.0.0.1 --port 8100 --no-access-log

    .\.venv-otel\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload

Tracing is optional. Set CADENCE_TRACE=1 and CADENCE_PHOENIX_KEY to the
local Phoenix system key. The OTLP endpoint is http://127.0.0.1:6006/v1/traces.
The bootstrap admin settings are kept in the ignored .env.phoenix.local file.
Keep both files private. Open the cadence project and use X-Trace-Id from
the answer response to find a request. Spans omit raw questions, model
outputs, documents, identities, credentials and exception text.

## Configure the gateway

Set up a trusted LiteLLM Gateway with a model alias that supports Chat Completions JSON mode. In the backend Python environment:

```powershell
python -m pip install -r requirements-ai.txt
```

Add these variables to the backend `.env` and restart FastAPI:

```dotenv
CADENCE_LITELLM_BASE_URL=http://127.0.0.1:4000
CADENCE_LITELLM_MODEL=your-model-alias
CADENCE_LITELLM_API_KEY=your-gateway-virtual-key
```

The base URL is the gateway root (or API prefix if your proxy uses one). The model receives the question and only the selected excerpts. Set up provider credentials on the gateway and configure its logging and retention for project data. Keep credentials out of Vite variables.

Each generated statement has at least one exact quote and a server-assigned source ID. Cadence validates the quote against the excerpt and the current source, and rechecks the project permission after the gateway call. An answer with missing or stale evidence is withheld. Quote validation establishes provenance; it does not by itself score whether a claim is an accurate interpretation.

Try a question whose answer appears on a known PDF page, then an unrelated question. The first should include clickable citations, and the second should show insufficient evidence. The audit log records the action metadata, with questions, excerpts and answers omitted.

[LiteLLM Gateway quickstart](https://docs.litellm.ai/docs/proxy/docker_quick_start) · [Instructor response validation](https://python.useinstructor.com/concepts/validation/)

## Local Windows stack

Run commands from Cadence-Services using the backend environment. The tested local setup
uses PostgreSQL on port 5434 with pgvector, TEI on 8081 and the model cache of
Transformers 5.22.2 with Qwen/Qwen2.5-1.5B-Instruct and cross-encoder/ms-marco-MiniLM-L-6-v2. For a new setup, ensure the
model and the matching PyTorch runtime are installed first. Keep these development
services on loopback. [Prepare embeddings](KNOWLEDGE_SEARCH.md) before asking questions.

For an existing installation, start the existing containers only if stopped.

```powershell
docker start cadence-pgvector cadence-tei-cpu redis
```

Install the separate proxy environment once.

```powershell
python -m venv .venv-gateway
.\.venv-gateway\Scripts\python.exe -m pip install "litellm[proxy]==1.106.6"
```

Set the following in the backend .env. For a fresh setup generate a unique proxy
master key locally with a sk- prefix and at least 32 random bytes. Save it as
CADENCE_LITELLM_API_KEY. Use a scoped virtual key in a shared environment.

```dotenv
CADENCE_LITELLM_BASE_URL=http://127.0.0.1:4000/v1
CADENCE_LITELLM_MODEL=cadence-15
CADENCE_RERANK_URL=http://127.0.0.1:8093
CADENCE_LITELLM_OUTPUT_MODE=extractive
```

Start the cached model, reranker and proxy in three separate PowerShell terminals.
Ctrl+C stops each foreground process.

```powershell
$env:HF_HUB_OFFLINE = '1'
$env:HF_HUB_DISABLE_TELEMETRY = '1'
$env:HF_HUB_CACHE = 'E:/CadenceModels/hub'
$env:CUDA_VISIBLE_DEVICES = '-1'
$env:OMP_NUM_THREADS = '5'
transformers serve Qwen/Qwen2.5-1.5B-Instruct --host 127.0.0.1 --port 8092 --default-seed 42
```

```powershell
$env:HF_HUB_OFFLINE = '1'
python -m uvicorn rerank_service:app --host 127.0.0.1 --port 8093 --no-access-log
```

```powershell
$env:LITELLM_LOCAL_MODEL_COST_MAP = 'True'
$env:LITELLM_TELEMETRY = 'False'
$env:PYTHONUTF8 = '1'
$env:NO_PROXY = 'localhost,127.0.0.1'
$env:CADENCE_LITELLM_API_KEY = python -c "from dotenv import dotenv_values; print(dotenv_values('.env')['CADENCE_LITELLM_API_KEY'])"
if (!$env:CADENCE_LITELLM_API_KEY) { throw 'Missing local gateway credential' }
.\.venv-gateway\Scripts\litellm.exe --config litellm.local.yaml --host 127.0.0.1 --port 4000
```

Restart FastAPI after .env changes. Index each project, substituting its ID.

```powershell
python -m knowledge_index --project 2 --watch 30
```

For new PDF uploads start [object storage, Kafka and the three workers](DOCUMENTS.md).
An already indexed document can be queried with those processes stopped.

The optional extractive mode asks the model for a single literal passage and maps
the quote back to the source on the server. Answers stay in the original language.
The default json mode uses Instructor and Pydantic for multi-statement synthesis.
Both modes recheck project access and citations. The local model can miss context
or choose an irrelevant passage. A generic email lookup uses a separate exact
search and asks for clarification when addresses differ.

## Local smoke test

Install reportlab in the backend environment. Run the test as a standalone process.
It requires a local PostgreSQL user with CREATE SCHEMA permission and the vector
extension installed in public. It creates a random schema inside a transaction,
uses test-only credentials and a generated PDF, then rolls back even on failure.
Use --kafka with a disposable local broker on 9092 to exercise duplicate delivery.
This creates and deletes a unique test topic. Without that flag the event is passed in memory.

```powershell
python -B tests/smoke_local_rag.py
python -B tests/smoke_local_rag.py --kafka
```

## Reproduce the local evaluation

Run from Cadence-Services. The default 1.5B weights use the separate E drive
cache on this machine. Other machines can choose their own HF_HUB_CACHE.
Keep the MiniLM weights in the default user cache. Use separate terminals.
Ensure the model IDs below have been downloaded before using offline mode.
The English reranker skips Chinese queries, single hits and missing config.
A timeout or invalid score list preserves the rules ordering. Clear
CADENCE_RERANK_URL in the backend environment to disable it.

For the comparison only, start the smaller baseline model alongside the
1.5B server, LiteLLM and the reranker. The two local models use different
hardware, so timings measure these specific deployments.

    $env:HF_HUB_OFFLINE = '1'
    transformers serve Qwen/Qwen2.5-0.5B-Instruct --host 127.0.0.1 --port 8091 --default-seed 42

Run evaluation from a fresh backend terminal.

    python -m venv .venv-eval
    .\.venv-eval\Scripts\python.exe -m pip install -r requirements-eval.txt
    python -B evaluate_rag.py
    .\.venv-eval\Scripts\python.exe -B score_rag.py

The second script can run alone on the saved synthetic results. RAGAS 0.4.4
ID precision at 1 and recall at 2 compare two rankings over the same ten
fixed passages. The benchmark bypasses initial retrieval. Both models receive
the top two cross-encoder passages. A hit requires RAGAS StringPresence on
the reference fact and the correct cited document. For example, Friday
fails the literal reference Fridays. Errors count as misses, not abstentions.
These nine English examples are development checks, not a held-out estimate
of correctness, general faithfulness or Chinese-language performance.

rag-eval-results.json and rag-eval-summary.json contain the latest results.
rag-before-results.json and rag-before-summary.json preserve the run before
short answers received a longer supporting quote. The separate smoke test
covers real retrieval with an issue competing against the generated PDF.
