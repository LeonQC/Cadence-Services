"""Offline RAGAS reference metrics without a judge model or usage reporting."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from statistics import mean, median

os.environ["RAGAS_DO_NOT_TRACK"] = "true"
os.environ["HF_HUB_OFFLINE"] = "1"

from ragas import SingleTurnSample
from ragas.metrics import IDBasedContextPrecision, IDBasedContextRecall
from ragas.metrics.collections import StringPresence


def check_quality(result, model):
    # The fixed synthetic suite has eight positive cases and one negative.
    rank = result["cross_encoder"]
    answers = result[model]
    failures = []
    if (result["answerable"], result["unanswerable"]) != (8, 1):
        failures.append("incomplete evaluation set")
    if rank["precision@1"] < 0.875 or rank["recall@2"] < 1:
        failures.append("retrieval below target")
    if answers["errors"] or answers["fact_and_source_hits"] < 7:
        failures.append("generation below target")
    if answers["correct_abstentions"] != result["unanswerable"]:
        failures.append("unsupported question answered")
    return failures


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, default=Path("."))
    parser.add_argument("--check", choices=["cadence-15", "cadence-local"])
    args = parser.parse_args()
    records = json.loads((args.directory / "rag-eval-results.json").read_text(encoding="utf8"))
    known = [r for r in records if r["gold"] is not None]
    unknown = [r for r in records if r["gold"] is None]
    result = {"answerable": len(known), "unanswerable": len(unknown)}
    for rank in ("rules", "cross_encoder"):
        precision, recall = [], []
        for row in known:
            sample = SingleTurnSample(reference_context_ids=[str(row["gold"])],
                                      retrieved_context_ids=list(map(str, row[rank][:1])))
            precision.append(await IDBasedContextPrecision().single_turn_ascore(sample))
            sample.retrieved_context_ids = list(map(str, row[rank][:2]))
            recall.append(await IDBasedContextRecall().single_turn_ascore(sample))
        result[rank] = {"precision@1": mean(precision), "recall@2": mean(recall),
                        "mrr": round(mean((1/(1+r[rank].index(r["gold"])) if r["gold"] in r[rank] else 0) for r in known), 4)}
    for model in records[0]["answers"]:
        scores = []
        for row in known:
            answer = row["answers"][model]
            present = await StringPresence().ascore(reference=row["fact"], response=answer["text"])
            scores.append(int(present.value and answer["source"] == row["gold"]))
        result[model] = {
            "fact_and_source_hits": sum(scores),
            "correct_abstentions": sum(r["answers"][model]["status"] == "insufficient_evidence" for r in unknown),
            "errors": sum(r["answers"][model]["status"] == "error" for r in records),
            "median_seconds": median(r["answers"][model]["seconds"] for r in records),
        }
    report = json.dumps(result, indent=2)
    (args.directory / "rag-eval-summary.json").write_text(report + "\n", encoding="utf8")
    print(report)
    if args.check:
        if args.check not in result:
            raise SystemExit("Requested model was not evaluated")
        failures = check_quality(result, args.check)
        if failures:
            raise SystemExit(", ".join(failures))
        print("PASS", args.check)


if __name__ == "__main__":
    asyncio.run(main())
