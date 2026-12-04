"""Parsers for the radar's sources: RSS/Atom feeds, markdown limit tables, plain text.

Everything here is pure (bytes in, data out) so it is tested without the network. Feeds
are untrusted: titles and summaries become plain text (tags dropped, entities decoded,
length capped) and a link is kept only when it is http(s), so nothing from a feed can
become markup or a javascript: link in the app.
"""

from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

TITLE_MAX = 220
SUMMARY_MAX = 320

_TAG = re.compile(r"<[^>]*>")
_WS = re.compile(r"\s+")
_SCRIPTS = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)


def plain(text: str | None, limit: int) -> str:
    """HTML or text -> one line of plain text, at most `limit` characters."""
    if not text:
        return ""
    text = _SCRIPTS.sub(" ", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(html.unescape(text))  # feeds often escape twice
    text = _TAG.sub(" ", text)  # tags that were escaped in the source
    text = _WS.sub(" ", text).strip()
    if len(text) > limit:
        cut = text[: limit - 1]
        text = (cut.rsplit(" ", 1)[0] if " " in cut[limit // 2:] else cut).rstrip(" ,.;:-") + "…"
    return text


def safe_url(url: str | None) -> str | None:
    """Only absolute http(s) addresses; anything else (javascript:, data:, relative) is dropped."""
    if not url:
        return None
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc or any(c in url for c in "\r\n\t <>\"'"):
        return None
    return url


def _date(value: str | None) -> str | None:
    """RFC 822 (RSS) or ISO 8601 (Atom) -> ISO 8601 UTC; None if unreadable."""
    if not value:
        return None
    value = value.strip()
    dt: datetime | None = None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    for c in el:
        if _local(c.tag) in names:
            return c
    return None


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return "".join(el.itertext())


def item_id(link: str | None, title: str, guid: str | None = None) -> str:
    return hashlib.sha1((guid or link or title).encode("utf-8", "replace")).hexdigest()[:16]


def parse_feed(data: bytes) -> list[dict]:
    """RSS 2.0, RSS 1.0 (RDF) or Atom -> [{id, title, url, summary, published}], newest first
    as the feed gives them. Raises ValueError on anything that is not a feed."""
    if b"<!ENTITY" in data[:4096]:  # no DTD tricks (entity expansion)
        raise ValueError("feed declares entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"not XML: {exc}") from None
    kind = _local(root.tag)
    if kind == "rss":
        channel = _child(root, "channel")
        entries = [c for c in (channel if channel is not None else []) if _local(c.tag) == "item"]
    elif kind == "rdf":
        entries = [c for c in root if _local(c.tag) == "item"]
    elif kind == "feed":
        entries = [c for c in root if _local(c.tag) == "entry"]
    else:
        raise ValueError(f"not a feed: <{kind}>")
    out: list[dict] = []
    for e in entries:
        title = plain(_text(_child(e, "title")), TITLE_MAX)
        link = None
        if kind == "feed":
            for c in e:
                if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate" and c.get("href"):
                    link = c.get("href")
                    break
        else:
            link = _text(_child(e, "link")).strip() or None
        link = safe_url(link)
        guid = _text(_child(e, "guid", "id")).strip() or None
        summary_el = _child(e, "description", "summary", "content", "encoded")
        summary = plain(_text(summary_el), SUMMARY_MAX)
        if summary == title:
            summary = ""
        published = _date(_text(_child(e, "pubdate", "published", "updated", "date")))
        if not title or not link:
            continue
        out.append({"id": item_id(link, title, guid), "title": title, "url": link, "summary": summary, "published": published})
    return out


# ------------------------------------------------------------------ markdown limit tables

_NUM = re.compile(r"^\s*([\d.,]+)\s*([kKmMbB]?)\s*$")


def number(cell: str) -> int | None:
    """«30» -> 30, «1K» -> 1000, «14.4K» -> 14400, «1,000» -> 1000, «-» -> None."""
    m = _NUM.match(cell.replace(" ", "").replace("\xa0", ""))
    if not m:
        return None
    raw, suffix = m.groups()
    raw = raw.replace(",", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    value *= {"k": 1e3, "m": 1e6, "b": 1e9}.get(suffix.lower(), 1)
    return int(round(value))


def parse_md_tables(text: str) -> list[dict]:
    """Every markdown table row that names a model, as {model, rpm, rpd, tpm, tpd}. The header
    decides which column is which (RPM/RPD/TPM/TPD, case-insensitive); other tables are skipped."""
    rows: list[dict] = []
    header: list[str] | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            header = None
            continue
        cells = [c.strip().strip("`*") for c in line.strip("|").split("|")]
        if header is None:
            header = [c.lower() for c in cells]
            continue
        if all(set(c) <= set("-: ") for c in cells):
            continue  # the separator row
        cols = {name: i for i, name in enumerate(header)}
        if not {"rpm", "rpd"} <= cols.keys():
            continue
        model = cells[0] if cells else ""
        if not model or " " in model.strip():
            continue
        row = {"model": model}
        for key in ("rpm", "rpd", "tpm", "tpd"):
            i = cols.get(key)
            row[key] = number(cells[i]) if i is not None and i < len(cells) else None
        rows.append(row)
    return rows


def fingerprint(text: str) -> str:
    """A hash of the text that ignores whitespace (a page re-rendered the same way is unchanged)."""
    return hashlib.sha256(_WS.sub(" ", text).strip().encode("utf-8", "replace")).hexdigest()[:20]
