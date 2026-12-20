"""Replay a test document event twice on an isolated Kafka topic."""
import time
from uuid import uuid4

import document_worker as worker


def kafka_deliver_twice():
    from confluent_kafka import Consumer, Producer
    from confluent_kafka.admin import AdminClient, NewTopic

    suffix = uuid4().hex
    topic_name = f"cadence.document.smoke.{suffix}"
    config = worker.broker_config()
    admin = AdminClient(config)
    consumer = None
    created = False
    try:
        topic = NewTopic(topic_name, num_partitions=1, replication_factor=1)
        admin.create_topics([topic], request_timeout=10)[topic_name].result()
        created = True
        producer = Producer({**config, "enable.idempotence": True, "message.timeout.ms": 10000})
        send = worker.kafka_sender(producer, topic_name)

        def simulate_crash(key, payload):
            send(key, payload)
            raise RuntimeError("Simulated crash after broker acknowledgement")

        try:
            worker.publish_pending(simulate_crash)
        except RuntimeError as exc:
            if str(exc) != "Simulated crash after broker acknowledgement":
                raise
        else:
            raise AssertionError("Expected a simulated crash")
        assert worker.publish_pending(send) == 1
        consumer = Consumer({**config, "group.id": "cadence-doc-smoke-" + suffix, "enable.auto.commit": False,
                             "auto.offset.reset": "earliest"})
        consumer.subscribe([topic_name])
        deadline = time.monotonic() + 30
        handled = 0
        while handled < 2 and time.monotonic() < deadline:
            message = consumer.poll(1)
            if message is not None:
                worker.handle_message(consumer, message)
                handled += 1
        assert handled == 2, f"Expected two actual Kafka messages, got {handled}"
    finally:
        if consumer:
            consumer.close()
        if created:
            admin.delete_topics([topic_name], request_timeout=10)[topic_name].result()
