# Cadence AI checks on Windows

Open Phoenix at http://127.0.0.1:6006 and select the cadence project.
The local Phoenix container runs separately from Compose. Both API and AI need
CADENCE_TRACE=1 and CADENCE_PHOENIX_KEY. Restart their containers after changing configuration.
Use the X-Trace-Id response header in browser Network tools to locate a successful request.

* agent.chat links agent.context to agent.generate under one root. Token counts appear when the gateway supplies usage.
* report.focus includes report.snapshot and, when a shortlist exists and AI is configured, report.generate.
  cadence.mode distinguishes ai, rules and empty.
* project.answer covers project Q&A. Cache hits skip generation.

Cadence exports counts and fixed labels. Keep prompts, titles, snippets, user IDs,
authorization headers, exception text and model responses out of spans.

## Synthetic tracing test

Use a separate test stack. The smoke test creates a test user and issue.
Run these commands from Cadence-Services and replace the two IDs with the printed values.

```powershell
docker compose -p cadence-retrieval-test up -d --no-build --pull never --wait api auth ai bff
Get-Content -Raw tests/smoke_trace.py | docker compose -p cadence-retrieval-test exec -T bff python -
Get-Content -Raw tests/verify_phoenix.py | docker compose -p cadence-retrieval-test exec -T ai python - CHAT_ID REPORT_ID
docker compose -p cadence-retrieval-test stop
```

## Local RAGAS regression check

With the local gateway, 1.5B server and reranker running, use a fresh PowerShell terminal
in Cadence-Services with the backend environment active and .venv-eval installed from requirements-eval.txt.

```powershell
$env:CADENCE_LITELLM_BASE_URL = 'http://127.0.0.1:4000/v1'
$env:CADENCE_LITELLM_OUTPUT_MODE = 'extractive'
$run = Join-Path '.venv-eval' (Get-Date -Format 'yyyyMMdd-HHmmss')
python -B evaluate_rag.py --primary-only --directory $run
if ($LASTEXITCODE -eq 0) {
    & .\.venv-eval\Scripts\python.exe -B score_rag.py --directory $run --check cadence-15
}
```

Omit --primary-only only when the optional cadence-local model is also running on port 8091.
Read rag-eval-summary.json in the run directory. A failing check exits nonzero.
The default check thresholds for this fixed English suite require at least 7/8 top-ranked
documents, 8/8 top-two hits, at least 7/8 required strings with the correct citation,
one correct abstention and no model errors. These are local regression thresholds.
This small fixed-candidate test does not measure full-corpus retrieval, multilingual quality,
production reliability or semantic faithfulness.
