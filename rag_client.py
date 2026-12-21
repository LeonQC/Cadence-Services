"""Business-side client for the private AI service."""
import os
import httpx
from cadence_trace import trace_headers
from rag_engine import AnswerDraft, AnswerUnavailable, AnswerNotConfigured, Gateway


def generate(scope, question, evidence, vector, compare):
    url = os.getenv("CADENCE_RAG_URL", "").rstrip("/")
    if not url:
        if compare:
            raise AnswerNotConfigured()
        return Gateway.configured().generate(question, evidence), "off"
    secret = os.getenv("CADENCE_RAG_SECRET", "")
    expected = "http://ai:8100" if os.getenv("CADENCE_CONTAINER") == "1" else "http://127.0.0.1:8100"
    if len(secret) < 32 or url != expected:
        raise AnswerNotConfigured()
    try:
        res = httpx.post(url + "/internal/answer", trust_env=False, timeout=httpx.Timeout(110, connect=2),
                         headers={**trace_headers(), "Authorization": "Bearer " + secret},
                         json=dict(scope=scope, query=question, hits=list(evidence.values()), vector=vector,
                                   embedding_model=os.getenv("CADENCE_TEI_MODEL", ""), compare=compare))
        if res.status_code in (401, 503):
            raise AnswerNotConfigured()
        res.raise_for_status()
        body = res.json()
        context = {"excerpts": {i: hit["snippet"] for i, hit in evidence.items()}}
        return AnswerDraft.model_validate(body["answer"], context=context), body["cache"]
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise AnswerUnavailable() from None
