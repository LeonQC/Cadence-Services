"""Run PDF parsing in the worker's short-lived child process."""
import io
import json
import sys

from document_formats import InvalidDocument, MAX_BYTES, MAX_PAGE_TEXT, MAX_TEXT, MAX_PAGES


def extract_pages(pdf):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf), strict=False)
    if reader.is_encrypted:
        raise InvalidDocument("Password-protected PDFs are not supported.")
    count = len(reader.pages)
    if not 1 <= count <= MAX_PAGES:
        raise InvalidDocument(f"A PDF must have between 1 and {MAX_PAGES} pages.")
    pages = []
    total = 0
    for index, page in enumerate(reader.pages, start=1):
        page_text = " ".join((page.extract_text() or "").replace("\0", "").split())
        total += len(page_text)
        if len(page_text) > MAX_PAGE_TEXT or total > MAX_TEXT:
            raise InvalidDocument("The PDF exceeds the text indexing limit.")
        if page_text:
            pages.append([index, page_text])
    if not pages:
        raise InvalidDocument("No searchable text found. Upload a text PDF or run OCR first.")
    return count, pages


def main():
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    try:
        if len(data) > MAX_BYTES:
            raise InvalidDocument("Document exceeds the 10 MiB upload limit.")
        ext = sys.argv[1] if len(sys.argv)>1 else "pdf"
        if ext == "pdf":
            count, pages = extract_pages(data)
        else:
            from document_formats import extract
            count, pages = extract(data,ext)
        result = {"page_count": count, "pages": pages}
    except ValueError as exc:
        result = {"error": str(exc) if isinstance(exc, InvalidDocument) else "Unreadable document."}
    except ImportError:
        raise
    except Exception:
        result = {"error": "This document could not be read."}
    # ASCII JSON keeps the wire encoding independent of the Windows console.
    print(json.dumps(result))


if __name__ == "__main__":
    main()
