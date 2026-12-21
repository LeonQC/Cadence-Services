"""Publish the document outbox and consume indexing jobs.

Run in separate terminals with `python -m document_worker publish` and
`python -m document_worker index`. The HTTP API never waits on Kafka.
"""
import argparse
import json
import logging
import os
import subprocess
import sys
import time
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

import document_storage
from database import SessionLocal
from document_models import DocumentEvent, VectorJob, DocumentPage, ProjectDocument
from models import utcnow

log = logging.getLogger(__name__)
TOPIC = os.getenv("CADENCE_KAFKA_DOCUMENT_TOPIC", "cadence.document.events")
BROKER = os.getenv("CADENCE_KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9092")
GROUP = os.getenv("CADENCE_KAFKA_DOCUMENT_GROUP", "cadence.document-indexer.v1")
EVENT_TYPE = "document.uploaded.v1"


def broker_config():
    from kafka_transport import broker_config as transport
    return transport(BROKER)


def event_payload(row):
    return {"type": EVENT_TYPE, "event_id": row.id, "workspace_id": row.workspace_id,
            "project_id": row.project_id, "document_id": row.document_id}


def publish_pending(send):
    with SessionLocal() as db:
        events = [event_payload(row) for row in db.query(DocumentEvent).filter(
            DocumentEvent.published_at.is_(None)).order_by(DocumentEvent.created_at, DocumentEvent.id).limit(20)]
    for event in events:
        key = f"{event['workspace_id']}:{event['document_id']}"
        send(key, event)
        # A crash between the broker acknowledgement and this commit permits
        # redelivery. The index transaction below handles that case.
        with SessionLocal() as db:
            db.query(DocumentEvent).filter(
                DocumentEvent.id == event["event_id"], DocumentEvent.published_at.is_(None)
            ).update({"published_at": utcnow()})
            db.commit()
    return len(events)


def parse_in_child(pdf, ext="pdf"):
    try:
        child = subprocess.run([sys.executable, "-B", "-m", "document_pdf", ext], input=pdf,
                               capture_output=True, timeout=40, check=False)
    except subprocess.TimeoutExpired:
        return {"error": "Document parsing timed out. Try a smaller file."}
    if child.returncode:
        # An incomplete worker installation should leave the job retryable.
        raise RuntimeError("Document parser process failed; check worker dependencies and configuration")
    return json.loads(child.stdout)


def event_fields(event):
    if not isinstance(event, dict) or event.get("type") != EVENT_TYPE:
        return None
    try:
        event_id = str(UUID(event["event_id"]))
        document_id = str(UUID(event["document_id"]))
        workspace = event["workspace_id"]
        project = event["project_id"]
        if type(workspace) is not int or type(project) is not int:
            return None
    except (KeyError, ValueError, AttributeError, TypeError):
        return None
    return event_id, document_id, workspace, project


def index_document(event, reader=parse_in_child):
    fields = event_fields(event)
    if fields is None:
        log.warning("Ignored an invalid document event")
        return False
    event_id, document_id, workspace_id, project_id = fields
    with SessionLocal() as db:
        # Read original bytes only for a real, still-pending upload with
        # matching scope and a row created by the authenticated API.
        row = (db.query(ProjectDocument)
               .join(DocumentEvent, DocumentEvent.document_id == ProjectDocument.id)
               .filter(DocumentEvent.id == event_id, DocumentEvent.workspace_id == workspace_id,
                       DocumentEvent.project_id == project_id, ProjectDocument.project_id == project_id,
                       ProjectDocument.id == document_id, ProjectDocument.status == "queued").first())
        if row is None:
            return False
        content = document_storage.read(db, row)
    result = parse_in_child(content, row.name.rpartition(".")[2].lower()) if reader is parse_in_child else reader(content)
    error = result.get("error")
    with SessionLocal() as db:
        # Conditional update and page writes use one transaction. Only one
        # consumer can win even if a message was replayed during a rebalance.
        updated = db.query(ProjectDocument).filter_by(
            id=document_id, project_id=project_id, status="queued"
        ).update({"status": "failed" if error else "ready", "page_count": result.get("page_count"), "error": error})
        if updated != 1:
            return False
        if not error:
            if os.getenv("CADENCE_RETRIEVAL_SPLIT") != "1":
                db.add(VectorJob(document_id=document_id))
            db.add_all(DocumentPage(document_id=document_id, number=number, text=text)
                       for number, text in result["pages"])
        db.commit()
    log.info("Document %s: %s", document_id, "failed" if error else "ready")
    return True


def kafka_sender(producer, topic=TOPIC):
    from confluent_kafka import KafkaException

    def send(key, event):
        results = []
        producer.produce(topic, key=key, value=json.dumps(event),
                         on_delivery=lambda error, _: results.append(error))
        if producer.flush(12) or not results:
            raise RuntimeError("Kafka delivery timed out")
        if results[0] is not None:
            raise KafkaException(results[0])
    return send


def run_publisher():
    from confluent_kafka import KafkaException, Producer

    producer = Producer({**broker_config(), "enable.idempotence": True,
                         "message.timeout.ms": 10000})
    send = kafka_sender(producer)
    split = os.getenv("CADENCE_RETRIEVAL_SPLIT") == "1"
    if split:
        import retrieval_events
        notify = kafka_sender(producer, retrieval_events.TOPIC)
    while True:
        try:
            pending = publish_pending(send)
            if split:
                pending += retrieval_events.publish(notify)
            if not pending:
                time.sleep(1)
        except (SQLAlchemyError, KafkaException, RuntimeError, BufferError) as exc:
            log.warning("Outbox remains pending (%s); retrying", type(exc).__name__)
            time.sleep(4)


def handle_message(consumer, message):
    from confluent_kafka import KafkaException

    if message.error():
        raise KafkaException(message.error())
    try:
        event = json.loads(message.value())
    except (ValueError, TypeError):
        event = None
    index_document(event)
    for partition in consumer.commit(message=message, asynchronous=False):
        if partition.error:
            raise KafkaException(partition.error)


def run_indexer():
    from confluent_kafka import Consumer, KafkaException

    while True:
        consumer = Consumer({**broker_config(), "group.id": GROUP, "auto.offset.reset": "earliest",
                             "enable.auto.commit": False, "allow.auto.create.topics": False})
        consumer.subscribe([TOPIC])
        try:
            while True:
                message = consumer.poll(1)
                if message is not None:
                    handle_message(consumer, message)
        except (SQLAlchemyError, KafkaException, RuntimeError) as exc:
            log.warning("Document event left uncommitted (%s); retrying", type(exc).__name__)
        finally:
            consumer.close()
        time.sleep(4)


def init_topic(name=TOPIC):
    from confluent_kafka import KafkaError, KafkaException
    from confluent_kafka.admin import AdminClient, NewTopic

    admin = AdminClient(broker_config())
    topic = NewTopic(name, num_partitions=1, replication_factor=1)
    try:
        admin.create_topics([topic], request_timeout=10)[name].result()
        log.info("Created %s", name)
    except KafkaException as exc:
        if exc.args[0].code() != KafkaError.TOPIC_ALREADY_EXISTS:
            raise
        log.info("Topic %s already exists", name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init-topic", "publish", "index"))
    command = parser.parse_args().command
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    actions = {"init-topic": init_topic, "publish": run_publisher, "index": run_indexer}
    try:
        actions[command]()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
