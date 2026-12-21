"""Index supported comment files, including uploads preceding this worker."""
import logging
import time
from sqlalchemy import exists, func
from database import SessionLocal
from document_worker import parse_in_child
from document_formats import TYPES, suffix
from document_models import CommentPage
from models import CommentFile
from comment_storage import read_file


def process():
    with SessionLocal() as db:
        file = db.query(CommentFile).filter(
            ~exists().where(CommentPage.file_id == CommentFile.id),
            func.lower(CommentFile.name).op("~")(r"\.("+"|".join(TYPES)+")$")
        ).order_by(func.random()).with_for_update(skip_locked=True).first()
        if not file:
            return False
        result = parse_in_child(read_file(file), suffix(file.name))
        # Page zero records a rejected document and is never searchable.
        pages = result.get("pages") or [(0, result.get("error","Unreadable document"))]
        db.add_all(CommentPage(file_id=file.id, number=n, text=body) for n,body in pages)
        db.commit()
        return True


if __name__ == "__main__":
    while True:
        try:
            if not process():
                time.sleep(2)
        except Exception as exc:
            logging.warning("Comment indexing deferred (%s)", type(exc).__name__)
            time.sleep(5)
