"""Достаём текст из присланных файлов (резюме): PDF, DOCX, TXT/MD. Без сети и внешних сервисов."""
from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree as ET


class UnsupportedFile(Exception):
    pass


def extract_text(data: bytes, filename: str) -> str:
    name = (filename or "").lower()
    if name.endswith(".pdf") or data[:5] == b"%PDF-":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    elif name.endswith(".docx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                root = ET.fromstring(z.read("word/document.xml"))
        except (zipfile.BadZipFile, KeyError, ET.ParseError):
            raise UnsupportedFile("Не получилось открыть DOCX") from None
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paras = ["".join(t.text or "" for t in p.iter(ns + "t")) for p in root.iter(ns + "p")]
        text = "\n".join(paras)
    elif name.endswith((".txt", ".md", ".markdown")):
        text = data.decode("utf-8", errors="replace")
    else:
        raise UnsupportedFile("Читаю PDF, DOCX, TXT и MD")
    return re.sub(r"\n{3,}", "\n\n", text).strip()
