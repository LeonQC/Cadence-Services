# Project knowledge search

A project's Documents panel now searches issue titles/descriptions and indexed PDF pages together. Results link to an Issue or a PDF page. The API checks the same project membership used for documents. Audit records contain the action and resource IDs, without query/source text. Documents still pass through the existing Kafka PDF pipeline.

## Turn on semantic search

1. Use a PostgreSQL server with **pgvector available on the server**. The stock PostgreSQL Docker image may not contain it. Preserve your existing PostgreSQL data before switching images; test the migration in an isolated database first. Restart FastAPI once against the target database to create its base tables.
2. Start a CPU TEI service (sample Windows PowerShell command, requiring a Docker engine and model access):

   ```powershell
   docker run --rm -p 127.0.0.1:8081:80 ghcr.io/huggingface/text-embeddings-inference:cpu-1.10 --model-id Qwen/Qwen3-Embedding-0.6B --max-batch-tokens 2048
   ```

3. Set these values in the backend `.env` and restart FastAPI. `CADENCE_TEI_MODEL` labels the vector space, so use a different label whenever the deployed model or normalization changes. Use a trusted embedding endpoint because it receives project excerpts.

   ```dotenv
   CADENCE_TEI_URL=http://127.0.0.1:8081
   CADENCE_TEI_MODEL=Qwen/Qwen3-Embedding-0.6B
   ```

4. From Cadence-Services using the backend Python environment, initialize the schema and index a project. Use the numeric project ID from the response of `GET /api/teams/<team_key>/projects`. After initialization, the indexing process only needs ordinary permissions on the application tables.

   ```powershell
   python -m knowledge_index --init
   python -m knowledge_index --project 1 --watch 30
   ```

   Omit `--watch 30` for a one-shot backfill. Multiple workers may target different projects. Each project indexes issue text and already-extracted PDF pages; edited/deleted sources immediately stop matching their old vector revisions. Re-running the index skips unchanged sources.

Open the project's Documents panel and search. **Hybrid search** means both retrieval paths are available. **Keyword search** remains available with SQLite, before embeddings are indexed, and when TEI is unavailable. PostgreSQL keyword scoring uses `tsvector` plus literal matching, and the two ranked lists are fused by reciprocal rank. This initial version uses exact cosine ranking over a project, with no ANN tuning.

[TEI quick tour](https://huggingface.co/docs/text-embeddings-inference/en/quick_tour) · [pgvector hybrid search](https://github.com/pgvector/pgvector#hybrid-search)
