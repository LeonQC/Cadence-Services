"""Local CPU cross-encoder for English candidates. Run once per machine."""
import hmac
import os
from contextlib import asynccontextmanager
from threading import Lock

from dotenv import dotenv_values
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"
LOCK = Lock()


@asynccontextmanager
async def lifespan(app):
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    torch.set_num_threads(min(4, os.cpu_count() or 1))
    app.state.secret = os.getenv("CADENCE_RAG_SECRET") or dotenv_values(".env").get("CADENCE_RAG_SECRET", "")
    if len(app.state.secret) < 32:
        raise RuntimeError("Set CADENCE_RAG_SECRET")
    app.state.tokenizer = AutoTokenizer.from_pretrained(MODEL, local_files_only=True)
    app.state.model = AutoModelForSequenceClassification.from_pretrained(
        MODEL, local_files_only=True, use_safetensors=True
    ).cpu().eval()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class Batch(BaseModel):
    query: str = Field(min_length=1, max_length=400)
    texts: list[str] = Field(min_length=1, max_length=12)


@app.get("/health")
def health():
    return {"model": MODEL}


@app.post("/rerank")
def rerank(batch: Batch, authorization: str = Header(default="")):
    import torch

    if not hmac.compare_digest(authorization.encode(), ("Bearer " + app.state.secret).encode()):
        raise HTTPException(401, "Unauthorized")
    if any(len(text) > 3000 for text in batch.texts):
        raise HTTPException(422, "Excerpt too large")
    with LOCK, torch.inference_mode():
        inputs = app.state.tokenizer([batch.query] * len(batch.texts), batch.texts,
                                     padding=True, truncation=True, max_length=384, return_tensors="pt")
        return {"scores": app.state.model(**inputs).logits.flatten().tolist()}
