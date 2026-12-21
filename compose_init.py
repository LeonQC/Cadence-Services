"""Bootstrap only the isolated development stack."""
import os
import time


def main():
    if os.getenv("CADENCE_CONTAINER") != "1":
        raise RuntimeError("Run via Compose")
    import main as business  # applies business migrations before parallel startup
    from knowledge_index import init_schema
    from document_worker import init_topic
    from document_storage import client

    split = os.getenv("CADENCE_RETRIEVAL_SPLIT") == "1"
    if split:
        import retrieval_events
        retrieval_events.install()
    else:
        init_schema()
    bucket = os.environ["CADENCE_S3_BUCKET"]
    for attempt in range(12):
        try:
            storage = client()
            if not any(b["Name"] == bucket for b in storage.list_buckets()["Buckets"]):
                storage.create_bucket(Bucket=bucket)
            storage.head_bucket(Bucket=bucket)
            init_topic()
            if split:
                init_topic(retrieval_events.TOPIC)
            return
        except Exception as exc:
            print("Storage or Kafka bootstrap", type(exc).__name__, flush=True)
            if attempt == 11:
                raise
            time.sleep(3)


if __name__ == "__main__":
    main()
