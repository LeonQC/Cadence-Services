"""Run synthetic model and ranker comparisons locally. No production queries."""
import argparse
import json
import os
from pathlib import Path
from time import perf_counter

from dotenv import load_dotenv

load_dotenv()
os.environ["CADENCE_RERANK_URL"] = "http://127.0.0.1:8093"

from knowledge_search import rank_hits, rerank_hits
from rag_engine import Gateway, AnswerUnavailable

# Question, gold document, required fact. All candidates are fixed across runs.
DOCS = [
    "The duplicate payment investigation is scheduled for June.",
    "For duplicate payments the service must return HTTP 409.",
    "Original upload size is displayed in the document panel.",
    "PDF files larger than 10 MiB are rejected.",
    "The owner of the checkout migration is Taylor Park.",
    "Contact support@example.org to request a refund.",
    "Payment receipts are retained for 90 days.",
    "Reset links stop working after 15 minutes.",
    "Deployment requires approval by two reviewers.",
    "Support requests are reviewed on Fridays.",
]
CASES = [
    ("What is the required HTTP code for duplicate payments?", 1, "409"),
    ("What is the maximum PDF upload size?", 3, "10 MiB"),
    ("Who is responsible for the checkout migration?", 4, "Taylor Park"),
    ("Which email address handles refunds?", 5, "support@example.org"),
    ("How long do we keep payment receipts?", 6, "90 days"),
    ("When does a password reset link expire?", 7, "15 minutes"),
    ("How many reviewers must approve deployment?", 8, "two"),
    ("On which day are support requests reviewed?", 9, "Fridays"),
    ("What is the fax number of the design team?", None, None),
]


def evaluate(directory=Path("."), models=("cadence-local", "cadence-15")):
    directory.mkdir(exist_ok=True, parents=True)
    gateway = Gateway.configured()
    if gateway.base_url != "http://127.0.0.1:4000/v1":
        raise RuntimeError("Use the local LiteLLM configuration")
    candidates = [dict(kind="document", source_id=str(i), title=f"Note {i}", page=1,
                       identifier=None, snippet=text) for i, text in enumerate(DOCS)]
    records = []
    for query, gold, fact in CASES:
        rules = rank_hits(candidates, query)
        ranked, mode = rerank_hits(rules, query)
        if mode != "cross_encoder":
            raise RuntimeError("Local reranker did not return a valid ranking")
        row = dict(query=query, gold=gold, fact=fact, answers={})
        for name, hits in (("rules", rules), ("cross_encoder", ranked)):
            row[name] = [int(h["source_id"]) for h in hits]
        for model in models:
            start = perf_counter()
            try:
                draft = Gateway(gateway.base_url, model, gateway.key).generate(query, dict(enumerate(ranked[:2], 1)))
                result = dict(status=draft.status, text="", source=None)
                if draft.statements:
                    st = draft.statements[0]
                    result.update(text=st.text, source=row["cross_encoder"][st.citations[0].source_id - 1])
            except AnswerUnavailable:
                result = dict(status="error", text="", source=None)
            result["seconds"] = round(perf_counter() - start, 3)
            row["answers"][model] = result
            print(len(records), model, result, flush=True)
        records.append(row)
    (directory / "rag-eval-results.json").write_text(json.dumps(records, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, default=Path("."))
    parser.add_argument("--primary-only", action="store_true")
    args = parser.parse_args()
    evaluate(args.directory, ("cadence-15",) if args.primary_only else ("cadence-local", "cadence-15"))
