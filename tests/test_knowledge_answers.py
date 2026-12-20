"""Run from Cadence-Services: python -B tests/test_knowledge_answers.py."""
import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_project_access as fixture


QUESTION = "What are the acceptance criteria? {{ client_reference }}"
ISSUE_QUOTE = "Return the previous result for a repeated request."
PDF_QUOTE = "Reject duplicate payment calls."


@contextmanager
def mock_gateway(draft_for):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = json.loads(next(message["content"] for message in request["messages"]
                                     if message["role"] == "user"))
            calls.append((self.path, request["model"], prompt))
            draft = draft_for(prompt, len(calls))
            content = json.dumps({
                "id": "completion-1", "object": "chat.completion", "created": 1, "model": "fixture-model",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": draft if isinstance(draft, str) else json.dumps(draft)}}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", len(content))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with patch.dict(os.environ, {
                "CADENCE_LITELLM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "CADENCE_LITELLM_MODEL": "fixture-model",
                "CADENCE_LITELLM_API_KEY": "offline-fixture",
                "NO_PROXY": "127.0.0.1,localhost",
            }):
                yield calls
        finally:
            server.shutdown()
            worker.join()


def cited_answer(prompt, issue_quote=ISSUE_QUOTE):
    issue = next(source for source in prompt["sources"] if source["label"] == "FIRST-2")
    pdf = next(source for source in prompt["sources"] if source["label"] == "API requirements.pdf - page 2")
    return {"status": "answered", "statements": [
        {"text": "Retries return the prior result.", "citations": [{"source_id": issue["id"], "quote": issue_quote}]},
        {"text": "Duplicate payments must be rejected.", "citations": [{"source_id": pdf["id"], "quote": PDF_QUOTE}]},
    ]}


class KnowledgeAnswerTest(unittest.TestCase):
    def setUp(self):
        access = fixture.ProjectAccessTest("test_project_reads_and_writes_follow_team_membership")
        access.setUp()
        self.addCleanup(access.doCleanups)
        self.project_id = access.project_id
        self.actors = access.actors
        self.url = access.url + "/knowledge-answer"
        self.doc_id = str(uuid4())
        self.enterContext(patch.dict(os.environ, {
            "CADENCE_RERANK_URL": "", "CADENCE_RAG_URL": "", "CADENCE_TEI_URL": "", "CADENCE_TEI_MODEL": "", "CADENCE_LITELLM_OUTPUT_MODE": "json",
            "CADENCE_LITELLM_BASE_URL": "", "CADENCE_LITELLM_MODEL": "", "CADENCE_LITELLM_API_KEY": "",
        }))
        with fixture.database.SessionLocal() as db:
            project = db.get(fixture.models.Project, self.project_id)
            db.add_all([
                fixture.models.Todos(team_id=project.team_id, project_id=self.project_id, number=2,
                                     title="Acceptance criteria", description=ISSUE_QUOTE),
                fixture.ProjectDocument(id=self.doc_id, project_id=self.project_id,
                                        name="API requirements.pdf", status="ready", size=100),
                fixture.DocumentPage(document_id=self.doc_id, number=2,
                                     text=f"Acceptance criteria {{% literal %}}. {PDF_QUOTE}"),
            ])
            db.query(fixture.models.Todos).filter_by(title="Restricted ticket").one().description = (
                "Acceptance criteria for a different team."
            )
            db.commit()

    def test_gateway_retries_then_returns_verified_issue_and_pdf_citations(self):
        def draft_for(prompt, attempt):
            return cited_answer(prompt, "Fabricated text." if attempt == 1 else ISSUE_QUOTE)

        with mock_gateway(draft_for) as calls, fixture.TestClient(fixture.app) as client:
            response = client.post(self.url, json={"query": QUESTION})
            self.assertEqual(response.status_code, 200, response.text)
            answer = response.json()
            self.assertEqual(answer["status"], "answered")
            self.assertEqual(answer["retrieval_mode"], "keyword")
            self.assertEqual({(item["kind"], item["identifier"], item["page"]) for item in answer["sources"]},
                             {("issue", "FIRST-2", None), ("document", None, 2)})
            self.assertEqual(next(item["source_id"] for item in answer["sources"] if item["kind"] == "document"),
                             self.doc_id)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertEqual(len(calls), 2)
            for path, model, prompt in calls:
                self.assertEqual((path, model, prompt["question"]), ("/v1/chat/completions", "fixture-model", QUESTION))
                self.assertNotIn("Restricted ticket", str(prompt))
                self.assertIn("{% literal %}", str(prompt))
            audit = client.get("/api/settings/audit").json()
            self.assertEqual(audit["events"][0]["action"], "knowledge.answer")
            self.assertNotIn("acceptance criteria", str(audit).lower())

    def test_extractive_mode_only_returns_literal_evidence(self):
        with patch.dict(os.environ, {"CADENCE_LITELLM_OUTPUT_MODE": "extractive"}):
            for output, code in [(PDF_QUOTE, 200), ("NONE", 200), ("Made up claim", 502)]:
                with self.subTest(output=output), mock_gateway(lambda prompt, n: output), fixture.TestClient(fixture.app) as client:
                    response = client.post(self.url, json={"query": QUESTION})
                    self.assertEqual(response.status_code, code)
                    answer = response.json()
                    if output == PDF_QUOTE:
                        self.assertEqual(answer["sources"][0]["page"], 2)
                        self.assertEqual(answer["statements"][0]["citations"][0]["quote"], PDF_QUOTE)
                    elif output == "NONE":
                        self.assertEqual(answer["status"], "insufficient_evidence")
                    else:
                        self.assertNotIn(output, response.text)

    def test_email_excerpt_can_recover_address_outside_matched_chunk(self):
        import knowledge_search
        chunk = "The document lists the address on the final line. " * 12
        address = "support@example.org"
        text = chunk + "Contact " + address
        phrase = "What email address is in the document?"
        self.assertIn(address, knowledge_search.excerpt(text, [phrase, "the", "address"], chunk))
        self.assertNotIn(address, knowledge_search.excerpt(text, ["final line"], chunk))

    def test_restricted_projects_and_no_hits_skip_the_gateway(self):
        with mock_gateway(lambda prompt, attempt: cited_answer(prompt)) as calls, fixture.TestClient(fixture.app) as client:
            for actor in ("other_team", "outside"):
                response = client.post(self.url, json={"query": QUESTION}, headers={"x-test-actor": actor})
                self.assertEqual(response.status_code, 404)
            response = client.post(self.url, json={"query": "xyzzymissing"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "insufficient_evidence")
            self.assertEqual(response.json()["sources"], [])
            self.assertEqual(calls, [])

    def test_missing_gateway_is_reported_when_evidence_exists(self):
        with fixture.TestClient(fixture.app) as client:
            response = client.post(self.url, json={"query": QUESTION})
            self.assertEqual(response.status_code, 503, response.text)

    def test_example_gateway_settings_are_reported_as_unconfigured(self):
        with patch.dict(os.environ, {
            "CADENCE_LITELLM_BASE_URL": "http://127.0.0.1:4000",
            "CADENCE_LITELLM_MODEL": "your-model-alias",
            "CADENCE_LITELLM_API_KEY": "your-gateway-virtual-key",
        }), fixture.TestClient(fixture.app) as client:
            response = client.post(self.url, json={"query": QUESTION})
            self.assertEqual(response.status_code, 503, response.text)

    def test_direct_email_lookup_returns_the_pdf_page_without_a_gateway(self):
        address = "helpdesk@example.com"
        with fixture.database.SessionLocal() as db:
            page = db.query(fixture.DocumentPage).filter_by(document_id=self.doc_id, number=2).one()
            page.text = "Unrelated text at the start of the document. " * 40 + f"Contact: {address}"
            db.query(fixture.models.Todos).filter_by(title="Restricted ticket").one().description = "hidden@example.org"
            db.commit()

        with fixture.TestClient(fixture.app) as client:
            response = client.post(self.url, json={"query": "what's the email address"})
            self.assertEqual(response.status_code, 200, response.text)
            answer = response.json()
            self.assertEqual(answer["status"], "answered")
            self.assertEqual(answer["statements"], [
                {"text": address, "citations": [{"source_id": 1, "quote": address}]},
            ])
            self.assertEqual([(source["source_id"], source["page"]) for source in answer["sources"]],
                             [(self.doc_id, 2)])
            for actor in ("other_team", "outside"):
                denied = client.post(self.url, json={"query": "what's the email address"},
                                     headers={"x-test-actor": actor})
                self.assertEqual(denied.status_code, 404)
            audit = client.get("/api/settings/audit").json()
            self.assertNotIn(address, str(audit))

    def test_direct_email_lookup_distinguishes_missing_and_ambiguous_addresses(self):
        query = {"query": "what is the email address?"}
        with fixture.TestClient(fixture.app) as client:
            response = client.post(self.url, json=query)
            self.assertEqual(response.json()["status"], "insufficient_evidence", response.text)
            with fixture.database.SessionLocal() as db:
                page = db.query(fixture.DocumentPage).filter_by(document_id=self.doc_id, number=2).one()
                page.text = "Contact: support@example.com and sales@example.org."
                db.commit()
            response = client.post(self.url, json=query)
            self.assertEqual(response.json()["status"], "needs_clarification", response.text)
            self.assertEqual(response.json()["statements"], [])
            self.assertEqual(response.json()["sources"], [])

    def test_wrong_quotes_never_return_an_answer(self):
        with (
            mock_gateway(lambda prompt, attempt: cited_answer(prompt, "Fabricated text.")) as calls,
            fixture.TestClient(fixture.app) as client,
        ):
            response = client.post(self.url, json={"query": QUESTION})
            self.assertEqual(response.status_code, 502, response.text)
            self.assertEqual(len(calls), 2)
            self.assertNotIn("Fabricated text", response.text)

    def test_edit_during_generation_withholds_the_stale_answer(self):
        def draft_for(prompt, attempt):
            with fixture.database.SessionLocal() as db:
                page = db.query(fixture.DocumentPage).filter_by(document_id=self.doc_id, number=2).one()
                page.text = "The acceptance criteria have changed."
                db.commit()
            return cited_answer(prompt)

        with mock_gateway(draft_for), fixture.TestClient(fixture.app) as client:
            response = client.post(self.url, json={"query": QUESTION})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "insufficient_evidence")
            self.assertEqual(response.json()["sources"], [])

    def test_workspace_access_revoked_during_generation_withholds_the_answer(self):
        def draft_for(prompt, attempt):
            user_id, workspace_id = self.actors["member"]
            with fixture.database.SessionLocal() as db:
                db.query(fixture.models.WorkspaceMember).filter_by(user_id=user_id, workspace_id=workspace_id).delete()
                db.commit()
            return cited_answer(prompt)

        with mock_gateway(draft_for), fixture.TestClient(fixture.app) as client:
            response = client.post(self.url, json={"query": QUESTION}, headers={"x-test-actor": "member"})
            self.assertEqual(response.status_code, 404, response.text)
            self.assertNotIn(PDF_QUOTE, response.text)


    def test_weekly_report_counts_and_team_scope(self):
        from datetime import timedelta
        with fixture.database.SessionLocal() as db:
            issue = db.query(fixture.models.Todos).filter_by(title="Acceptance criteria").one()
            now = fixture.models.utcnow()
            issue.due_date = now.date() - timedelta(days=1)
            db.add(fixture.models.Todos(team_id=issue.team_id, project_id=self.project_id,
                                        number=3, title="Finished", status="done",
                                        completed_at=now, due_date=issue.due_date))
            db.commit()
        path = f"/api/projects/{self.project_id}/weekly-report"
        with fixture.TestClient(fixture.app) as client:
            report = client.get(path).json()
            with mock_gateway(lambda prompt, n: {"status": "answered", "statements": [
                {"text": "FIRST-2", "citations": [{"source_id": 1, "quote": "FIRST-2"}]}]}):
                self.assertEqual(client.get(path + "?focus=true").json()["focus"], "FIRST-2")
            self.assertEqual(report["counts"]["overdue"], 1)
            self.assertEqual(report["counts"]["active"], 1)
            self.assertEqual(report["counts"]["completed"], 1)
            self.assertEqual(report["risks"][0]["identifier"], "FIRST-2")
            self.assertNotIn("Restricted ticket", str(report))
            self.assertEqual(client.get(path, headers={"x-test-actor": "other_team"}).status_code, 404)

    def test_service_unavailable_still_allows_search(self):
        import httpx
        with patch.dict(os.environ, {"CADENCE_RAG_URL": "http://127.0.0.1:8100",
                                     "CADENCE_RAG_SECRET": uuid4().hex}), (
            patch("rag_client.httpx.post", side_effect=httpx.ConnectError("offline"))
        ), fixture.TestClient(fixture.app) as client:
            self.assertEqual(client.post(self.url, json={"query": QUESTION}).status_code, 502)
            search = client.post(self.url.replace("-answer", "-search"), json={"query": QUESTION})
            self.assertTrue(search.json()["hits"])

    def test_private_service_cache_and_isolation(self):
        import rag_service as service
        secret = uuid4().hex
        payload = dict(scope=[1, 2, 3], query="What is the code?", vector=[1, 0],
                       embedding_model="fixture", hits=[
                           dict(kind="document", source_id="a", page=2, title="sample.pdf",
                                identifier=None, snippet="HTTP 409 on conflict")])
        data = {}

        class LocalCache:
            def get(self, key):
                return data.get(key)

            def setex(self, key, ttl, value):
                data[key] = value

        draft = service.AnswerDraft.model_validate(dict(status="answered", statements=[
            dict(text="HTTP 409", citations=[dict(source_id=1, quote="HTTP 409")])]))
        with patch.dict(os.environ, {"CADENCE_RAG_SECRET": secret}), (
            patch.object(service, "cache", return_value=LocalCache())
        ), patch.object(service.Gateway, "configured", return_value=service.Gateway("local","test","stub")), (
            patch.object(service, "generate", return_value=draft)
        ), fixture.TestClient(service.app) as client:
            def post():
                return client.post("/internal/answer", json=payload)
            self.assertEqual(post().status_code, 401)
            client.headers["Authorization"] = "Bearer " + secret
            self.assertEqual(post().json()["cache"], "miss")
            self.assertEqual(post().json()["cache"], "exact")
            payload["query"] = "Please what is the code?"
            self.assertEqual(post().json()["cache"], "semantic")
            payload["vector"] = [0, 1]
            payload["query"] = "What is the code"
            self.assertEqual(post().json()["cache"], "miss")
            payload["scope"][2] += 1
            self.assertEqual(post().json()["cache"], "miss")
            payload["hits"][0]["snippet"] += " updated"
            self.assertEqual(post().json()["cache"], "miss")
            self.assertNotIn("HTTP 409", str(data))


    def test_short_answers_need_whole_words_and_extended_citations(self):
        import rag_engine
        gateway = rag_engine.Gateway("https://unused.example", "test", "test")
        with patch.dict(os.environ, {"CADENCE_LITELLM_OUTPUT_MODE": "extractive"}), patch("rag_engine.httpx.post") as post:
            post.return_value.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": "two"}}]}
            text = "Approval requires two reviewers."
            result = gateway.generate("How many?", {1: {"snippet": text}})
            self.assertEqual(result.statements[0].text, "two")
            self.assertEqual(result.statements[0].citations[0].quote, text)
            with self.assertRaises(rag_engine.AnswerUnavailable):
                gateway.generate("How many?", {1: {"snippet": "Check the network."}})

    def test_cross_encoder_failure_and_exact_identifier(self):
        import httpx
        from knowledge_search import rerank_hits
        hits = [dict(identifier="QA-2", snippet="a", title="a"), dict(identifier=None, snippet="b", title="b")]
        with patch.dict(os.environ, {"CADENCE_RERANK_URL": "http://127.0.0.1:8093",
                                     "CADENCE_RAG_SECRET": uuid4().hex}), patch("knowledge_search.httpx.post") as post:
            post.return_value.json.return_value = {"scores": [0.1, 0.9]}
            self.assertEqual(rerank_hits(hits, "QA-2"), (hits, "cross_encoder"))
            self.assertEqual(rerank_hits(hits, "Search")[0], hits[::-1])
            post.return_value.json.return_value = {"scores": [0.1]}
            self.assertEqual(rerank_hits(hits, "Search"), (hits, "fallback"))
            post.side_effect = httpx.ConnectError("offline")
            self.assertEqual(rerank_hits(hits, "Search"), (hits, "fallback"))
            self.assertEqual(rerank_hits(hits, "\u641c\u7d22"), (hits, "rules"))


if __name__ == "__main__":
    unittest.main()
