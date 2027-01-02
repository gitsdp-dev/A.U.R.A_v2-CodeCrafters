"""core/tasks/web.py — reading a web page or a PDF in full with metadata extraction.

A search result is a snippet, and a report written from snippets is a report
about headlines. This fetches the page itself and reduces it to its text: the
title, the headings and the paragraphs, without scripts, menus or footers —
plus bibliographic metadata (author, publication date, site name, canonical URL)
for real citations and reliability scoring.

fetch_document() returns {"url", "title", "text", "canonical_url", "metadata"}.
fetch_page() is the tool's answer: the same text, cut to size and wrapped as
untrusted content (core/outcome.py).

PUBLIC ADDRESSES ONLY
    Every address, and every redirect along the way, is resolved first and
    refused if it points at a loopback, private, link-local or otherwise
    non-public network. Redirects are followed by hand for that reason.

ANTI-HANG
    Enforces both per-read timeout and total wall-clock download deadline so a
    slow-trickling server cannot stall a research worker indefinitely.
"""
from __future__ import annotations

import ipaddress
import re
import socket
import tempfile
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

from core import outcome

_MAX_BYTES = 6_000_000          # a page larger than this is not an article
_MAX_PDF_BYTES = 20_000_000
_MAX_REDIRECTS = 4
_TIMEOUT = 15
_TOTAL_DEADLINE_S = 25.0
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class Refused(ValueError):
    """The address may not be fetched."""


class FetchError(RuntimeError):
    """The address was allowed, but nothing readable came back."""


def check_url(url: str) -> str:
    """The URL if it may be fetched; raises Refused with a reason otherwise."""
    url = str(url or "").strip()
    parts = urlparse(url)
    if parts.scheme not in ("http", "https"):
        raise Refused("only http and https addresses can be read")
    host = parts.hostname
    if not host:
        raise Refused("the address has no host")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror:
        raise Refused(f"'{host}' does not resolve") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise Refused(f"'{host}' points at a local or private network address")
    return url


def _meta_content(soup, *attrs_list) -> str:
    for attrs in attrs_list:
        tag = soup.find("meta", attrs=attrs)
        if tag:
            val = str(tag.get("content") or "").strip()
            if val:
                return val
    return ""


def _clean_date(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    # Prefer ISO YYYY-MM-DD when present (also covers PDF D:YYYYMMDD...)
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return m.group(0)
    m = re.search(r"D:(\d{4})(\d{2})(\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.search(r"\b(19|20)\d{2}\b", text)
    return m.group(0) if m else text[:40]


def _extract_html_metadata(soup, final_url: str) -> tuple[str, dict]:
    canonical = ""
    link = soup.find("link", rel=lambda v: v and "canonical" in [x.lower() for x in (v if isinstance(v, list) else [v])])
    if link and link.get("href"):
        candidate = str(link["href"]).strip()
        if candidate.startswith(("http://", "https://")):
            canonical = candidate
        else:
            canonical = urljoin(final_url, candidate)

    # Authors (multiple meta conventions)
    authors: list[str] = []
    for tag in soup.find_all("meta", attrs={"name": re.compile(r"^(author|citation_author|dc\.creator|byl)$", re.I)}):
        val = " ".join(str(tag.get("content") or "").split())
        if val and val not in authors:
            authors.append(val[:120])
    if not authors:
        og_author = _meta_content(
            soup,
            {"property": "article:author"},
            {"name": "twitter:creator"},
        )
        if og_author and not og_author.startswith(("http://", "https://")):
            authors.append(og_author[:120])

    pub_date = _clean_date(_meta_content(
        soup,
        {"property": "article:published_time"},
        {"property": "og:published_time"},
        {"name": "citation_publication_date"},
        {"name": "citation_date"},
        {"name": "pubdate"},
        {"name": "publishdate"},
        {"name": "date"},
        {"name": "dc.date"},
        {"name": "DC.date.issued"},
    ))
    if not pub_date:
        time_tag = soup.find("time", attrs={"datetime": True})
        if time_tag:
            pub_date = _clean_date(time_tag.get("datetime") or "")

    site_name = _meta_content(
        soup,
        {"property": "og:site_name"},
        {"name": "application-name"},
        {"name": "citation_journal_title"},
        {"name": "publisher"},
    )[:120]

    description = _meta_content(
        soup,
        {"name": "description"},
        {"property": "og:description"},
    )[:300]

    doi = _meta_content(
        soup,
        {"name": "citation_doi"},
        {"name": "dc.identifier"},
        {"name": "DOI"},
    )
    if doi:
        m = re.search(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", doi, re.I)
        doi = m.group(0) if m else ""

    return canonical or final_url, {
        "authors": authors[:8],
        "publication_date": pub_date,
        "site_name": site_name,
        "description": description,
        "doi": doi,
        "content_type": "html",
    }


def _text_from_html(raw: bytes, encoding: str | None, final_url: str = "") -> tuple[str, str, str, dict]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw, "html.parser", from_encoding=encoding)
    title = (soup.title.get_text(" ", strip=True) if soup.title else "")[:300]
    canonical_url, metadata = _extract_html_metadata(soup, final_url)
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header",
                     "aside", "form", "iframe", "button"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    lines = []
    for el in root.find_all(["h1", "h2", "h3", "h4", "p", "li", "td", "th", "pre", "blockquote"]):
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        if el.name in ("h1", "h2", "h3", "h4"):
            lines.append(f"\n## {text}")
        elif el.name == "li":
            lines.append(f"- {text}")
        else:
            lines.append(text)
    body = "\n".join(lines).strip()
    if len(body) < 200:                     # pages that are not built from <p>
        body = root.get_text("\n", strip=True)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return title, body, canonical_url, metadata


def _text_from_pdf(data: bytes) -> tuple[str, str, dict]:
    import pdfplumber

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
        fh.write(data)
        tmp = Path(fh.name)
    try:
        out = []
        title = ""
        authors: list[str] = []
        pub_date = ""
        with pdfplumber.open(str(tmp)) as pdf:
            meta = pdf.metadata or {}
            title = str(meta.get("Title") or "").strip()[:300]
            author_raw = str(meta.get("Author") or "").strip()
            if author_raw:
                authors = [a.strip()[:120] for a in re.split(r"[;,]", author_raw) if a.strip()][:8]
            pub_date = _clean_date(str(meta.get("CreationDate") or meta.get("ModDate") or ""))
            for page in pdf.pages[:40]:
                out.append(page.extract_text() or "")
        return title, "\n\n".join(out).strip(), {
            "authors": authors,
            "publication_date": pub_date,
            "site_name": "",
            "description": "",
            "doi": "",
            "content_type": "pdf",
        }
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def fetch_document(url: str, *, deadline_s: float = _TOTAL_DEADLINE_S) -> dict:
    """{"url", "canonical_url", "title", "text", "metadata"}. Raises Refused or FetchError."""
    import requests

    started = time.monotonic()
    deadline = started + max(5.0, float(deadline_s))
    current = check_url(url)
    resp = None
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            remaining = max(2.0, min(_TIMEOUT, deadline - time.monotonic()))
            if time.monotonic() >= deadline:
                raise FetchError("page loading timed out")
            resp = requests.get(
                current,
                headers={"User-Agent": _UA, "Accept-Language": "en,*;q=0.7"},
                timeout=remaining,
                allow_redirects=False,
                stream=True,
            )
            if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
                nxt = resp.headers.get("Location")
                resp.close()
                if not nxt:
                    break
                current = check_url(urljoin(current, nxt))
                continue
            break
        else:
            raise FetchError("too many redirects")
    except (Refused, FetchError):
        raise
    except Exception as e:
        raise FetchError(f"could not load the page ({type(e).__name__})") from None

    if resp is None:
        raise FetchError("no response received")
    if resp.status_code >= 400:
        code = resp.status_code
        resp.close()
        raise FetchError(f"the site answered {code}")

    ctype = (resp.headers.get("Content-Type") or "").lower()
    limit = _MAX_PDF_BYTES if "pdf" in ctype or current.lower().endswith(".pdf") else _MAX_BYTES
    chunks, size = [], 0
    try:
        for chunk in resp.iter_content(65536):
            if time.monotonic() >= deadline:
                break
            size += len(chunk)
            if size > limit:
                break
            chunks.append(chunk)
    except Exception as e:
        raise FetchError(f"the download broke off ({type(e).__name__})") from None
    finally:
        resp.close()
    data = b"".join(chunks)
    if not data:
        raise FetchError("the page returned empty content")

    canonical_url = current
    metadata: dict = {"authors": [], "publication_date": "", "site_name": "",
                      "description": "", "doi": "", "content_type": ctype[:40]}
    try:
        if "pdf" in ctype or data[:5] == b"%PDF-":
            title, body, metadata = _text_from_pdf(data)
        elif "html" in ctype or b"<html" in data[:2000].lower():
            title, body, canonical_url, metadata = _text_from_html(data, resp.encoding, current)
        elif ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
            title, body = "", data.decode(resp.encoding or "utf-8", errors="replace")
        else:
            raise FetchError(f"not a readable page ({ctype or 'unknown type'})")
    except FetchError:
        raise
    except Exception as e:
        raise FetchError(f"could not read the content ({type(e).__name__})") from None

    body = body.strip()
    if not body:
        raise FetchError("the page has no readable text (it may need a browser)")
    return {
        "url": current,
        "canonical_url": canonical_url or current,
        "title": title,
        "text": body,
        "metadata": metadata,
    }


def format_page(doc: dict, max_chars: int = 15_000) -> str:
    max_chars = max(2_000, min(40_000, int(max_chars or 15_000)))
    body = doc["text"]
    meta = doc.get("metadata") or {}
    meta_lines = [f"URL: {doc['url']}", f"TITLE: {doc.get('title') or ''}"]
    if meta.get("authors"):
        meta_lines.append("AUTHORS: " + ", ".join(meta["authors"]))
    if meta.get("publication_date"):
        meta_lines.append(f"DATE: {meta['publication_date']}")
    if meta.get("site_name"):
        meta_lines.append(f"SITE: {meta['site_name']}")
    if meta.get("doi"):
        meta_lines.append(f"DOI: {meta['doi']}")
    text = "\n".join(meta_lines) + f"\n\n{body[:max_chars]}"
    if len(body) > max_chars:
        text += f"\n\n[page truncated at {max_chars} of {len(body)} characters]"
    return outcome.untrusted("web", text)


def fetch_page(url: str, max_chars: int = 15_000) -> str:
    try:
        return format_page(fetch_document(url), max_chars)
    except (Refused, FetchError) as e:
        return outcome.failed("fetch_page", str(e), url=url)
