# Cadence AWS staging preparation

The optional application stack defines nine services with zero replicas by default. No AWS credentials are needed to lint them.
The current GitHub publish workflow targets GHCR. The Fargate definition needs an ECR digest.

## Network and stack order

These are inputs for a future staging change set. Nothing in CI provisions AWS resources. Choose one region, review account quotas, available AZs and costs first. Use separate stack names and keep the output mapping below. The network is IPv4 only.

| Order | Template | Inputs and outputs |
| --- | --- | --- |
| 1 | network.yaml | Pick an unused private /16 via NetworkPrefix. The default is 10.42. The first two AZs each receive an edge, application and data /24. |
| 2 | foundation.yaml | Set Vpc to VpcId and PrivateSubnets to DataSubnets. Retain the cluster, bucket, registry and security group outputs. |
| 3 | access.yaml | Supply the same VpcId as Vpc. Use foundation TaskSecurityGroup as ApiGroup and CoreSecurityGroup as CoreGroup. Attach each returned group only to the corresponding service. |
| 4 | data.yaml | Pass network DataSubnets, a unique MSK ClusterName and the access outputs IdentityDbGroupId, VectorDbGroupId, RedisGroupId and BrokerGroupId as the matching parameters without Id. |
| 5 | api.yaml | Use the foundation stack name, data stack name (DataStack), immutable image digest, public origin and API secret ARN. This registers only the API task definition. |
| 6 | edge.yaml | Required for the application stack. Supply VpcId as Vpc, EdgeSubnets, EdgeGroupId as EdgeGroup, a regional ACM certificate ARN and a restricted staging client IPv4 CIDR. |
| 7 | Rendered services.json | See Application stack below. |

AppSubnets are for Fargate tasks with public IP assignment disabled. DataSubnets have no internet default route. Both application route tables use an S3 gateway endpoint. Single NAT is the staging default and routes both zones through A. This adds a zone dependency and may incur cross-zone transfer. Choose per-zone for independent NAT routes. NAT gateways, public IPv4 addresses and the ALB add charges even with little traffic.

Access rules pair the source and destination groups. The data stack attaches the database, Redis and broker groups. Embedding, reranking and gateway groups reserve connections for future deployments. MSK uses private IAM over TLS on port 9098. Local Docker keeps port 9092. Internal HTTP and unrestricted outbound HTTPS destinations remain staging assumptions. The loopback-only port 1 rules suppress implicit all-destination egress. Review the service policy before enabling additional connections.

HTTPS routes /api/*, /auth/*, /invite/* and the GitHub account callback through the BFF. Default traffic goes to the web target. The separate GitHub webhook receiver is not exposed. Register private service IPs through ECS using WebTarget and BffTarget. Check both target groups before switching DNS. Use an alias to Endpoint with HostedZone, and keep the frontend origin and OAuth callback URLs on the certificate hostname. The staging client restriction must include test clients. No public port 80 listener is created.

Remove services first, then edge and API, then data, access, foundation and network. Both services and API import data stack exports. The group IDs passed as parameters do not enforce stack deletion order. Keep retained objects and snapshots in the cost inventory.

## Private data services

Even with zero ECS replicas, this stack adds two billable single-AZ PostgreSQL 17 instances, two ElastiCache nodes and MSK Serverless. Check engine and instance availability in the selected region. RDS snapshots survive stack deletion. This stack creates empty databases and does not copy local data.

- Use AuthHost for identity and RetrievalHost for retrieval. Reserve the RDS-managed administrator secrets for bootstrapping limited logins. Configure verify-full and the RDS CA bundle for database connections. Check vector extension availability and apply migrations below before enabling workers.
- API, Auth, Bff and Ai import RedisHost and RedisCredentialArn through DataStack. ECS injects CADENCE_REDIS_HOST and CADENCE_REDIS_TOKEN for verified TLS. Coordinate token rotation with ElastiCache and replace tasks during the overlap. Local REDIS_URL stays unchanged.
- After provisioning, obtain Brokers with `aws kafka get-bootstrap-brokers --cluster-arn <MskArn> --query BootstrapBrokerStringSaslIam --output text`. Use a separate authorized job in the VPC to create both topics below. Runtime tasks cannot create topics. Publisher writes both topics. Indexer and Vectors consume only their assigned topic and group. Check [MSK IAM permissions](https://docs.aws.amazon.com/msk/latest/developerguide/iam-access-control-use-cases.html) and [broker ports](https://docs.aws.amazon.com/msk/latest/developerguide/port-info.html).

## Application stack

Render the seventh template locally from Cadence-Services. Standard output is a compact CloudFormation JSON document with no credential values. Windows PowerShell users should use ASCII here to avoid UTF-16 output.

```powershell
python -B deploy/aws/services.py | Set-Content -Encoding ascii "$env:TEMP/cadence-services.json"
```

The template defines nine Fargate services and eight task definitions. ApiTask references the existing api.yaml task revision. All counts default to zero. Creating a stack still provisions resources and can incur charges. Review a change set with IAM capabilities before provisioning.

| Parameter | Source |
| --- | --- |
| Foundation, Cluster | Foundation stack name and ClusterName output |
| AppSubnets | Network AppSubnets output |
| ApiTask, ApiGroup | API TaskDefinition ARN with revision and foundation TaskSecurityGroup |
| WebGroup, BffGroup, AuthGroup, AiGroup, DocumentsGroup, VectorsGroup | Corresponding GroupId outputs of access.yaml |
| WebTarget, BffTarget | Target group ARNs from edge.yaml, already associated with the listener |
| Digest, UiDigest | Matching backend release and cloud-capable UI image sha256 digests in the two ECR repos |
| Origin | Same HTTPS origin as api.yaml, without trailing slash |
| ModelEndpoint, Model | Private LiteLLM base URL ending in /v1 and its configured extractive model alias |
| EmbeddingUrl, EmbeddingModel | Same TEI endpoint and model as api.yaml |
| DataStack, MskArn | Data stack name and its MskArn output |
| Brokers | Private IAM bootstrap addresses with port 9098, comma-separated without spaces |

Use distinct Secrets Manager JSON objects in the deployment region. Pass their full ARNs. Each execution role can read its service secret. Redis clients also read the shared cache token. Fields are strings. Share matching values where specified, without sharing the entire secret object. The signing PEM must contain real newlines after JSON decoding. The public JWKS must be serialized as a string and its first key must correspond to the active signing key.

| Parameter | JSON keys |
| --- | --- |
| AuthSecretArn | TODOAPP_DATABASE_URL, SECRET_KEY, CADENCE_PROFILE_KEY, CADENCE_INTERNAL_KEY, CADENCE_SIGNING_PEM, CADENCE_JWKS_JSON, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET |
| BffSecretArn | CADENCE_INTERNAL_KEY, CADENCE_SESSION_KEY |
| AiSecretArn | CADENCE_VECTOR_DATABASE, CADENCE_RAG_SECRET, CADENCE_LITELLM_API_KEY |
| PublisherSecretArn | TODOAPP_DATABASE_URL |
| IndexerSecretArn | TODOAPP_DATABASE_URL |
| CommentsSecretArn | TODOAPP_DATABASE_URL |
| VectorsSecretArn | CADENCE_VECTOR_DATABASE, CADENCE_INDEX_KEY |

Use separate database logins. Auth connects to the identity database. Publisher, Indexer and Comments connect to core. Vectors uses a writer login for the vector database. AI uses the read-only cadence_search login. Match BFF and Auth internal keys, Auth and API profile keys and public JWKS, API and AI RAG secrets, and API and Vectors index keys. BFF needs a Fernet session key. Use the same Redis service for API, BFF, AI and Auth. Configure Google callback at Origin/auth/google/callback. Only the document and comment indexers have S3 read roles, restricted to their respective key prefixes. The API retains its separate attachment role.

### Before increasing counts

1. Provide the private identity and pgvector databases, Redis, Kafka, model gateway and TEI. Provide network reachability for ECR, Secrets Manager, CloudWatch Logs and S3. Service Connect supplies auth:8201, ai:8100 and api:8000 inside the application stack. External dependencies require their own private DNS. The Docker host reranker is not configured here. Internal HTTP remains a staging limitation. Do not use real confidential data until authenticated encrypted transport is configured.
2. Run explicit migration jobs using dedicated temporary credentials. Apply the core migration below and run retrieval_events.install() on core. For a fresh identity schema, use the Auth role setting CADENCE_DB_ROLE=auth and the initialization code in routers/auth.py in an isolated migration job with CADENCE_EXTERNAL_MIGRATIONS=0. For the vector database run vector_store.initialize() with a migration login and CADENCE_VECTOR_READER_PASSWORD. Grant the worker login the needed table privileges. Pre-create the cadence.document.events and cadence.retrieval.refresh.v1 Kafka topics. Never run the local Compose bootstrap against cloud storage.
3. Start Auth and Ai first, then Api, then Bff and Web. Increase Publisher, Indexer, Comments and Vectors individually once the stores and topics are ready. Each parameter uses the service name followed by Count. Use one staging replica initially. Inspect CloudWatch logs and target health. Use a staging test account to verify login, attachment round trips, indexing and AI answers before switching DNS.
4. For a release, update the immutable image digests and ApiTask revision together. Replace tasks after secret rotation. The ECS circuit breaker can roll back failed deployments with a previous completed deployment. It cannot roll back data migrations. Remove the application stack before edge and access.

## Boundaries

1. Review foundation.yaml in a staging account with an existing VPC and at least two private database subnets in distinct availability zones. It provisions two private immutable ECR repositories, a Fargate cluster, a private versioned S3 bucket and one encrypted single-AZ PostgreSQL instance for core data. The foundation grants API access to the core database. The access stack adds the document worker group and restricts API traffic to the defined peers.
2. Review a change set and cost before creating resources. RDS, Secrets Manager, stored objects, images, logs, transfer and snapshots can incur costs. Deleting the foundation retains the bucket, its policy and repositories and snapshots the DB. Remove dependent stacks first.
3. Copy the tested linux/amd64 API image into the ApiRegistry output using a unique tag. Use its ECR sha256 digest, not a local image ID. Check the scan results. UiRegistry is reserved for the separate React repository.
4. Prepare a dedicated Secrets Manager JSON secret for this API in the same account and region using the default service encryption key. Use string values for every field listed under Secrets in api.yaml. Never paste secret values into a stack parameter or the repository.
   - TODOAPP_DATABASE_URL uses postgresql+psycopg and a limited application login on CoreHost. Configure TLS verification and the RDS trust bundle before launch. Keep the RDS-managed administrator credential separate.
   - SECRET_KEY, CADENCE_PROFILE_KEY, CADENCE_INDEX_KEY and CADENCE_RAG_SECRET must match the corresponding services. Supply the GitHub token encryption key separately from GitHub App credentials.
   - CADENCE_JWKS_JSON is the serialized public JWKS from Auth. Never put the signing private key in the API secret.
5. api.yaml takes Foundation and DataStack (stack names), Digest, Origin (public HTTPS origin without trailing slash), and ApiSecretArn. Review the two IAM roles. The execution role pulls the API image, writes logs and reads the API secret and Redis token. The runtime role uses object-level permissions on projects/*/documents/* and comments/*. Leave CADENCE_S3_ENDPOINT and static AWS keys unset. Local RustFS remains unchanged.
6. Before any rollout, run a single private migration job with a separate database migration credential and the same image. With CADENCE_EXTERNAL_MIGRATIONS=1 the explicit core command is python -c "import main; main.migrate()". Rehearse on a disposable database first. The normal API startup skips schema creation. This command does not migrate existing local data or set up the search index.
## RustFS attachment cutover

Run from Cadence-Services. Use a consistent core database snapshot with the corresponding RustFS bucket. Pause uploads, edits and deletions during the final pass and database cutover. Keep the source intact. This tool never changes database rows, removes source objects or copies unrelated bucket contents. It processes current project document and comment references only. Database-only files remain in the core database backup.

For a local read-only check with Compose running, build a separate image and use it once without changing the running API.

```powershell
docker build -t cadence-attachment-check:local .
'{"services":{"api":{"image":"cadence-attachment-check:local"}}}' | docker compose -f compose.yaml -f - run --no-deps --rm -T api python -B migrate_attachments.py
```

For AWS, run the same image in a controlled migration environment with read access to the source. Set TODOAPP_DATABASE_URL, CADENCE_S3_ENDPOINT, CADENCE_S3_BUCKET, CADENCE_S3_ACCESS_KEY, CADENCE_S3_SECRET_KEY and CADENCE_S3_REGION for the source only. Use HTTPS outside local Compose. Use a separate temporary AWS role for the destination. Allow s3:GetObject and conditional s3:PutObject on projects/*/documents/* and comments/* in the private foundation Bucket. Do not grant delete. Use the target account ID and region. Do not reuse RustFS credentials for AWS.

```powershell
python -B migrate_attachments.py --apply --bucket $bucket --owner $accountId --region $region
if ($LASTEXITCODE -ne 0) { throw "Resolve migration errors before cutover" }
python -B migrate_attachments.py --verify --bucket $bucket --owner $accountId --region $region
```

The default checks source bytes only. Apply validates size and SHA-256, writes with If-None-Match *, then reads back even when the key already exists. Verify reads both stores without writing. Requests, storage and transfer can incur charges. Rerun interrupted batches with the same inputs. Investigate conflicts separately and never force overwrite. Require successful verification and expected counts before switching services. An empty result does not establish migration success. On AWS omit the source endpoint and static credentials. Test downloads and indexing before resuming writes. To roll back before writes resume, restore the original database and storage configuration together.

## Offline checks

Run python -B ci/check.py from Cadence-Services. The GitHub workflow also runs cfn-lint 1.64.0 on six YAML templates and the rendered application template, then runs ci/network_test.py and ci/services_test.py. Local linting does not verify account permissions, subnet placement, region availability or a real RDS connection.

For a local integration check after ci/check.py builds the test image, run `python -B ci/check_data.py` with Docker running and the Compose environment configured. It starts disposable Kafka and pgvector containers on an isolated network, checks replay, repeatable initialization and reader permissions, then removes them. This does not exercise AWS IAM or cloud endpoints.
