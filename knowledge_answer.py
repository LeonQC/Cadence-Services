"""Exact project lookup and post-generation citation checks."""
import re
from sqlalchemy import and_, or_

import knowledge_search
from rag_engine import (AnswerDraft, AnswerNotConfigured, AnswerUnavailable,
                        Gateway, MAX_EVIDENCE, normalize)

EMAIL_QUESTION = re.compile(
    r"(?:(?:what(?: is|'s)(?: the)? )?e-?mail(?: address)?"
    r"|(?:邮箱|电子邮件)(?:地址)?(?:是(?:什么|多少))?)[?？.!。！]*",
    re.IGNORECASE,
)


def source_details(key, row):
    return {"id": key, "kind": row.kind, "source_id": row.source_id,
            "title": row.title, "identifier": row.identifier, "page": row.page or None}


def lookup_email(db, project_id, question):
    """Answer a generic email lookup using full, project-scoped source text."""
    if not EMAIL_QUESTION.fullmatch(" ".join(question.replace("’", "'").split())):
        return None

    result = {"status": "insufficient_evidence", "statements": [], "sources": [], "retrieval_mode": "exact"}
    source = knowledge_search.sources(db, project_id)
    rows = (db.query(source.c.kind, source.c.source_id, source.c.page, source.c.title, source.c.identifier, source.c.body)
            .filter(source.c.body.contains("@"))
            .order_by(source.c.kind, source.c.source_id, source.c.page).yield_per(50))
    address, citation = None, None
    for row in rows:
        for occurrence in knowledge_search.EMAIL_ADDRESS.finditer(row.body):
            candidate = occurrence.group()
            if address is None:
                address, citation = candidate, source_details(1, row)
            elif candidate.casefold() != address.casefold():
                return {**result, "status": "needs_clarification"}

    if address is None:
        return result
    return {**result, "status": "answered", "sources": [citation],
            "statements": [{"text": address, "citations": [{"source_id": 1, "quote": address}]}]}


def current_sources(db, project_id, evidence, draft):
    """Check cited text again after the gateway call to reject stale sources."""
    if draft.status != "answered":
        return {}
    cited = {citation.source_id for statement in draft.statements for citation in statement.citations}
    source = knowledge_search.sources(db, project_id)
    scope_conditions = []
    key_to_id = {}
    for key in cited:
        hit = evidence[key]
        locator = hit["kind"], hit["source_id"], hit["page"] or 0
        key_to_id[locator] = key
        scope_conditions.append(and_(source.c.kind == locator[0], source.c.source_id == locator[1],
                                     source.c.page == locator[2]))
    rows = db.query(*source.c).filter(or_(*scope_conditions))
    current = {key_to_id[knowledge_search.source_key(row)]: row for row in rows}
    for statement in draft.statements:
        for citation in statement.citations:
            row = current.get(citation.source_id)
            if row is None or row.title != evidence[citation.source_id]["title"] or (
                normalize(citation.quote) not in normalize(row.body)
            ):
                return {}
    return {key: source_details(key, row) for key, row in current.items()}
