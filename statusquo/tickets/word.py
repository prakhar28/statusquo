"""Text of a Word file (.docx), one line per paragraph, for the upload form.

A .docx is a zip of XML that anyone can craft, so: sizes are capped before and while
unpacking (a small zip can expand to gigabytes), only the main document part is read,
nothing is written to disk, and XML with a DOCTYPE is refused (no entities).
"""
from __future__ import annotations

import io
import zipfile
import zlib
from xml.etree import ElementTree as ET

MAX_FILE = 5_000_000          # the upload itself
MAX_XML = 30_000_000          # word/document.xml unpacked
PART = "word/document.xml"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"   # a second copy of the same text


class WordError(ValueError):
    pass


class _NoDoctype(ET.TreeBuilder):
    def doctype(self, *_):
        raise WordError("that Word file contains something a document shouldn't, so it wasn't read")


def docx_text(data: bytes) -> str:
    if len(data) > MAX_FILE:
        raise WordError(f"that file is over {MAX_FILE // 1_000_000} MB")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z, z.open(PART) as f:
            xml = f.read(MAX_XML + 1)     # counted as it unpacks: the size a zip claims can be false
    except (zipfile.BadZipFile, KeyError, NotImplementedError, RuntimeError, EOFError, OSError, zlib.error):
        raise WordError("that isn't a Word file we can read. Save it as .docx or .txt and try again") from None
    if len(xml) > MAX_XML:
        raise WordError("that Word file is too long")
    try:
        root = ET.fromstring(xml, parser=ET.XMLParser(target=_NoDoctype()))
    except (ET.ParseError, LookupError, ValueError) as e:
        if isinstance(e, WordError):
            raise
        raise WordError("that Word file is damaged") from None
    lines = [""]
    stack = [root]                        # not recursive: nesting depth is the file's choice
    while stack:
        x = stack.pop()
        if x == "\n":
            lines.append("")
        elif x.tag == W + "t":
            lines[-1] += x.text or ""
        elif x.tag == W + "tab":
            lines[-1] += " "
        elif x.tag in (W + "br", W + "cr"):
            lines.append("")
        elif x.tag == W + "noBreakHyphen":
            lines[-1] += "-"
        elif x.tag not in (FALLBACK, W + "pPr"):   # pPr: its "tab" elements are tab stops, not text
            if x.tag == W + "p":
                stack.append("\n")
            stack.extend(reversed(x))
    text = "\n".join(line.strip() for line in lines if line.strip())
    if not text:
        raise WordError("that Word file has no text in it")
    return text
