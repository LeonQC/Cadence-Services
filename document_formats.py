"""Bounded extraction of visible text from Office Open XML, without executing formulas."""
import io
import posixpath
from zipfile import ZipFile
from xml.etree import ElementTree as ET

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 100
MAX_PAGE_TEXT = 40_000
MAX_TEXT = 1_000_000


class InvalidDocument(ValueError):
    pass

TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "txt": "text/plain", "md": "text/markdown", "csv": "text/csv",
}


def suffix(name):
    return name.rpartition(".")[2].lower()


def xml(archive, path):
    raw = archive.read(path)
    if b"\x00" in raw or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise InvalidDocument("Unsupported Office XML.")
    return ET.fromstring(raw.decode("utf-8-sig"))


def strings(node):
    return "".join(t.text or "" for t in node.iterfind(".//{*}t"))


def sheets(archive):
    links = {node.get("Id"):node.get("Target") for node in xml(archive, "xl/_rels/workbook.xml.rels")
             if node.get("TargetMode") != "External"}
    shared = []
    if "xl/sharedStrings.xml" in archive.namelist():
        shared = [strings(item) for item in xml(archive, "xl/sharedStrings.xml")]
    sheet_list = xml(archive, "xl/workbook.xml").findall(".//{*}sheet")
    if len(sheet_list) > MAX_PAGES:
        raise InvalidDocument("Too many sheets.")
    for n, sheet in enumerate(sheet_list, 1):
        if sheet.get("state", "visible") != "visible":
            continue
        rid = next(v for k,v in sheet.attrib.items() if k.endswith("}id"))
        target = posixpath.normpath(posixpath.join("xl", links[rid])).lstrip("/")
        if not target.startswith("xl/worksheets/"):
            continue
        rows = []
        size = 0
        for row in xml(archive, target).iterfind(".//{*}row"):
            if row.get("hidden") in ("1","true"):
                continue
            cells = []
            for cell in row.findall("{*}c"):
                val = cell.findtext("{*}v") or ""
                if cell.get("t") == "s":
                    val = shared[int(val)]
                elif cell.get("t") == "inlineStr":
                    val = strings(cell)
                if val:
                    size += len(val)+12
                    if size > MAX_PAGE_TEXT:
                        raise InvalidDocument("Worksheet exceeds the text limit.")
                    cells.append(f"{cell.get('r','')}: {val}")
            if cells:
                rows.append(" | ".join(cells))
        if rows:
            yield n, f"Sheet {sheet.get('name')}\n" + "\n".join(rows)


def extract(data, ext):
    if ext in ("txt","md","csv"):
        value = data.decode("utf-8-sig")
    elif ext in ("docx","xlsx"):
        with ZipFile(io.BytesIO(data)) as archive:
            if len(archive.filelist)>2000 or sum(x.file_size for x in archive.filelist)>32*1024*1024:
                raise InvalidDocument("Office archive exceeds extraction limits.")
            if ext == "xlsx":
                pages = list(sheets(archive))
                if not pages or sum(len(v) for _,v in pages)>MAX_TEXT:
                    raise InvalidDocument("No readable worksheets or text limit exceeded.")
                return len(pages), pages
            root = xml(archive,"word/document.xml")
            value = "\n".join(strings(p) for p in root.iterfind(".//{*}p"))
    else:
        raise InvalidDocument("Unsupported format.")
    value = value.replace("\x00","").strip()
    if not value or len(value)>MAX_TEXT:
        raise InvalidDocument("No searchable text or text limit exceeded.")
    pages = [[i//MAX_PAGE_TEXT+1,value[i:i+MAX_PAGE_TEXT]] for i in range(0,len(value),MAX_PAGE_TEXT)]
    return len(pages), pages
