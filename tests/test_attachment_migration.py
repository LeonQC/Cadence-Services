"""Offline inventory and conditional S3 migration checks."""
import hashlib
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

sys.path.insert(0, str(Path.cwd()))
os.environ.update(TODOAPP_DATABASE_URL="sqlite://", CADENCE_S3_BUCKET="local",
                  CADENCE_S3_ENDPOINT="http://localhost:9000")
import migrate_attachments as migration
from database import Base, engine, SessionLocal
from document_models import ProjectDocument, DocumentObject, DocumentFile
from models import CommentFile


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.item = migration.Attachment("comments/id", 3, hashlib.sha256(b"abc").hexdigest(),
                                         "application/octet-stream")
        self.source = Mock()
        self.source.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(b"abc")}
        self.dest = Mock()
        self.dest.get_object.side_effect = self.source.get_object.side_effect
        self.target = dict(Bucket="new", ExpectedBucketOwner="123456789012")

    def run_copy(self, apply=True):
        return migration.transfer(self.item, self.source, "local", self.dest, self.target, apply)

    def test_inventory_and_local_only(self):
        Base.metadata.create_all(engine)
        with SessionLocal() as db:
            db.add_all([ProjectDocument(id="d", project_id=1, name="doc.pdf", size=3),
                        DocumentObject(document_id="d", sha256=self.item.digest),
                        ProjectDocument(id="legacy", project_id=1, name="old.pdf", size=3),
                        DocumentFile(document_id="legacy", content=b"abc"),
                        CommentFile(id="id", comment_id=2, name="example", size=3, sha256=self.item.digest),
                        CommentFile(id="inline", comment_id=2, name="example", size=3,
                                    sha256=self.item.digest, content=b"abc")])
            db.commit()
            items = list(migration.inventory(db))
            self.assertEqual(items.count(None), 2)
            self.assertEqual({i.key for i in items if i}, {"projects/1/documents/d.pdf", "comments/id"})
        with patch.object(migration.document_storage, "client", return_value=self.source), \
             patch.object(migration.boto3, "Session") as session, patch.object(sys, "argv", ["check"]):
            self.assertEqual(migration.main(), 0)
            session.assert_not_called()
            with SessionLocal() as db:
                db.add(ProjectDocument(id="missing", project_id=1, name="missing.pdf", size=3))
                db.flush()
                with self.assertRaisesRegex(ValueError, "Missing storage"):
                    list(migration.inventory(db))
            self.source.put_object.assert_not_called()

    def test_create_and_verify(self):
        self.assertEqual(self.run_copy(), "copied")
        params = self.dest.put_object.call_args.kwargs
        self.assertEqual(params["IfNoneMatch"], "*")
        self.assertEqual(params["ExpectedBucketOwner"], self.target["ExpectedBucketOwner"])
        self.assertEqual(self.run_copy(False), "verified")
        self.dest.put_object.assert_called_once()

    def test_source_corruption(self):
        self.source.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(b"bad")}
        with self.assertRaises(ValueError):
            self.run_copy()
        self.dest.put_object.assert_not_called()

    def test_retry_and_conflict(self):
        self.dest.put_object.side_effect = ClientError({"Error":{"Code":"PreconditionFailed"}}, "PutObject")
        self.assertEqual(self.run_copy(), "already_present")
        self.dest.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(b"bad")}
        with self.assertRaises(ValueError):
            self.run_copy()
        self.dest.delete_object.assert_not_called()

    def test_access_denied(self):
        self.dest.put_object.side_effect = ClientError({"Error":{"Code":"AccessDenied"}}, "PutObject")
        with self.assertRaises(ClientError):
            self.run_copy()
        self.dest.get_object.assert_not_called()


if __name__ == "__main__":
    unittest.main()
