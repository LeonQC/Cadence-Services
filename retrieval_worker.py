"""Persist Kafka notifications before acknowledgement, then reconcile current revisions."""
import json
import logging
import os
import threading
import time
from uuid import UUID

import httpx
from confluent_kafka import Consumer, KafkaException
from sqlalchemy import text

from knowledge_index import passages, BATCH_SIZE
from knowledge_search import Encoder
from vector_store import database, initialize
from kafka_transport import broker_config

TOPIC = "cadence.retrieval.refresh.v1"


def consume():
    consumer = Consumer({**broker_config(),
                         # A separate group replays events that old project-only consumers
                         # may already have acknowledged during the rolling upgrade.
                         "group.id":"cadence.retrieval.scopes.v2", "enable.auto.commit":False,
                         "auto.offset.reset":"earliest"})
    try:
        consumer.subscribe([TOPIC])
        while True:
            msg = consumer.poll(1)
            if msg is None:
                continue
            if msg.error():
                raise KafkaException(msg.error())
            try:
                event = json.loads(msg.value())
                pid, eid = int(event["project_id"]), UUID(str(event["event_id"]))
                if not 0 < abs(pid) < 2**31:
                    raise ValueError()
            except (KeyError, ValueError, TypeError):
                logging.warning("Ignored malformed refresh at offset %s", msg.offset())
            else:
                with database().begin() as conn:
                    conn.execute(text("""
                      INSERT INTO refresh_jobs(project_id,event_id) VALUES (:p,:e)
                      ON CONFLICT(project_id) DO UPDATE SET event_id=excluded.event_id,
                        attempts=0,due=now() WHERE refresh_jobs.event_id<>excluded.event_id
                    """), {"p":pid, "e":eid})
            consumer.commit(message=msg, asynchronous=False)
    finally:
        consumer.close()


def rebuild(pid, eid, encoder):
    res = httpx.get(f"http://api:8000/internal/retrieval/{pid}", timeout=30, trust_env=False,
                    headers={"Authorization":"Bearer "+os.environ["CADENCE_INDEX_KEY"]})
    res.raise_for_status()
    with database().connect() as conn:
        existing = {tuple(row) for row in conn.execute(text("""
            SELECT DISTINCT kind,source_id,page,revision,model FROM embeddings WHERE project_id=:p
        """), {"p":pid})}
    wanted, records = set(), []
    for row in res.json():
        key = (row["kind"], row["source_id"], row["page"], row["revision"], encoder.model)
        chunks = list(passages(row["body"]))
        if not chunks:
            continue
        wanted.add(key)
        if key in existing:
            continue
        title = f"{row['identifier'] or ''} {row['title']}".strip()
        for start in range(0, len(chunks), BATCH_SIZE):
            batch = chunks[start:start+BATCH_SIZE]
            vectors = encoder.embed([title+"\n"+chunk for chunk in batch])
            for i, vector in enumerate(vectors, start):
                records.append((pid, *key, i, json.dumps(vector)))
    with database().begin() as conn:
        if not conn.execute(text("""
            DELETE FROM refresh_jobs WHERE project_id=:p AND event_id=:e RETURNING project_id
        """), {"p":pid,"e":eid}).first():
            return  # superseded while embedding
        for key in existing - wanted:
            conn.exec_driver_sql("""
              DELETE FROM embeddings WHERE project_id=%s AND kind=%s AND source_id=%s
                AND page=%s AND revision=%s AND model=%s
            """, (pid,*key))
        if records:
            conn.exec_driver_sql("""
              INSERT INTO embeddings(project_id,kind,source_id,page,revision,model,chunk,embedding)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s::vector)
            """, records)
    logging.info("Project %d reconciled, %d new chunks", pid, len(records))


def main():
    logging.basicConfig(level=logging.INFO)
    if os.getenv('CADENCE_EXTERNAL_MIGRATIONS') != '1':
        initialize()
    encoder = Encoder.configured()
    if not encoder:
        raise RuntimeError("Configure TEI")
    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    while thread.is_alive():
        with database().connect() as conn:
            job = conn.execute(text("""
              SELECT project_id,event_id FROM refresh_jobs WHERE due<=now() ORDER BY due LIMIT 1
            """)).first()
        if not job:
            time.sleep(1)
            continue
        try:
            rebuild(*job, encoder)
        except Exception as exc:
            logging.warning("Refresh deferred for project %s (%s)", job[0], type(exc).__name__)
            with database().begin() as conn:
                conn.execute(text("""
                  UPDATE refresh_jobs SET attempts=attempts+1,
                    due=now()+make_interval(secs=>least(300,power(2,least(9,attempts+1)))::int)
                  WHERE project_id=:p AND event_id=:e
                """), {"p":job[0],"e":job[1]})
    raise RuntimeError("Kafka consumer stopped")


if __name__ == "__main__":
    main()
