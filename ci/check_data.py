"""Disposable Linux Docker test for local broker replay and vector role boundaries."""
import json
from pathlib import Path
import secrets
import subprocess
from contextlib import ExitStack


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, timeout=120, **kwargs).strip()


def run():
    root = Path(__file__).resolve().parents[1]
    config = json.loads(docker("compose","config","--format","json","kafka",cwd=root))["services"]["kafka"]
    with ExitStack() as stack:
        network = "cadence-check-" + secrets.token_hex(6)
        docker("network","create","--internal",network)
        stack.callback(docker,"network","rm",network)

        def start(alias, image, env):
            flags = [item for k,v in env.items() for item in ("-e", k+"="+str(v))]
            cid = docker("run","--rm","-d","--network",network,"--network-alias",alias,*flags,image)
            stack.callback(docker,"stop","-t","5",cid)

        start("kafka",config["image"],config["environment"])
        start("pg","pgvector/pgvector:pg17-trixie",{"POSTGRES_PASSWORD":"temporary-test"})
        docker("run","--rm","-i","--network",network,"cadence-ci-api:local","python","-",input="""
import os, time, socket, secrets
os.environ.update(CADENCE_VECTOR_DATABASE="postgresql+psycopg://postgres:temporary-test@pg/postgres",
                  CADENCE_VECTOR_READER_PASSWORD=secrets.token_hex(24))
import vector_store
from sqlalchemy import text
for i in range(60):
    try:
        with vector_store.database().connect() as db:
            db.execute(text("select 1"))
        with socket.create_connection(("kafka",9092),timeout=2):
            break
    except Exception:
        time.sleep(1)
else:
    raise RuntimeError("temporary services unavailable")
vector_store.initialize()
vector_store.initialize()
with vector_store.database().connect() as db:
    for table,op,expected in [("embeddings","SELECT",True),("embeddings","UPDATE",False),
                              ("refresh_jobs","SELECT",False)]:
        assert db.scalar(text("SELECT has_table_privilege('cadence_search',:t,:op)"),
                         {"t":table,"op":op}) is expected
""")
        print("PASS pgvector initialization, re-run and read-only grants")
        docker("run","--rm","--network",network,"-v",f"{root/'tests'}:/app/tests:ro",
               "-e","CADENCE_KAFKA_BOOTSTRAP_SERVERS=kafka:9092",
               "cadence-ci-api:test","python","-B","tests/test_document_index.py","--kafka")
        print("PASS Kafka document replay")


if __name__ == "__main__":
    run()
