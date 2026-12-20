# PDF storage and indexing

The API checks project membership and the PDF size before uploading to a private
S3-compatible bucket. PostgreSQL holds metadata, SHA-256, parsed pages and the
transactional outbox. Object keys derive from project ID and document UUID.
The file endpoint checks membership before fetching bytes and validates the digest.
Kafka messages contain IDs only. The parser commits pages and a vector job together.
The vector worker consumes those jobs using PostgreSQL row locks and retries with
backoff up to 300 seconds. Replays use the existing vector revision key.

## Existing local installation

In Cadence-Services, start Docker Desktop. Start any stopped dependencies and
use the same Python environment as FastAPI.

```powershell
docker start cadence-pgvector cadence-tei-cpu cadence-rustfs redis optimistic_thompson
.\document-workers.ps1 start
.\document-workers.ps1 status
```

The script starts hidden helpers. To stop those helpers use
` .\document-workers.ps1 stop ` after current uploads finish. Logs are in
`$env:TEMP\cadence-{publish,index,vectors}.err.log`. Restart the API and workers
after changing configuration. For foreground execution run these in separate
terminals instead of using the script.

```powershell
python -m document_worker publish
python -m document_worker index
python -m vector_worker
```

New PDFs are embedded automatically. Issue changes and previously parsed PDFs
can still be indexed with [knowledge_index](KNOWLEDGE_SEARCH.md).
See [local model startup](KNOWLEDGE_ANSWERS.md) for generated answers.

## Fresh setup

Install requirements-documents.txt and requirements-postgres.txt in the backend
environment. Configure PostgreSQL with pgvector, Kafka, TEI and a private bucket.
With no CADENCE_S3_BUCKET, new uploads use legacy database storage.
For local RustFS the deployment uses the cadence-documents Docker volume at /data,
port 127.0.0.1:9000 and an ignored .env.s3.local with RUSTFS_ACCESS_KEY and
RUSTFS_SECRET_KEY. Keep both that file and .env private and back up the volume.
Use the following settings in the backend .env with matching credentials.

```dotenv
CADENCE_S3_ENDPOINT=http://127.0.0.1:9000
CADENCE_S3_BUCKET=cadence-documents
CADENCE_S3_REGION=us-east-1
CADENCE_S3_ACCESS_KEY=<local access key>
CADENCE_S3_SECRET_KEY=<local secret>
```

For AWS omit the custom endpoint and use a scoped IAM role. Keep the bucket
and endpoint stable because object references are relative to that bucket.
After base schema creation run these commands.

```powershell
python -m document_worker init-topic
python -m knowledge_index --init
python -m document_storage
```

Migration copies legacy bytes and verifies each copy before registering it.
Re-running skips registered rows. Legacy bytes are retained for fallback.
S3 writes precede the database commit. A failed commit or project deletion may
leave unreferenced objects. Reconcile them against live records and backups
before removal. Database-only backups cannot restore S3-only uploads.
Different deployments must use separate buckets or isolated credentials.

## Verification

Use a dedicated local cadence-smoke bucket and local Kafka. The smoke test creates
a unique topic, uploads a generated file, simulates an embedding outage and verifies
recovery, removes the test object and rolls back its database schema.

```powershell
python -B tests/test_document_index.py
python -B tests/smoke_local_rag.py --kafka --s3
```
