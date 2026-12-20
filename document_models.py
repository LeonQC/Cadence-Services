"""Project document metadata, original bytes, searchable pages, and outbox."""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, LargeBinary, String, Text

from database import Base
from models import utcnow


class ProjectDocument(Base):
    __tablename__ = "project_documents"

    id = Column(String(36), primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    status = Column(String(12), nullable=False, default="queued")
    size = Column(Integer, nullable=False)
    page_count = Column(Integer)
    error = Column(String(160))
    created_at = Column(DateTime, default=utcnow, nullable=False)


class DocumentFile(Base):
    __tablename__ = "project_document_files"

    document_id = Column(String(36), ForeignKey("project_documents.id", ondelete="CASCADE"), primary_key=True)
    content = Column(LargeBinary, nullable=False)


class DocumentPage(Base):
    __tablename__ = "project_document_pages"

    document_id = Column(String(36), ForeignKey("project_documents.id", ondelete="CASCADE"), primary_key=True)
    number = Column(Integer, primary_key=True)
    text = Column(Text, nullable=False)


class DocumentEvent(Base):
    __tablename__ = "project_document_outbox"

    id = Column(String(36), primary_key=True)
    document_id = Column(String(36), ForeignKey("project_documents.id", ondelete="CASCADE"), nullable=False, unique=True)
    workspace_id = Column(Integer, nullable=False)
    project_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    published_at = Column(DateTime, index=True)


class DocumentObject(Base):
    __tablename__ = "project_document_objects"

    document_id = Column(String(36), ForeignKey("project_documents.id", ondelete="CASCADE"), primary_key=True)
    sha256 = Column(String(64), nullable=False)


class VectorJob(Base):
    __tablename__ = "project_document_vector_jobs"

    document_id = Column(String(36), ForeignKey("project_documents.id", ondelete="CASCADE"), primary_key=True)
    available_at = Column(DateTime, default=utcnow, nullable=False, index=True)
    attempts = Column(Integer, default=0, nullable=False)


class CommentPage(Base):
    __tablename__ = "comment_pages"
    file_id = Column(String(36), ForeignKey("comment_files.id", ondelete="CASCADE"), primary_key=True)
    number = Column(Integer, primary_key=True)
    text = Column(Text, nullable=False)
