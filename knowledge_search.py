"""Project-scoped Issue and PDF retrieval with optional TEI + pgvector."""
import json
import math
import os
import re
from dataclasses import dataclass

import httpx
from sqlalchemy import String, case, cast, func, literal, or_, text, union_all

import models
from rag_engine import EMAIL_ADDRESS, EMAIL_QUERY
from document_models import DocumentPage, ProjectDocument

CANDIDATES = 30
MAX_HITS = 12
class EmbeddingUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Encoder:
    url: str
    model: str

    @classmethod
    def configured(cls):
        url = os.getenv("CADENCE_TEI_URL", "").strip().rstrip("/")
        model = os.getenv("CADENCE_TEI_MODEL", "").strip()
        return cls(url, model) if url and model else None

    def embed(self, inputs):
        try:
            response = httpx.post(f"{self.url}/embed", json={"inputs": inputs, "truncate": True}, timeout=20)
            response.raise_for_status()
            vectors = response.json()
            if not isinstance(vectors, list) or len(vectors) != len(inputs):
                raise ValueError()
            vectors = [[float(value) for value in vector] for vector in vectors]
            dimensions = len(vectors[0])
            if not 1 <= dimensions <= 16000 or any(
                len(vector) != dimensions
                or not all(math.isfinite(value) and abs(value) <= 1e30 for value in vector)
                or not any(abs(value) >= 1e-30 for value in vector)
                for vector in vectors
            ):
                raise ValueError()
            return vectors
        except (httpx.HTTPError, ValueError, TypeError, IndexError, OverflowError):
            raise EmbeddingUnavailable("The configured TEI endpoint could not supply embeddings.") from None


def sources(db, project_id):
    """One source per issue or PDF page. Both branches pin the project."""
    issue = models.Todos
    project = models.Project
    identifier = models.Team.key + literal("-") + cast(issue.number, String)
    project_filter = project.id.in_(project_id) if isinstance(project_id, list) else project.id == project_id
    doc_filter = (ProjectDocument.project_id.in_(project_id) if isinstance(project_id, list)
                  else ProjectDocument.project_id == project_id)
    issues = (
        db.query(
            literal("issue").label("kind"), cast(issue.id, String).label("source_id"),
            literal(0).label("page"), issue.title.label("title"), identifier.label("identifier"),
            (func.coalesce(issue.title, "") + literal("\n") + func.coalesce(issue.description, "")).label("body"),
        )
        .select_from(issue)
        .join(project, (project.id == issue.project_id) & (project.team_id == issue.team_id))
        .join(models.Team, models.Team.id == project.team_id)
        .filter(project_filter)
    )
    pages = (
        db.query(
            literal("document").label("kind"), ProjectDocument.id.label("source_id"),
            DocumentPage.number.label("page"), ProjectDocument.name.label("title"),
            cast(literal(None), String).label("identifier"), DocumentPage.text.label("body"),
        )
        .select_from(ProjectDocument)
        .join(DocumentPage, DocumentPage.document_id == ProjectDocument.id)
        .filter(doc_filter, ProjectDocument.status == "ready")
    )
    return union_all(issues.statement, pages.statement).cte("knowledge_sources")


def title_and_text(source):
    return func.coalesce(source.c.identifier, "") + literal(" ") + source.c.title + literal(" ") + source.c.body


def lexical_candidates(db, source, phrase, terms):
    searchable = title_and_text(source)
    exact_id = func.lower(source.c.identifier) == phrase.lower()
    match = [searchable.icontains(term, autoescape=True) for term in terms]
    match.append(searchable.icontains(phrase, autoescape=True))
    rank = case((exact_id, 20), else_=0) + case((match[-1], 4), else_=0)
    for condition in match[:-1]:
        rank += case((condition, 1), else_=0)
    if db.get_bind().dialect.name == "postgresql":
        # Regconfig is a fixed literal; the query text is a bound parameter.
        simple = text("'simple'::regconfig")
        vector = func.to_tsvector(simple, searchable)
        query = func.plainto_tsquery(simple, phrase)
        match.append(vector.op("@@")(query))
        rank += func.ts_rank_cd(vector, query)
    return (db.query(*source.c).filter(or_(exact_id, *match))
            .order_by(rank.desc(), source.c.kind, source.c.source_id, source.c.page)
            .limit(CANDIDATES).all())


def vector_table_exists(db):
    return db.get_bind().dialect.name == "postgresql" and bool(
        db.execute(text("SELECT to_regclass('cadence_knowledge_vectors') IS NOT NULL")).scalar()
    )


def source_key(row):
    return row.kind, row.source_id, row.page


def excerpt(body, terms, matched_chunk=None):
    """Prefer the matched chunk, keeping requested addresses and exact phrases intact."""
    phrase = terms[0]
    text = " ".join((matched_chunk or body).split())
    address = None
    if EMAIL_QUERY.search(phrase):
        address = EMAIL_ADDRESS.search(text)
        if not address and matched_chunk:
            page = " ".join(body.split())
            address = EMAIL_ADDRESS.search(page)
            if address:
                text = page
    if address:
        start, end = address.start(), address.end()
    else:
        lower = text.lower()
        ordered = sorted(terms, key=len, reverse=True)
        term = next((term.lower() for term in ordered if term.lower() in lower), "")
        start = lower.find(term)
        end = start + len(term)
    left, right = max(0, start - 65), min(len(text), max(end, start + 180))
    return ("\u2026" if left else "") + text[left:right] + ("\u2026" if right < len(text) else "")


def revision(source):
    return func.encode(func.sha256(func.convert_to(title_and_text(source), "UTF8")), "hex")


def remote_candidates(db, source, project_id, encoder, phrase, vector_out):
    from sqlalchemy import tuple_
    from types import SimpleNamespace
    from knowledge_index import passages

    try:
        embedding = encoder.embed([phrase])[0]
        result = httpx.post("http://ai:8100/internal/neighbors", trust_env=False, timeout=8,
                            headers={"Authorization":"Bearer "+os.environ["CADENCE_RAG_SECRET"]},
                            json=dict(project_id=project_id, model=encoder.model, embedding=embedding))
        result.raise_for_status()
        hits = result.json()
        if not hits:
            return [], "not_indexed"
        keys = [(h["kind"], h["source_id"], h["page"], h["revision"]) for h in hits]
    except (EmbeddingUnavailable, httpx.HTTPError, ValueError, TypeError, KeyError):
        return [], "unavailable"

    # Never trust remote snippets. Restrict IDs to current project data and
    # verify each revision before reconstructing a chunk from the original.
    fields = tuple_(source.c.kind, source.c.source_id, source.c.page, revision(source))
    current = {source_key(row):row for row in db.query(*source.c).filter(fields.in_(keys))}
    rows = []
    for key, hit in zip(keys, hits):
        row = current.get(key[:3])
        if row:
            chunk = next((body for n, body in enumerate(passages(row.body)) if n == hit["chunk"]), None)
            if chunk is not None:
                rows.append(SimpleNamespace(**row._mapping, matched_chunk=chunk))
    if rows:
        vector_out.extend(embedding)
    return rows, "ready" if rows else "not_indexed"


def semantic_candidates(db, source, project_id, encoder, phrase, vector_out):
    if os.getenv("CADENCE_RETRIEVAL_SPLIT") == "1":
        return remote_candidates(db, source, project_id, encoder, phrase, vector_out)
    from sqlalchemy import Float, and_, bindparam, column, table

    vec = table("cadence_knowledge_vectors", column("project_id"), column("model"), column("kind"),
                column("source_id"), column("page"), column("revision"), column("chunk"),
                column("body"), column("embedding"))
    if not vector_table_exists(db):
        return [], "not_indexed"
    if not db.query(vec.c.project_id).filter_by(project_id=project_id, model=encoder.model).first():
        return [], "not_indexed"
    try:
        embedding = encoder.embed([phrase])[0]
        vector_out.extend(embedding)
    except EmbeddingUnavailable:
        return [], "unavailable"
    # Ignore vectors for stale/deleted content and other projects/model dimensions.
    # CASE also prevents pgvector from comparing differently sized embeddings.
    atom = text("CAST(:embedding AS vector)").bindparams(bindparam("embedding", json.dumps(embedding)))
    dimension = func.vector_dims(vec.c.embedding) == len(embedding)
    distance = case((dimension, vec.c.embedding.op("<=>", return_type=Float)(atom)), else_=None)
    query = (db.query(*source.c, vec.c.body.label("matched_chunk"), distance.label("distance"))
             .join(vec, and_(vec.c.kind == source.c.kind, vec.c.source_id == source.c.source_id,
                             vec.c.page == source.c.page, vec.c.revision == revision(source)))
             .filter(vec.c.project_id == project_id, vec.c.model == encoder.model, dimension))
    # Keep the closest chunk from each page or issue before applying the limit.
    ranks = query.add_columns(func.row_number().over(
        partition_by=(source.c.kind, source.c.source_id, source.c.page),
        order_by=(distance, vec.c.chunk),
    ).label("position")).subquery()
    rows = (db.query(*ranks.c).filter(ranks.c.position == 1)
            .order_by(ranks.c.distance, ranks.c.kind, ranks.c.source_id, ranks.c.page)
            .limit(CANDIDATES).all())
    return rows, "ready" if rows else "not_indexed"


def fuse(keyword, semantic, phrase, terms):
    """Reciprocal rank fusion of the two result lists, with one hit per source."""
    scores, rows, matching_chunks = {}, {}, {}
    for ranked in (keyword, semantic):
        for rank, row in enumerate(ranked, start=1):
            key = source_key(row)
            rows[key] = row
            scores[key] = scores.get(key, 0) + 1 / (60 + rank)
            if hasattr(row, "matched_chunk"):
                matching_chunks[key] = row.matched_chunk
    sorted_keys = sorted(scores, key=lambda key: (
        rows[key].identifier is None or rows[key].identifier.lower() != phrase.lower(), -scores[key], key
    ))
    return [{
        "kind": rows[key].kind, "source_id": rows[key].source_id, "title": rows[key].title,
        "identifier": rows[key].identifier, "page": rows[key].page or None,
        "snippet": excerpt(rows[key].body, [phrase, *terms], matching_chunks.get(key)),
    } for key in sorted_keys[:MAX_HITS]]


def rank_hits(hits, phrase):
    terms = set(re.findall(r"[^\W_]+", phrase.casefold())) - {
        "the", "what", "how", "is", "in", "of", "a", "for", "are", "and", "to", "does"
    }
    def score(pair):
        rank, hit = pair
        title = hit["title"].casefold()
        body = hit["snippet"].casefold()
        exact = (hit["identifier"] or "").casefold() == phrase.casefold()
        overlap = sum((term in body) + 0.5 * (term in title) for term in terms)
        return (exact, overlap + 1 / (1 + rank))
    return [hit for _, hit in sorted(enumerate(hits), key=score, reverse=True)]


def rerank_hits(hits, question):
    """Only send authorized snippets to the local model. Preserve ranked fallback."""
    url = os.getenv("CADENCE_RERANK_URL", "")
    container = os.getenv("CADENCE_CONTAINER") == "1"
    secret = os.getenv("CADENCE_RERANK_SECRET" if container else "CADENCE_RAG_SECRET", "")
    expected = "http://host.docker.internal:8093" if container else "http://127.0.0.1:8093"
    if (len(hits) < 2 or url != expected or len(secret) < 32
            or not re.search("[a-zA-Z]", question) or re.search(r"[\u3400-\u9fff]", question)):
        return hits, "rules"
    try:
        from cadence_trace import span
        with span("project.rerank", "RERANKER"):
            response = httpx.post(url + "/rerank", trust_env=False, timeout=3,
                                  headers={"Authorization": "Bearer " + secret},
                                  json={"query": question, "texts": [
                                      f"{hit['title']}\n{hit['snippet']}" for hit in hits]})
            response.raise_for_status()
            scores = response.json()["scores"]
            if not isinstance(scores, list) or len(scores) != len(hits) or any(
                type(score) not in (int, float) or not math.isfinite(score) for score in scores
            ):
                raise ValueError("Invalid reranker response")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError):
        return hits, "fallback"
    order = sorted(range(len(hits)), key=lambda i: (
        (hits[i]["identifier"] or "").casefold() == question.casefold(), scores[i]
    ), reverse=True)
    return [hits[i] for i in order], "cross_encoder"


def search(db, project_id, query, *, vector_out=None, corpus=None):
    phrase = " ".join(query.split())
    original = phrase
    phrase = re.sub(r"^(?:please |can you |could you |tell me )+", "", phrase, flags=re.I) or original
    phrase = re.sub(r"^what's ", "what is ", phrase, flags=re.I)
    terms = list(dict.fromkeys(re.findall(r"[^\W_]+", phrase)))[:12]
    if not terms:
        return {"mode": "keyword", "semantic_status": "empty_query", "hits": []}
    source = sources(db, project_id) if corpus is None else corpus
    keyword = lexical_candidates(db, source, phrase, terms)
    encoder = Encoder.configured()
    if corpus is not None and os.getenv("CADENCE_RETRIEVAL_SPLIT") != "1":
        encoder = None
    semantic, status = semantic_candidates(db, source, project_id, encoder, original, vector_out if vector_out is not None else []) if encoder else ([], "not_configured")
    candidates = rank_hits(fuse(keyword, semantic, phrase, terms), phrase)
    ranked, ranking = rerank_hits(candidates, phrase)
    return {"mode": "hybrid" if status == "ready" else "keyword", "semantic_status": status,
            "hits": ranked, "ranking": ranking}
