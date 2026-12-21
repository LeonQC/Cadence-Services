"""Render the Cadence application stack. Uses only the Python standard library."""
import json
import sys

REGISTRY = {"api": "${Foundation}-api", "ui": "${Foundation}-ui"}
PORTS = {"Api": 8000, "Auth": 8201, "Ai": 8100, "Bff": 8200, "Web": 8080}
WORKERS = {
    "Publisher": ["document_worker", "publish"],
    "Indexer": ["document_worker", "index"],
    "Comments": ["comment_indexer"],
    "Vectors": ["retrieval_worker"],
}
KEYS = {
    "Auth": "TODOAPP_DATABASE_URL SECRET_KEY CADENCE_PROFILE_KEY CADENCE_INTERNAL_KEY "
            "CADENCE_SIGNING_PEM CADENCE_JWKS_JSON GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET",
    "Bff": "CADENCE_INTERNAL_KEY CADENCE_SESSION_KEY",
    "Ai": "CADENCE_VECTOR_DATABASE CADENCE_RAG_SECRET CADENCE_LITELLM_API_KEY",
    "Publisher": "TODOAPP_DATABASE_URL",
    "Indexer": "TODOAPP_DATABASE_URL",
    "Comments": "TODOAPP_DATABASE_URL",
    "Vectors": "CADENCE_VECTOR_DATABASE CADENCE_INDEX_KEY",
}
READ = {"Indexer":"projects/*/documents/*", "Comments":"comments/*"}
DEPENDENCIES = {"Api":["Auth", "Ai"], "Bff":["Api", "Auth"], "Vectors":["Api"]}
SERVERS = {"Auth", "Ai", "Api"}
GROUPS = {"Publisher":"Documents", "Indexer":"Documents", "Comments":"Documents"}


def ref(name):
    return {"Ref": name}


def arn(name):
    return {"Fn::GetAtt": [name, "Arn"]}


def sub(text, **args):
    return {"Fn::Sub": [text, args] if args else text}


def imported(value):
    return {"Fn::ImportValue": sub(value)}


def string(pattern=None, **opts):
    if pattern:
        opts["AllowedPattern"] = pattern
    return dict(Type="String", **opts)


def role(statements):
    return dict(Type="AWS::IAM::Role", Properties=dict(
        AssumeRolePolicyDocument=dict(Version="2012-10-17", Statement=[dict(
            Effect="Allow", Principal={"Service":"ecs-tasks.amazonaws.com"}, Action="sts:AssumeRole",
            Condition={"StringEquals":{"aws:SourceAccount":ref("AWS::AccountId")}})]),
        Policies=[dict(PolicyName="ScopedAccess",
                       PolicyDocument=dict(Version="2012-10-17", Statement=statements))]))


def allow(resource, *actions):
    return dict(Effect="Allow", Action=list(actions), Resource=resource)


def kafka_permissions(name):
    cluster = ref("MskArn")
    suffix = {"Fn::Select": [1, {"Fn::Split": [":cluster/", cluster]}]}

    def resource(kind, value):
        return sub("arn:${AWS::Partition}:kafka:${AWS::Region}:${AWS::AccountId}:"
                   +kind+"/${ClusterPath}/"+value, ClusterPath=suffix)

    docs = resource("topic", "cadence.document.events")
    updates = resource("topic", "cadence.retrieval.refresh.v1")
    if name == "Publisher":
        return [allow(cluster, "kafka-cluster:Connect", "kafka-cluster:WriteDataIdempotently"),
                allow([docs, updates], "kafka-cluster:DescribeTopic", "kafka-cluster:WriteData")]
    group = "cadence.document-indexer.v1" if name == "Indexer" else "cadence.retrieval.scopes.v2"
    return [allow(cluster, "kafka-cluster:Connect"),
            allow(docs if name == "Indexer" else updates, "kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"),
            allow(resource("group", group), "kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup")]


def task(resources, name):
    repo = imported(REGISTRY["ui" if name == "Web" else "api"])
    execution = name+"Execution"
    statements = [
        allow("*", "ecr:GetAuthorizationToken"),
        allow(sub("arn:${AWS::Partition}:ecr:${AWS::Region}:${AWS::AccountId}:repository/${Repo}", Repo=repo),
              "ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"),
        allow(arn("Logs"), "logs:CreateLogStream", "logs:PutLogEvents"),
    ]
    image = sub("${AWS::AccountId}.dkr.ecr.${AWS::Region}.${AWS::URLSuffix}/${Repo}@${Digest}",
                Repo=repo, Digest=ref("UiDigest" if name == "Web" else "Digest"))
    container = dict(Name=name.lower(), Essential=True, Image=image, LogConfiguration=dict(
        LogDriver="awslogs", Options={"awslogs-group":ref("Logs"), "awslogs-region":ref("AWS::Region"),
                                      "awslogs-stream-prefix":name.lower()}))
    if name in KEYS:
        secret = name+"SecretArn"
        statements.append(allow(ref(secret), "secretsmanager:GetSecretValue"))
        container["Secrets"] = [dict(Name=k, ValueFrom=sub("${"+secret+"}:"+k+"::"))
                                for k in KEYS[name].split()]
    if name in ("Auth", "Bff", "Ai"):
        token = imported("${DataStack}-redis-token")
        statements.append(allow(token, "secretsmanager:GetSecretValue"))
        container["Secrets"].append(dict(Name="CADENCE_REDIS_TOKEN", ValueFrom=token))
    resources[execution] = role(statements)
    definition = dict(Cpu="512", Memory="1024", NetworkMode="awsvpc", RequiresCompatibilities=["FARGATE"],
                      RuntimePlatform=dict(CpuArchitecture="X86_64", OperatingSystemFamily="LINUX"),
                      ExecutionRoleArn=arn(execution), ContainerDefinitions=[container])
    permissions = []
    if name in READ:
        path = sub("arn:${AWS::Partition}:s3:::${Bucket}/"+READ[name], Bucket=imported("${Foundation}-files"))
        permissions.append(allow(path, "s3:GetObject"))
    if name in ("Publisher", "Indexer", "Vectors"):
        permissions.extend(kafka_permissions(name))
    if permissions:
        access = name+("Read" if name in READ else "Runtime")
        resources[access] = role(permissions)
        definition["TaskRoleArn"] = arn(access)
    env = {} if name == "Web" else dict(CADENCE_CONTAINER="1", CADENCE_EXTERNAL_MIGRATIONS="1")
    if name in ("Auth", "Bff", "Ai"):
        env["CADENCE_REDIS_HOST"] = imported("${DataStack}-redis-host")
    if name in ("Auth","Bff"):
        env.update(FRONTEND_URL=ref("Origin"), CADENCE_BFF_ENABLED="1")
    if name == "Auth":
        env.update(CADENCE_DB_ROLE="auth", GOOGLE_REDIRECT_URI=sub("${Origin}/auth/google/callback"))
    if name == "Bff":
        env["CADENCE_SPLIT_AUTH"] = "1"
    if name == "Ai":
        env.update(CADENCE_LITELLM_MODEL=ref("Model"), CADENCE_LITELLM_BASE_URL=ref("ModelEndpoint"),
                   CADENCE_LITELLM_OUTPUT_MODE="extractive")
    if name in ("Publisher","Indexer","Vectors"):
        env.update(CADENCE_KAFKA_BOOTSTRAP_SERVERS=ref("Brokers"), CADENCE_RETRIEVAL_SPLIT="1",
                   CADENCE_KAFKA_AUTH="msk-iam")
    if name in READ:
        env.update(CADENCE_S3_BUCKET=imported("${Foundation}-files"), CADENCE_S3_REGION=ref("AWS::Region"))
    if name == "Vectors":
        env.update(CADENCE_TEI_URL=ref("EmbeddingUrl"), CADENCE_TEI_MODEL=ref("EmbeddingModel"))
    if env:
        container["Environment"] = [dict(Name=k,Value=v) for k,v in env.items()]
    if name in WORKERS:
        container["Command"] = ["python","-m",*WORKERS[name]]
    else:
        port = PORTS[name]
        container["PortMappings"] = [dict(Name=name.lower(), ContainerPort=port)]
        if name == "Web":
            container["Command"] = ["nginx","-c","/etc/nginx/cadence-static.conf","-g","daemon off;"]
            check = ["wget","-q","-O","/dev/null","http://127.0.0.1:8080/"]
        else:
            module = {"Auth":"auth_service","Bff":"web_bff","Ai":"rag_service"}[name]
            container["Command"] = ["python","-m","uvicorn",module+":app","--host","0.0.0.0",
                                    "--port",str(port),"--no-access-log"]
            path = {"Auth":"/.well-known/jwks.json","Bff":"/health/live","Ai":"/health"}[name]
            check = ["python","-c",f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{port}{path}',timeout=3)"]
        container["HealthCheck"] = dict(Command=["CMD", *check], Interval=30, Timeout=5, StartPeriod=60, Retries=3)
    resources[name+"Task"] = dict(Type="AWS::ECS::TaskDefinition", Properties=definition)


def service(resources, name):
    props = dict(Cluster=ref("Cluster"), LaunchType="FARGATE", PlatformVersion="1.4.0",
                 DesiredCount=ref(name+"Count"), TaskDefinition=ref(name+"Task"),
                 DeploymentConfiguration=dict(DeploymentCircuitBreaker=dict(Enable=True, Rollback=True),
                                              MinimumHealthyPercent=100, MaximumPercent=200),
                 NetworkConfiguration=dict(AwsvpcConfiguration=dict(
                     AssignPublicIp="DISABLED", Subnets=ref("AppSubnets"),
                     SecurityGroups=[ref(GROUPS.get(name,name)+"Group")])))
    if name in ("Web","Bff"):
        props.update(HealthCheckGracePeriodSeconds=75, LoadBalancers=[dict(
            ContainerName=name.lower(), ContainerPort=PORTS[name], TargetGroupArn=ref(name+"Target"))])
    if name in SERVERS or name in DEPENDENCIES:
        connect = dict(Enabled=True, Namespace=arn("Namespace"))
        if name in SERVERS:
            connect["Services"] = [dict(PortName=name.lower(), ClientAliases=[
                dict(DnsName=name.lower(), Port=PORTS[name])])]
        props["ServiceConnectConfiguration"] = connect
    resource = dict(Type="AWS::ECS::Service", Properties=props)
    if name in DEPENDENCIES:
        resource["DependsOn"] = [x+"Service" for x in DEPENDENCIES[name]]
    resources[name+"Service"] = resource


def template():
    digest = string("sha256:[0-9a-f]{64}")
    params = dict(Foundation=string("[a-zA-Z][a-zA-Z0-9-]{0,127}"), Cluster=string(MinLength=1),
                  DataStack=string("[a-zA-Z][a-zA-Z0-9-]{0,127}"),
                  AppSubnets={"Type":"List<AWS::EC2::Subnet::Id>"}, ApiTask=string(MinLength=1),
                  WebTarget=string(MinLength=1), BffTarget=string(MinLength=1),
                  Digest=digest, UiDigest=digest, Origin=string("https://[a-zA-Z0-9.-]+"),
                  Model=string(MinLength=1), ModelEndpoint=string("https?://[a-zA-Z0-9.-]+(:[0-9]+)?/v1"),
                  MskArn=string("arn:aws:kafka:[a-z0-9-]+:[0-9]{12}:cluster/[a-zA-Z0-9-]+/[a-zA-Z0-9-]+"),
                  Brokers=string("[a-zA-Z0-9.-]+:9098(,[a-zA-Z0-9.-]+:9098)*"),
                  EmbeddingUrl=string("https?://[a-zA-Z0-9.-]+(:[0-9]+)?"),
                  EmbeddingModel=string(MinLength=1, Default="Qwen/Qwen3-Embedding-0.6B"))
    resources = dict(
        Logs=dict(Type="AWS::Logs::LogGroup", Properties=dict(RetentionInDays=14)),
        Namespace=dict(Type="AWS::ServiceDiscovery::HttpNamespace",
                       Properties=dict(Name=sub("${AWS::StackName}-internal"))))
    for name in [*PORTS, *WORKERS]:
        params[GROUPS.get(name,name)+"Group"] = {"Type":"AWS::EC2::SecurityGroup::Id"}
        params[name+"Count"] = dict(Type="Number", MinValue=0, MaxValue=10, Default=0)
        if name in KEYS:
            params[name+"SecretArn"] = string("arn:aws:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[a-zA-Z0-9/_+=.@-]+")
        if name != "Api":
            task(resources, name)
        service(resources, name)
    return dict(AWSTemplateFormatVersion="2010-09-09",
                Description="Private Cadence staging services. All desired counts default to zero.",
                Parameters=params, Resources=resources)


if __name__ == "__main__":
    output = json.dumps(template(), separators=(",",":"))
    if len(output.encode()) > 51200:
        sys.exit("Template exceeds inline size limit")
    print(output)
