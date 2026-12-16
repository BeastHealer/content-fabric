from __future__ import annotations

import csv
import io
import ipaddress
import re
import socket
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import httpx


class IngestError(Exception):
    pass


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self._skip:
            self._skip -= 1
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(raw: str) -> str:
    parser = _TextExtractor()
    parser.feed(raw)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _assert_public_http(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise IngestError("Нужна обычная ссылка http или https")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise IngestError("Не удалось разобрать адрес ссылки") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise IngestError("Внутренние адреса для референсов отключены")


def fetch_url(url: str) -> str:
    _assert_public_http(url)
    try:
        response = httpx.get(
            url,
            timeout=20,
            follow_redirects=True,
            headers={"User-Agent": "CehContentFactory/1.0"},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise IngestError(f"Ссылка не открылась: {exc}") from exc
    final = str(response.url)
    _assert_public_http(final)
    ctype = response.headers.get("content-type", "")
    raw = response.text[:200_000]
    if "html" in ctype or "<html" in raw[:500].lower():
        text = html_to_text(raw)
    else:
        text = raw.strip()
    text = text[:8000]
    if len(text) < 40:
        raise IngestError("По ссылке почти нет текста. Вставьте выдержку вручную.")
    return text


def extract_file(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".csv"}:
        return path.read_text(encoding="utf-8", errors="replace")[:80_000]
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = []
        for page in reader.pages[:30]:
            pages.append(page.extract_text() or "")
        return "\n\n".join(pages)[:80_000]
    if suffix == ".docx":
        from docx import Document

        document = Document(str(path))
        return "\n".join(p.text for p in document.paragraphs)[:80_000]
    if suffix == ".xlsx":
        return _sheet_text(path)
    raise IngestError("Подходят txt, md, csv, pdf, docx и xlsx")


def _sheet_text(path: Path) -> str:
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True)
    sheet = book.active
    lines = []
    for row in sheet.iter_rows(max_row=200, max_col=12, values_only=True):
        cells = [str(cell).strip() for cell in row if cell not in (None, "")]
        if cells:
            lines.append(" | ".join(cells))
    book.close()
    return "\n".join(lines)[:80_000]


_HEADER_MAP = {
    "дата": "planned_on",
    "date": "planned_on",
    "день": "planned_on",
    "тема": "topic",
    "topic": "topic",
    "заголовок": "topic",
    "формат": "format",
    "format": "format",
    "тип": "format",
    "площадка": "platform",
    "платформа": "platform",
    "platform": "platform",
    "рубрика": "rubric",
    "rubric": "rubric",
    "заметки": "notes",
    "notes": "notes",
    "комментарий": "notes",
}


def _normalize_format(value: str) -> str:
    raw = (value or "").strip().casefold()
    if raw in {"video", "видео", "ролик", "reels", "shorts", "tiktok", "клип"}:
        return "video"
    if raw in {"both", "оба", "пост+видео", "пост и видео", "все"}:
        return "both"
    return "post"


def parse_plan_table(filename: str, payload: bytes) -> list[dict]:
    suffix = Path(filename).suffix.lower()
    if suffix == ".xlsx":
        rows = _xlsx_rows(payload)
    else:
        text = payload.decode("utf-8-sig", errors="replace")
        sample = text[:2000]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        rows = list(reader)
    if not rows:
        raise IngestError("В таблице нет строк")
    items = []
    for row in rows:
        mapped = {}
        for key, value in row.items():
            if key is None:
                continue
            field = _HEADER_MAP.get(str(key).strip().casefold().lstrip("\ufeff"))
            if field:
                mapped[field] = "" if value is None else str(value).strip()
        topic = mapped.get("topic") or ""
        if not topic:
            continue
        items.append(
            {
                "planned_on": (mapped.get("planned_on") or "")[:32],
                "topic": topic[:300],
                "format": _normalize_format(mapped.get("format") or "post"),
                "platform": (mapped.get("platform") or "")[:40],
                "rubric": (mapped.get("rubric") or "")[:80],
                "notes": (mapped.get("notes") or "")[:500],
            }
        )
    if not items:
        raise IngestError("Не нашёл колонку «тема». Нужны заголовки: дата, тема, формат, площадка, рубрика, заметки.")
    return items


def _xlsx_rows(payload: bytes) -> list[dict]:
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    sheet = book.active
    iterator = sheet.iter_rows(values_only=True)
    try:
        header = next(iterator)
    except StopIteration:
        book.close()
        return []
    keys = ["" if cell is None else str(cell).strip() for cell in header]
    rows = []
    for raw in iterator:
        item = {}
        empty = True
        for key, cell in zip(keys, raw):
            if not key:
                continue
            if cell not in (None, ""):
                empty = False
            item[key] = "" if cell is None else str(cell).strip()
        if not empty:
            rows.append(item)
    book.close()
    return rows
