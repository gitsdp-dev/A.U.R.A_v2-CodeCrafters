"""core/tasks/sources.py — source quality scoring, deduplication, and real citations.

Maintains a structured bibliography for every research task without ever
fabricating authors, titles, publication dates, or DOIs.

CAPABILITIES
    - Canonical URL normalization & deduplication (strips tracking params,
      fragments, trailing slashes, and www. prefix for matching).
    - Source authority & reliability scoring (0.0-1.0, tier high/medium/low,
      source_type classification: primary_research, government, academic,
      official_doc, reference, news, secondary, community).
    - Independent domain counting & conflict tracking for cross-verification.
    - Citation & reference list formatting in: apa, ieee, mla, chicago, numbered.
    - Honest missing-metadata handling (never invents fields).
"""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qsl, urldefrag, urlencode, urlparse, urlunparse

CITATION_STYLES = ("apa", "ieee", "mla", "chicago", "numbered")

_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "source",
})

_PRIMARY_SCHOLARLY_DOMAINS = (
    "arxiv.org", "nature.com", "science.org", "sciencemag.org", "ieee.org",
    "ieeexplore.ieee.org", "acm.org", "dl.acm.org", "springer.com",
    "link.springer.com", "sciencedirect.com", "cell.com", "thelancet.com",
    "nejm.org", "bmj.com", "pnas.org", "plos.org", "frontiersin.org",
    "mdpi.com", "biorxiv.org", "medrxiv.org", "ssrn.com", "pubmed.ncbi.nlm.nih.gov",
    "pmc.ncbi.nlm.nih.gov", "semanticscholar.org", "wiley.com", "tandfonline.com",
    "oup.com", "cambridge.org", "aps.org", "iop.org", "rsc.org", "acs.org",
)

_GOVERNMENT_OR_INTL_DOMAINS = (
    "who.int", "un.org", "ipcc.ch", "iea.org", "worldbank.org", "imf.org",
    "oecd.org", "europa.eu", "nist.gov", "nasa.gov", "nih.gov", "cdc.gov",
    "epa.gov", "energy.gov", "noaa.gov", "usgs.gov", "nsf.gov", "fda.gov",
    "bls.gov", "census.gov", "gov.uk", "esa.int", "cern.ch", "iso.org",
    "itu.int", "nrel.gov", "ornl.gov", "sandia.gov",
)

_OFFICIAL_TECH_DOCS = (
    "docs.python.org", "developer.mozilla.org", "learn.microsoft.com",
    "cloud.google.com", "ai.google.dev", "docs.aws.amazon.com",
    "kubernetes.io", "w3.org", "ietf.org", "datatracker.ietf.org",
    "rfc-editor.org", "pytorch.org", "tensorflow.org", "huggingface.co",
    "ibm.com", "intel.com", "nvidia.com", "amd.com", "arm.com",
)

_REFERENCE_DOMAINS = (
    "britannica.com", "plato.stanford.edu", "scholarpedia.org",
    "wikipedia.org", "wolframalpha.com",
)

_REPUTABLE_NEWS_DOMAINS = (
    "reuters.com", "apnews.com", "bbc.com", "bbc.co.uk", "nature.com",
    "economist.com", "ft.com", "nytimes.com", "washingtonpost.com",
    "theguardian.com", "arstechnica.com", "spectrum.ieee.org",
    "technologyreview.com", "quantamagazine.org", "newscientist.com",
    "scientificamerican.com", "bloomberg.com", "cnbc.com", "dw.com",
    "aljazeera.com", "npr.org",
)

_LOW_AUTHORITY_DOMAINS = (
    "reddit.com", "quora.com", "pinterest.com", "tiktok.com", "instagram.com",
    "facebook.com", "x.com", "twitter.com", "tumblr.com", "answers.com",
    "yahoo.com", "wikihow.com", "medium.com", "substack.com", "blogspot.com",
    "wordpress.com",
)

_LOW_VALUE_URL_HINTS = (
    "/tag/", "/tags/", "/category/", "/search?", "/login", "/signup", "/subscribe",
)


def extract_domain(url: str) -> str:
    """Normalized registrable-like host without leading www."""
    host = (urlparse(str(url or "").strip()).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _domain_matches(domain: str, candidates: tuple[str, ...]) -> bool:
    return any(domain == c or domain.endswith("." + c) for c in candidates)


def url_key(url: str) -> str:
    """Canonical deduplication key: strips fragments, tracking params, trailing slash."""
    raw = urldefrag(str(url or "").strip())[0]
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return raw.rstrip("/")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    netloc = host
    if parsed.port and not ((scheme == "http" and parsed.port == 80) or (scheme == "https" and parsed.port == 443)):
        netloc = f"{host}:{parsed.port}"
    path = parsed.path.rstrip("/") or ""
    query_pairs = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    query_pairs.sort()
    query = urlencode(query_pairs)
    return urlunparse((scheme, netloc, path, "", query, ""))


def classify_source_type(url: str, title: str = "", content_type: str = "") -> str:
    domain = extract_domain(url)
    low_url = str(url or "").lower()
    if not domain:
        return "secondary"
    if _domain_matches(domain, _PRIMARY_SCHOLARLY_DOMAINS):
        return "primary_research"
    if domain.endswith(".gov") or ".gov." in domain or _domain_matches(domain, _GOVERNMENT_OR_INTL_DOMAINS):
        return "government"
    if domain.endswith(".edu") or ".ac." in domain:
        return "academic"
    if _domain_matches(domain, _OFFICIAL_TECH_DOCS):
        return "official_doc"
    if _domain_matches(domain, _REFERENCE_DOMAINS):
        return "reference"
    if _domain_matches(domain, _REPUTABLE_NEWS_DOMAINS):
        return "news"
    if _domain_matches(domain, _LOW_AUTHORITY_DOMAINS):
        return "community"
    if content_type == "pdf" or low_url.endswith(".pdf"):
        if any(tok in (title + " " + low_url).lower() for tok in ("report", "paper", "study", "journal", "proceedings", "whitepaper")):
            return "primary_research"
    return "secondary"


_BASE_SCORES = {
    "primary_research": 0.90,
    "government": 0.88,
    "academic": 0.84,
    "official_doc": 0.82,
    "news": 0.68,
    "reference": 0.66,
    "secondary": 0.50,
    "community": 0.30,
}


def score_source(entry: dict) -> tuple[float, str, str]:
    """Return (reliability_score 0..1, reliability_tier high|medium|low, source_type)."""
    url = str(entry.get("url") or "")
    title = str(entry.get("title") or "")
    ctype = str(entry.get("content_type") or "")
    stype = classify_source_type(url, title=title, content_type=ctype)
    score = _BASE_SCORES.get(stype, 0.50)

    # Read in full vs snippet only
    if entry.get("read"):
        score += 0.08
    else:
        score -= 0.15

    # Metadata completeness signals
    if entry.get("authors"):
        score += 0.03
    if entry.get("doi"):
        score += 0.05
    pub = str(entry.get("publication_date") or "")
    if pub:
        m = re.search(r"\b(19|20)\d{2}\b", pub)
        if m:
            year = int(m.group(0))
            current_year = time.localtime().tm_year
            if current_year - year <= 3:
                score += 0.04
            elif current_year - year > 12 and stype not in ("primary_research", "reference", "academic"):
                score -= 0.08

    # Low-value page pattern penalty
    low_url = url.lower()
    if any(hint in low_url for hint in _LOW_VALUE_URL_HINTS):
        score -= 0.15

    # Inaccessible penalty
    if entry.get("status") == "inaccessible":
        score = min(score, 0.25)

    score = round(max(0.05, min(0.99, score)), 2)
    tier = "high" if score >= 0.75 else "medium" if score >= 0.50 else "low"
    return score, tier, stype


def build_source_entry(n: int, url: str, *, title: str = "", read: bool = False,
                       page: str = "", metadata: dict | None = None,
                       canonical_url: str = "") -> dict:
    """Create a normalized source entry record."""
    meta = metadata or {}
    entry = {
        "n": int(n),
        "url": str(url or "").strip(),
        "canonical_url": str(canonical_url or url or "").strip(),
        "domain": extract_domain(canonical_url or url),
        "title": " ".join(str(title or "").split())[:240],
        "authors": [str(a).strip()[:120] for a in (meta.get("authors") or []) if str(a).strip()][:8],
        "site_name": str(meta.get("site_name") or "").strip()[:120],
        "publication_date": str(meta.get("publication_date") or "").strip()[:40],
        "doi": str(meta.get("doi") or "").strip()[:120],
        "content_type": str(meta.get("content_type") or "").strip()[:40],
        "access_date": time.strftime("%Y-%m-%d"),
        "read": bool(read),
        "page": str(page or ""),
        "status": "verified" if read else "snippet_only",
        "claims_supported": 0,
        "conflict_notes": [],
    }
    score, tier, stype = score_source(entry)
    entry["reliability_score"] = score
    entry["reliability_tier"] = tier
    entry["source_type"] = stype
    return entry


def merge_source_entry(existing: dict, *, url: str = "", canonical_url: str = "",
                       title: str = "", read: bool | None = None, page: str = "",
                       metadata: dict | None = None, status: str = "") -> dict:
    """Merge new metadata into an existing source entry without losing verified data."""
    merged = dict(existing)
    if canonical_url and not merged.get("canonical_url"):
        merged["canonical_url"] = canonical_url
    if url and not merged.get("url"):
        merged["url"] = url
    if not merged.get("domain"):
        merged["domain"] = extract_domain(merged.get("canonical_url") or merged.get("url") or "")
    if title and not merged.get("title"):
        merged["title"] = " ".join(str(title).split())[:240]
    if metadata:
        if metadata.get("authors") and not merged.get("authors"):
            merged["authors"] = [str(a).strip()[:120] for a in metadata["authors"] if str(a).strip()][:8]
        for field in ("site_name", "publication_date", "doi", "content_type"):
            if metadata.get(field) and not merged.get(field):
                merged[field] = str(metadata[field]).strip()[:120]
    if read is True:
        merged["read"] = True
        merged["status"] = "verified"
    elif status:
        merged["status"] = status
    if page:
        merged["page"] = page
    merged.setdefault("access_date", time.strftime("%Y-%m-%d"))
    merged.setdefault("claims_supported", 0)
    merged.setdefault("conflict_notes", [])
    score, tier, stype = score_source(merged)
    merged["reliability_score"] = score
    merged["reliability_tier"] = tier
    merged["source_type"] = stype
    return merged


def deduplicate_sources(sources_map: dict) -> list[dict]:
    """Return unique source entries ordered by citation number `n`."""
    by_n: dict[int, dict] = {}
    seen_canonical: set[str] = set()
    for entry in sources_map.values():
        if not isinstance(entry, dict) or not entry.get("n"):
            continue
        n = int(entry["n"])
        ckey = url_key(entry.get("canonical_url") or entry.get("url") or "")
        if n in by_n:
            continue
        if ckey and ckey in seen_canonical:
            continue
        if ckey:
            seen_canonical.add(ckey)
        by_n[n] = entry
    return [by_n[k] for k in sorted(by_n)]


def rank_search_results(rows: list[dict], already_read: set[str] | None = None) -> list[dict]:
    """Sort search result rows by authority heuristic, skipping duplicates."""
    seen = set(already_read or ())
    ranked: list[tuple[float, int, dict]] = []
    for idx, row in enumerate(rows or []):
        url = str(row.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        key = url_key(url)
        if not key or key in seen:
            continue
        seen.add(key)
        score, _tier, stype = score_source({"url": url, "title": row.get("title") or "", "read": False})
        enriched = dict(row)
        enriched["source_type"] = stype
        enriched["authority_hint"] = score
        ranked.append((score, -idx, enriched))
    ranked.sort(reverse=True)
    return [item[2] for item in ranked]


def independent_domains(entries: list[dict]) -> set[str]:
    return {
        extract_domain(e.get("canonical_url") or e.get("url") or "")
        for e in entries
        if extract_domain(e.get("canonical_url") or e.get("url") or "")
    }


def _year_only(date_str: str) -> str:
    m = re.search(r"\b(19|20)\d{2}\b", str(date_str or ""))
    return m.group(0) if m else ""


def _fmt_authors_list(authors: list[str]) -> str:
    cleaned = [a.strip() for a in (authors or []) if a and a.strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} & {cleaned[1]}"
    return ", ".join(cleaned[:-1]) + f", & {cleaned[-1]}"


def normalize_citation_style(style: str | None, *, topic_hint: str = "") -> str:
    low = str(style or "").strip().lower()
    if low in CITATION_STYLES:
        return low
    if "ieee" in low:
        return "ieee"
    if "apa" in low:
        return "apa"
    if "mla" in low:
        return "mla"
    if "chicago" in low:
        return "chicago"
    if "num" in low:
        return "numbered"
    # Sensible topic-based default: IEEE for engineering/CS/physics, APA otherwise.
    hint = str(topic_hint or "").lower()
    if any(k in hint for k in ("quantum", "semiconductor", "robot", "electric vehicle", "engineering",
                               "algorithm", "neural", "circuit", "hardware", "battery", "network")):
        return "ieee"
    return "apa"


def format_reference(num: int, entry: dict, style: str = "numbered") -> str:
    """Format one bibliographic reference strictly from recorded metadata.

    Never fabricates authors, dates, publication names, or DOIs.
    """
    style = normalize_citation_style(style)
    title = str(entry.get("title") or "").strip() or entry.get("domain") or "Untitled source"
    url = str(entry.get("url") or "").strip()
    site = str(entry.get("site_name") or "").strip() or str(entry.get("domain") or "").strip()
    authors = [str(a).strip() for a in (entry.get("authors") or []) if str(a).strip()]
    pub_date = str(entry.get("publication_date") or "").strip()
    year = _year_only(pub_date)
    doi = str(entry.get("doi") or "").strip()
    access = str(entry.get("access_date") or "").strip()
    note = "" if entry.get("read") else " [search snippet only — full page not verified]"
    doi_part = f" https://doi.org/{doi}" if doi else ""

    if style == "ieee":
        parts = []
        if authors:
            parts.append(", ".join(authors[:3]) + (" et al." if len(authors) > 3 else ""))
        parts.append(f'"{title},"')
        if site:
            parts.append(f"{site},")
        if pub_date:
            parts.append(f"{pub_date}.")
        elif access:
            parts.append(f"accessed {access}.")
        if doi:
            parts.append(f"doi: {doi}.")
        elif url:
            parts.append(f"[Online]. Available: {url}")
        return f"[{num}] " + " ".join(parts) + note

    if style == "apa":
        author_str = _fmt_authors_list(authors) if authors else site or "Unknown organization"
        date_str = f"({year})." if year else "(n.d.)."
        site_str = f" {site}." if (site and site != author_str) else ""
        tail = doi_part if doi else (f" {url}" if url else "")
        return f"[{num}] {author_str} {date_str} {title}.{site_str}{tail}{note}"

    if style == "mla":
        author_str = (authors[0] + (" et al." if len(authors) > 1 else "") + ". ") if authors else ""
        site_str = f"{site}, " if site else ""
        date_str = f"{pub_date}, " if pub_date else ""
        acc_str = f" Accessed {access}." if access else ""
        return f"[{num}] {author_str}\"{title}.\" {site_str}{date_str}{url}.{acc_str}{note}"

    if style == "chicago":
        author_str = (authors[0] + (" et al." if len(authors) > 1 else "") + ". ") if authors else ""
        site_str = f"{site}. " if site else ""
        date_str = f"{pub_date}. " if pub_date else ""
        acc_str = f"Accessed {access}. " if (not pub_date and access) else ""
        return f"[{num}] {author_str}\"{title}.\" {site_str}{date_str}{acc_str}{url}.{note}"

    # Default: simple numbered
    date_part = f" ({pub_date})" if pub_date else ""
    site_part = f" — {site}" if site else ""
    return f"{num}. {title}{site_part}{date_part} — {url}{note}"


def format_reference_list(entries: list[dict], style: str = "numbered",
                          renumber: dict[int, int] | None = None) -> list[str]:
    lines = []
    for e in entries:
        old_n = int(e["n"])
        new_n = renumber.get(old_n, old_n) if renumber else old_n
        lines.append(format_reference(new_n, e, style=style))
    return lines


def summarize_source_quality(entries: list[dict]) -> dict:
    """Aggregate metrics for the research report & task monitor."""
    total = len(entries)
    read_count = sum(1 for e in entries if e.get("read"))
    high = sum(1 for e in entries if e.get("reliability_tier") == "high")
    med = sum(1 for e in entries if e.get("reliability_tier") == "medium")
    low = sum(1 for e in entries if e.get("reliability_tier") == "low")
    domains = independent_domains(entries)
    return {
        "total": total,
        "read_in_full": read_count,
        "snippet_only": total - read_count,
        "unique_domains": len(domains),
        "high_reliability": high,
        "medium_reliability": med,
        "low_reliability": low,
    }
