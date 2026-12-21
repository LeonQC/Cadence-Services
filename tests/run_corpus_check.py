"""Run from Cadence-Services against the dedicated isolated Compose project."""
import base64
import io
import subprocess
from pathlib import Path

import docx
import openpyxl


def main():
    word = docx.Document()
    word.add_paragraph("The orchid shipment is scheduled for Friday.")
    book = openpyxl.Workbook()
    book.active.title = "Order"
    book.active.append(["Cobalt quantity", 7342])
    tests = Path(__file__).parent
    code = "import os\n"
    for ext, doc in (("xlsx",book),("docx",word)):
        out = io.BytesIO()
        doc.save(out)
        code += f"os.environ[{ext!r}]={base64.b64encode(out.getvalue()).decode()!r}\n"
    code += (tests/"smoke_corpus.py").read_text()
    subprocess.run(["docker","compose","-p","cadence-retrieval-test","exec","-T","bff",
                    "python","-u","-"], input=code.encode(),check=True)


if __name__ == "__main__":
    main()
