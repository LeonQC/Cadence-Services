"""Run in an AI container with Phoenix access. Accept synthetic trace IDs only."""
import os
import re
import sys
import time

import httpx


def verify(trace_id, root, children):
    if not re.fullmatch("[0-9a-f]{32}", trace_id):
        raise ValueError("Expected a W3C trace ID")
    for _ in range(10):
        response = httpx.get(
            "http://host.docker.internal:6006/v1/projects/cadence/spans",
            params={"trace_id": trace_id}, trust_env=False, timeout=5,
            headers={"Authorization": "Bearer " + os.environ["CADENCE_PHOENIX_KEY"]})
        response.raise_for_status()
        if "trace-canary-7974" in response.text:
            raise RuntimeError("Synthetic content found in telemetry")
        spans = {s["name"]: s for s in response.json()["data"]}
        if {root, *children} <= spans.keys():
            parent = spans[root]["context"]["span_id"]
            for name in children:
                if spans[name]["parent_id"] != parent:
                    raise RuntimeError("Incorrect parent for " + name)
            print("PASS", root, *children)
            return
        time.sleep(1)
    raise RuntimeError("Incomplete trace for " + root)


if __name__ == "__main__":
    verify(sys.argv[1], "agent.chat", ["agent.context", "agent.generate"])
    verify(sys.argv[2], "report.focus", ["report.snapshot", "report.generate"])
