"""Writes the text layer of one PDF file to standard output, as UTF-8 (D-04).

services.read_document runs this file in a process of its own, so that the reader's time
limit stops pypdf however long a file takes to read (D-04, L-11):

    python -I text_layer.py <path of the PDF>

A file that fails to parse ends the process with an error, so its exit code is not 0.
"""

import sys

from pypdf import PdfReader

if __name__ == "__main__":
    pages = PdfReader(sys.argv[1]).pages
    text = "\n".join(page.extract_text() for page in pages)
    sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
