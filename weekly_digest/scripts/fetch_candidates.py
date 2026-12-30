#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Scheduled Candidate Harvester & Formatter (0 LLM Tokens)

Features:
1. Pure Python 3.9+ stdlib (zero third-party dependencies; runs on VPS Cron, GitHub Actions, or locally).
2. Built-in support for 5 free official academic APIs (composable):
   - crossref   : Fetches new DOIs, titles, authors, subjects, and abstracts by journal ISSN list and date range
   - pubmed     : NCBI E-utilities (esearch + efetch XML) for titles, authors, abstracts, keywords, and MeSH terms
   - europepmc  : Europe PMC REST API for JSON metadata, keywords/MeSH, and OA fullTextXML links
   - biorxiv    : Official bioRxiv API for preprints by date range and subject category
   - openalex   : OpenAlex REST API with multi-ISSN/query filtering, inverted-index abstract reconstruction, and topics
3. Automatically excludes non-primary-research articles by default (Review / Systematic Review / Meta-Analysis / Editorial /
   News & Views / Letter / Corrigendum / Erratum / Retraction / Case Report) at both the API query layer
   and local metadata/title layer (disable with --include-non-research).
4. Deep cleaning and multi-format export (--output-format jsonl,md,csv or all), multi-profile support,
   cross-source DOI dedup, historical dedup, fault isolation, and rotating logs.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paper_identity import normalize_doi, numeric_pmid, paper_key
from ledger import write_json, read_ledger, reconcile_batch

try:
    import security_gates as sg
except ImportError:
    sg = None

SUPPORTED_APIS = ("crossref", "pubmed", "europepmc", "biorxiv", "openalex")
SUPPORTED_FORMATS = ("jsonl", "md", "csv")

DEFAULT_ISSNS = [
    "1548-7091",  # Nature Methods
    "1087-0156",  # Nature Biotechnology
    "0305-1048",  # Nucleic Acids Research
    "2161-5063",  # ACS Synthetic Biology
]

DEFAULT_BIORXIV_CATEGORIES = [
    "synthetic biology",
    "molecular biology",
    "bioinformatics",
    "biochemistry",
]

DEFAULT_POSITIVE_KEYWORDS = [
    "cloning",
    "assembly",
    "ligase",
    "nuclease",
    "exonuclease",
    "endonuclease",
    "crispr",
    "cas9",
    "cas12",
    "cas13",
    "recombinase",
    "integrase",
    "prime editing",
    "base editing",
    "rna modification",
    "oligo",
    "rnascope",
    "hcr",
    "sanger",
    "sequencing",
    "plasmid",
    "conjugate",
    "aptamer",
    "polymerase",
]

DEFAULT_EXCLUDE_KEYWORDS = [
    "systematic review",
    "scoping review",
    "literature review",
    "narrative review",
    "umbrella review",
    "mini-review",
    "minireview",
    "meta-analysis",
    "meta analysis",
    "bibliometric analysis",
    "author correction",
    "publisher correction",
    "corrigendum",
    "erratum",
    "retraction note",
    "retrospective cohort",
    "clinical trial",
    "case report",
    "hospitalized patients",
]

# Non-research publication type blocklist for PubMed / Europe PMC / OpenAlex / Crossref
EXCLUDED_PUB_TYPES: Set[str] = {
    "review",
    "systematic review",
    "meta-analysis",
    "editorial",
    "comment",
    "commentary",
    "letter",
    "news",
    "perspective",
    "corrigendum",
    "erratum",
    "published erratum",
    "correction",
    "retraction",
    "retracted publication",
    "retraction of publication",
    "case reports",
    "case report",
    "biography",
    "book-chapter",
    "paratext",
    "errata",
}

# Fallback title patterns to catch unlabelled reviews from Crossref / bioRxiv
NON_RESEARCH_TITLE_RE = re.compile(
    r"(?:^(?:author\s+correction|publisher\s+correction|corrigendum|erratum|retraction|"
    r"editorial|commentary|perspective|news\s*&\s*views|letter\s+to\s+the\s+editor|"
    r"review|mini-?review|book\s+review)\s*[:\-–—]?|"
    r"\b(?:systematic\s+review|scoping\s+review|literature\s+review|narrative\s+review|"
    r"umbrella\s+review|mini-?review|meta-?analysis|bibliometric\s+analysis|"
    r"a\s+review\s+of|review\s+of\s+recent\s+advances|state-?of-?the-?art\s+review)\b)",
    re.IGNORECASE,
)

PUBMED_EXCLUDE_PT_CLAUSE = (
    'NOT ("Review"[pt] OR "Systematic Review"[pt] OR "Meta-Analysis"[pt] '
    'OR "Editorial"[pt] OR "Comment"[pt] OR "Letter"[pt] OR "News"[pt] '
    'OR "Published Erratum"[pt] OR "Retracted Publication"[pt] '
    'OR "Retraction of Publication"[pt] OR "Biography"[pt] OR "Case Reports"[pt])'
)

EPMC_EXCLUDE_PT_CLAUSE = (
    'NOT (PUB_TYPE:"Review" OR PUB_TYPE:"Systematic Review" OR PUB_TYPE:"Meta-Analysis" '
    'OR PUB_TYPE:"Editorial" OR PUB_TYPE:"Comment" OR PUB_TYPE:"Letter" OR PUB_TYPE:"News" '
    'OR PUB_TYPE:"Published Erratum" OR PUB_TYPE:"Retracted Publication" OR PUB_TYPE:"Case Reports")'
)

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
ABSTRACT_PREFIX_RE = re.compile(r"^(?:abstract|summary)(?:\s*[:.\-–—]\s*|\s+)", re.IGNORECASE)


@dataclass
class CandidatePaper:
    """Normalized candidate record formatted for Searcher and human review."""

    doi: str
    title: str
    journal: str
    pub_date: str
    abstract: str
    url: str
    authors: List[str] = field(default_factory=list)
    paper_keywords: List[str] = field(default_factory=list)
    matched_keywords: List[str] = field(default_factory=list)
    pub_types: List[str] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)
    pmid: Optional[str] = None
    pmcid: Optional[str] = None
    oa_fulltext_xml_url: Optional[str] = None
    category: Optional[str] = None
    cited_by_count: Optional[int] = None
    score: int = 0

    def dedupe_key(self) -> str:
        return paper_key(self.doi, self.title, self.pmid)


def clean_text(raw: Optional[str], max_chars: int = 2000, strip_abstract_prefix: bool = False) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    text = TAG_RE.sub(" ", text)
    text = WS_RE.sub(" ", text).strip()
    if strip_abstract_prefix:
        text = ABSTRACT_PREFIX_RE.sub("", text).strip()
    if max_chars > 0 and len(text) > max_chars:
        return text[: max_chars - 3].rstrip() + "..."
    return text


def dedupe_str_list(items: Iterable[str], limit: int = 12) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for raw in items:
        val = clean_text(raw, max_chars=80)
        if not val:
            continue
        key = val.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(val)
        if limit > 0 and len(out) >= limit:
            break
    return out


def is_non_research_paper(paper: CandidatePaper) -> bool:
    """Determine whether a record is non-primary research (review, meta-analysis, editorial, erratum, retraction, etc.)."""
    for pt in paper.pub_types:
        if pt.strip().lower() in EXCLUDED_PUB_TYPES:
            return True
    if NON_RESEARCH_TITLE_RE.search(paper.title):
        return True
    return False


def format_authors(authors: Sequence[str], max_display: int = 5) -> str:
    if not authors:
        return "N/A"
    if len(authors) <= max_display:
        return ", ".join(authors)
    return ", ".join(authors[:max_display]) + " et al."


def reconstruct_openalex_abstract(inverted_index: Optional[Dict[str, List[int]]]) -> str:
    if not inverted_index:
        return ""
    pos_to_word: Dict[int, str] = {}
    for word, positions in inverted_index.items():
        for pos in positions:
            pos_to_word[pos] = word
    if not pos_to_word:
        return ""
    return " ".join(pos_to_word[i] for i in sorted(pos_to_word))


def setup_logger(log_file: Optional[str], level_name: str) -> logging.Logger:
    logger = logging.getLogger("lab_digest.harvester")
    logger.setLevel(getattr(logging, level_name.upper(), logging.INFO))
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)

    return logger


class HttpClient:
    """Lightweight stdlib HTTP client with retries, timeouts, and User-Agent."""

    def __init__(
        self,
        mailto: str,
        timeout: int = 25,
        retries: int = 3,
        backoff_sec: float = 1.5,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.mailto = mailto
        self.timeout = timeout
        self.retries = max(1, retries)
        self.backoff_sec = backoff_sec
        self.logger = logger or logging.getLogger("lab_digest.harvester")
        self.user_agent = f"LabWeeklyDigest-Harvester/1.0 (mailto:{mailto})"

    def get_bytes(self, url: str, extra_headers: Optional[Dict[str, str]] = None) -> bytes:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, application/xml, text/xml;q=0.9, */*;q=0.8",
        }
        if extra_headers:
            headers.update(extra_headers)

        last_err: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as err:
                last_err = err
                if err.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    sleep_s = self.backoff_sec * attempt
                    self.logger.warning(
                        "HTTP %s on %s (attempt %d/%d), retrying in %.1fs",
                        err.code,
                        url.partition("?")[0][:120],
                        attempt,
                        self.retries,
                        sleep_s,
                    )
                    time.sleep(sleep_s)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                if attempt < self.retries:
                    sleep_s = self.backoff_sec * attempt
                    self.logger.warning(
                        "Network error on %s (attempt %d/%d): %s, retrying in %.1fs",
                        url.partition("?")[0][:120],
                        attempt,
                        self.retries,
                        err,
                        sleep_s,
                    )
                    time.sleep(sleep_s)
                    continue
                raise
        assert last_err is not None
        raise last_err

    def get_json(self, url: str) -> Dict[str, Any]:
        raw = self.get_bytes(url)
        return json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------------------
# Official academic API harvester adapters
# ---------------------------------------------------------------------------


def fetch_crossref(
    client: HttpClient,
    start_date: str,
    end_date: str,
    issns: Sequence[str],
    max_per_issn: int,
    abstract_max_chars: int,
    exclude_non_research: bool,
    logger: logging.Logger,
) -> List[CandidatePaper]:
    results: List[CandidatePaper] = []
    if not issns:
        logger.warning("[crossref] No ISSN list configured; skipping.")
        return results

    filter_parts = [f"from-pub-date:{start_date}", f"until-pub-date:{end_date}"]
    if exclude_non_research:
        filter_parts.append("type:journal-article")

    for issn in issns:
        params = urllib.parse.urlencode(
            {
                "filter": ",".join(filter_parts),
                "rows": str(max_per_issn),
                "sort": "published",
                "order": "desc",
                "mailto": client.mailto,
            }
        )
        url = f"https://api.crossref.org/journals/{urllib.parse.quote(issn)}/works?{params}"
        logger.debug("[crossref] GET %s", url)
        data = client.get_json(url)
        items = data.get("message", {}).get("items", [])
        logger.info("[crossref] ISSN %s returned %d items", issn, len(items))

        for item in items:
            doi = normalize_doi(item.get("DOI"))
            titles = item.get("title") or []
            title = clean_text(titles[0] if titles else "", max_chars=400)
            if not title:
                continue
            containers = item.get("container-title") or []
            journal = clean_text(containers[0] if containers else issn, max_chars=160)
            pub_date = _extract_crossref_date(item)
            abstract = clean_text(
                item.get("abstract"), max_chars=abstract_max_chars, strip_abstract_prefix=True
            )
            authors = []
            for a in item.get("author") or []:
                name = " ".join(x for x in (a.get("given"), a.get("family")) if x).strip()
                if name:
                    authors.append(name)
            subjects = dedupe_str_list(item.get("subject") or [])
            pub_types = dedupe_str_list(
                [x for x in (item.get("type"), item.get("subtype")) if x]
            )

            results.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    journal=journal,
                    pub_date=pub_date,
                    abstract=abstract,
                    url=item.get("URL") or (f"https://doi.org/{doi}" if doi else ""),
                    authors=dedupe_str_list(authors, limit=10),
                    paper_keywords=subjects,
                    pub_types=pub_types,
                    sources=["crossref"],
                    cited_by_count=item.get("is-referenced-by-count"),
                )
            )
        time.sleep(0.2)
    return results


def _extract_crossref_date(item: Dict[str, Any]) -> str:
    for key in ("published-online", "published-print", "issued", "created"):
        parts = item.get(key, {}).get("date-parts")
        if parts and parts[0]:
            p = parts[0]
            y = p[0]
            m = p[1] if len(p) > 1 else 1
            d = p[2] if len(p) > 2 else 1
            return f"{y:04d}-{m:02d}-{d:02d}"
    return ""


def fetch_pubmed(
    client: HttpClient,
    start_date: str,
    end_date: str,
    query: str,
    max_results: int,
    ncbi_api_key: Optional[str],
    abstract_max_chars: int,
    exclude_non_research: bool,
    logger: logging.Logger,
) -> List[CandidatePaper]:
    results: List[CandidatePaper] = []
    if not query.strip():
        logger.warning("[pubmed] No query provided; skipping.")
        return results

    effective_query = f"({query}) {PUBMED_EXCLUDE_PT_CLAUSE}" if exclude_non_research else query
    rate_sleep = 0.12 if ncbi_api_key else 0.38
    esearch_params: Dict[str, str] = {
        "db": "pubmed",
        "term": effective_query,
        "datetype": "pdat",
        "mindate": start_date.replace("-", "/"),
        "maxdate": end_date.replace("-", "/"),
        "retmax": str(max_results),
        "retmode": "json",
        "sort": "pub+date",
    }
    if ncbi_api_key:
        esearch_params["api_key"] = ncbi_api_key

    esearch_url = (
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?"
        + urllib.parse.urlencode(esearch_params)
    )
    logger.debug("[pubmed] esearch %s", esearch_url.partition("?")[0])
    search_data = client.get_json(esearch_url)
    pmids = search_data.get("esearchresult", {}).get("idlist", [])
    logger.info("[pubmed] Matched %d PMIDs", len(pmids))
    if not pmids:
        return results

    for idx in range(0, len(pmids), 100):
        batch = pmids[idx : idx + 100]
        time.sleep(rate_sleep)
        efetch_params: Dict[str, str] = {
            "db": "pubmed",
            "id": ",".join(batch),
            "retmode": "xml",
        }
        if ncbi_api_key:
            efetch_params["api_key"] = ncbi_api_key
        efetch_url = (
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?"
            + urllib.parse.urlencode(efetch_params)
        )
        xml_bytes = client.get_bytes(efetch_url)
        root = ET.fromstring(xml_bytes)

        for article in root.findall(".//PubmedArticle"):
            pmid = (article.findtext(".//MedlineCitation/PMID") or "").strip()
            title_node = article.find(".//ArticleTitle")
            title = clean_text(
                "".join(title_node.itertext()) if title_node is not None else "",
                max_chars=400,
            )
            if not title:
                continue
            journal = clean_text(article.findtext(".//Journal/Title") or "", max_chars=160)
            abstract_parts = []
            for node in article.findall(".//Abstract/AbstractText"):
                label = node.attrib.get("Label")
                chunk = "".join(node.itertext()).strip()
                if chunk:
                    abstract_parts.append(f"{label}: {chunk}" if label else chunk)
            abstract = clean_text(
                " ".join(abstract_parts),
                max_chars=abstract_max_chars,
                strip_abstract_prefix=True,
            )

            authors: List[str] = []
            for au in article.findall(".//AuthorList/Author"):
                fore = (au.findtext("ForeName") or "").strip()
                last = (au.findtext("LastName") or "").strip()
                coll = (au.findtext("CollectiveName") or "").strip()
                name = f"{fore} {last}".strip() if (fore or last) else coll
                if name:
                    authors.append(name)

            raw_kw = [
                "".join(k.itertext()) for k in article.findall(".//KeywordList/Keyword")
            ] + [
                "".join(m.itertext())
                for m in article.findall(".//MeshHeadingList/MeshHeading/DescriptorName")
            ]
            pub_types = dedupe_str_list(
                ["".join(pt.itertext()) for pt in article.findall(".//PublicationTypeList/PublicationType")]
            )

            doi = ""
            pmcid = None
            for aid in article.findall(".//PubmedData/ArticleIdList/ArticleId"):
                id_type = aid.attrib.get("IdType")
                if id_type == "doi" and aid.text:
                    doi = normalize_doi(aid.text)
                elif id_type == "pmc" and aid.text:
                    pmcid = aid.text.strip()

            pub_date = _extract_pubmed_date(article)
            oa_xml = (
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
                if pmcid
                else None
            )
            results.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    journal=journal,
                    pub_date=pub_date,
                    abstract=abstract,
                    url=f"https://doi.org/{doi}"
                    if doi
                    else f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    authors=dedupe_str_list(authors, limit=10),
                    paper_keywords=dedupe_str_list(raw_kw),
                    pub_types=pub_types,
                    sources=["pubmed"],
                    pmid=pmid or None,
                    pmcid=pmcid,
                    oa_fulltext_xml_url=oa_xml,
                )
            )
    return results


def _extract_pubmed_date(article: ET.Element) -> str:
    year = article.findtext(".//Journal/JournalIssue/PubDate/Year") or ""
    month = article.findtext(".//Journal/JournalIssue/PubDate/Month") or "01"
    day = article.findtext(".//Journal/JournalIssue/PubDate/Day") or "01"
    if not year.isdigit():
        return ""
    month_map = {
        "jan": "01", "feb": "02", "mar": "03", "apr": "04",
        "may": "05", "jun": "06", "jul": "07", "aug": "08",
        "sep": "09", "oct": "10", "nov": "11", "dec": "12",
    }
    m = month_map.get(month.lower()[:3], month.zfill(2) if month.isdigit() else "01")
    d = day.zfill(2) if day.isdigit() else "01"
    return f"{year}-{m}-{d}"


def fetch_europepmc(
    client: HttpClient,
    start_date: str,
    end_date: str,
    query: str,
    max_results: int,
    abstract_max_chars: int,
    exclude_non_research: bool,
    logger: logging.Logger,
) -> List[CandidatePaper]:
    results: List[CandidatePaper] = []
    date_clause = f"FIRST_PDATE:[{start_date} TO {end_date}]"
    full_query = f"({query}) AND {date_clause}" if query.strip() else date_clause
    if exclude_non_research:
        full_query = f"{full_query} AND {EPMC_EXCLUDE_PT_CLAUSE}"
    params = urllib.parse.urlencode(
        {
            "query": full_query,
            "format": "json",
            "resultType": "core",
            "pageSize": str(min(max_results, 100)),
            "sort_date": "y",
        }
    )
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?{params}"
    logger.debug("[europepmc] GET %s", url)
    data = client.get_json(url)
    items = data.get("resultList", {}).get("result", [])
    logger.info("[europepmc] Returned %d items", len(items))

    for item in items:
        doi = normalize_doi(item.get("doi"))
        title = clean_text(item.get("title"), max_chars=400)
        if not title:
            continue
        pmcid = item.get("pmcid")
        is_oa = str(item.get("isOpenAccess", "")).upper() == "Y"
        oa_xml = (
            f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
            if pmcid and is_oa
            else None
        )
        journal = clean_text(
            item.get("journalInfo", {}).get("journal", {}).get("title")
            or item.get("journalTitle")
            or "",
            max_chars=160,
        )
        authors = [
            a.get("fullName", "")
            for a in (item.get("authorList") or {}).get("author", [])
            if a.get("fullName")
        ]
        kw_list = list((item.get("keywordList") or {}).get("keyword") or [])
        mesh_list = [
            m.get("descriptorName", "")
            for m in (item.get("meshHeadingList") or {}).get("meshHeading", [])
            if m.get("descriptorName")
        ]
        pub_types = dedupe_str_list((item.get("pubTypeList") or {}).get("pubType") or [])
        results.append(
            CandidatePaper(
                doi=doi,
                title=title,
                journal=journal,
                pub_date=item.get("firstPublicationDate") or "",
                abstract=clean_text(
                    item.get("abstractText"),
                    max_chars=abstract_max_chars,
                    strip_abstract_prefix=True,
                ),
                url=f"https://doi.org/{doi}"
                if doi
                else f"https://europepmc.org/article/{item.get('source', 'MED')}/{item.get('id', '')}",
                authors=dedupe_str_list(authors, limit=10),
                paper_keywords=dedupe_str_list(kw_list + mesh_list),
                pub_types=pub_types,
                sources=["europepmc"],
                pmid=item.get("pmid"),
                pmcid=pmcid,
                oa_fulltext_xml_url=oa_xml,
                cited_by_count=item.get("citedByCount"),
            )
        )
    return results


def fetch_biorxiv(
    client: HttpClient,
    start_date: str,
    end_date: str,
    categories: Sequence[str],
    max_results: int,
    abstract_max_chars: int,
    logger: logging.Logger,
) -> List[CandidatePaper]:
    results: List[CandidatePaper] = []
    allowed_cats = {c.strip().lower() for c in categories if c.strip()}
    cursor = 0
    max_pages = max(1, min(5, (max_results + 99) // 100 + 2))

    for _ in range(max_pages):
        url = f"https://api.biorxiv.org/details/biorxiv/{start_date}/{end_date}/{cursor}/json"
        logger.debug("[biorxiv] GET %s", url)
        data = client.get_json(url)
        collection = data.get("collection", [])
        if not collection:
            break

        for item in collection:
            cat = (item.get("category") or "").strip().lower()
            if allowed_cats and cat not in allowed_cats:
                continue
            doi = normalize_doi(item.get("doi"))
            title = clean_text(item.get("title"), max_chars=400)
            if not title:
                continue
            raw_authors = [a.strip() for a in (item.get("authors") or "").split(";") if a.strip()]
            raw_cat = item.get("category") or ""
            raw_type = item.get("type") or ""
            results.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    journal="bioRxiv",
                    pub_date=item.get("date") or "",
                    abstract=clean_text(
                        item.get("abstract"),
                        max_chars=abstract_max_chars,
                        strip_abstract_prefix=True,
                    ),
                    url=f"https://doi.org/{doi}" if doi else "",
                    authors=dedupe_str_list(raw_authors, limit=10),
                    paper_keywords=dedupe_str_list([raw_cat]) if raw_cat else [],
                    pub_types=dedupe_str_list([raw_type]) if raw_type else [],
                    sources=["biorxiv"],
                    category=raw_cat or None,
                )
            )
            if len(results) >= max_results:
                logger.info("[biorxiv] Reached limit of %d items (category-filtered)", len(results))
                return results

        cursor += len(collection)
        if len(collection) < 100:
            break
        time.sleep(0.25)

    logger.info("[biorxiv] Returned %d filtered items", len(results))
    return results


def fetch_openalex(
    client: HttpClient,
    start_date: str,
    end_date: str,
    issns: Sequence[str],
    query: str,
    max_results: int,
    abstract_max_chars: int,
    exclude_non_research: bool,
    logger: logging.Logger,
) -> List[CandidatePaper]:
    results: List[CandidatePaper] = []
    filters = [
        f"from_publication_date:{start_date}",
        f"to_publication_date:{end_date}",
    ]
    if exclude_non_research:
        filters.append("type:article")
    if issns:
        filters.append("primary_location.source.issn:" + "|".join(issns))

    params_dict: Dict[str, str] = {
        "filter": ",".join(filters),
        "per-page": str(min(max_results, 100)),
        "sort": "publication_date:desc",
        "mailto": client.mailto,
    }
    if query.strip():
        params_dict["search"] = query.strip()

    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params_dict)
    logger.debug("[openalex] GET %s", url)
    data = client.get_json(url)
    items = data.get("results", [])
    logger.info("[openalex] Returned %d items", len(items))

    for item in items:
        doi = normalize_doi(item.get("doi"))
        title = clean_text(item.get("title"), max_chars=400)
        if not title:
            continue
        source_info = (item.get("primary_location") or {}).get("source") or {}
        journal = clean_text(source_info.get("display_name") or "", max_chars=160)
        abstract = clean_text(
            reconstruct_openalex_abstract(item.get("abstract_inverted_index")),
            max_chars=abstract_max_chars,
            strip_abstract_prefix=True,
        )
        oa_url = (item.get("open_access") or {}).get("oa_url")
        authors = [
            (a.get("author") or {}).get("display_name", "")
            for a in item.get("authorships") or []
        ]
        kw = [k.get("display_name", "") for k in item.get("keywords") or []]
        if not kw:
            kw = [c.get("display_name", "") for c in (item.get("concepts") or [])[:6]]
        raw_type = item.get("type") or ""
        results.append(
            CandidatePaper(
                doi=doi,
                title=title,
                journal=journal,
                pub_date=item.get("publication_date") or "",
                abstract=abstract,
                url=oa_url or (f"https://doi.org/{doi}" if doi else item.get("id", "")),
                authors=dedupe_str_list(authors, limit=10),
                paper_keywords=dedupe_str_list(kw),
                pub_types=dedupe_str_list([raw_type]) if raw_type else [],
                sources=["openalex"],
                cited_by_count=item.get("cited_by_count"),
            )
        )
    return results


# ---------------------------------------------------------------------------
# Merge, deduplicate, local keyword scoring, and multi-format export
# ---------------------------------------------------------------------------


def merge_and_dedupe(papers: Iterable[CandidatePaper]) -> List[CandidatePaper]:
    merged: Dict[str, CandidatePaper] = {}
    # Resolve missing DOIs only for unambiguous numeric PMIDs in this batch.
    batch = list(papers)
    dois_by_pmid: Dict[str, Set[str]] = {}
    for p in batch:
        pmid = numeric_pmid(p.pmid)
        doi = normalize_doi(p.doi)
        if pmid and doi:
            dois_by_pmid.setdefault(pmid, set()).add(doi)
    for p in batch:
        choices = dois_by_pmid.get(numeric_pmid(p.pmid))
        if not normalize_doi(p.doi) and choices and len(choices) == 1:
            p.doi = next(iter(choices))
        key = p.dedupe_key()
        if key not in merged:
            merged[key] = p
            continue
        existing = merged[key]
        for src in p.sources:
            if src not in existing.sources:
                existing.sources.append(src)
        if len(p.abstract) > len(existing.abstract):
            existing.abstract = p.abstract
        if len(p.authors) > len(existing.authors):
            existing.authors = p.authors
        if p.paper_keywords:
            existing.paper_keywords = dedupe_str_list(existing.paper_keywords + p.paper_keywords)
        if p.pub_types:
            existing.pub_types = dedupe_str_list(existing.pub_types + p.pub_types)
        if not existing.oa_fulltext_xml_url and p.oa_fulltext_xml_url:
            existing.oa_fulltext_xml_url = p.oa_fulltext_xml_url
        if not existing.pmid and p.pmid:
            existing.pmid = p.pmid
        if not existing.pmcid and p.pmcid:
            existing.pmcid = p.pmcid
        if not existing.journal and p.journal:
            existing.journal = p.journal
        if p.cited_by_count is not None and (
            existing.cited_by_count is None or p.cited_by_count > existing.cited_by_count
        ):
            existing.cited_by_count = p.cited_by_count
    return list(merged.values())


def load_seen_keys(seen_db_path: Optional[str]) -> Set[str]:
    if not seen_db_path:
        return set()
    path = Path(seen_db_path)
    if not path.exists():
        return set()
    return {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


def append_seen_keys(seen_db_path: Optional[str], keys: Iterable[str]) -> None:
    if not seen_db_path:
        return
    path = Path(seen_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for k in keys:
            fh.write(f"{k}\n")


def score_and_filter(
    papers: Sequence[CandidatePaper],
    positive_keywords: Sequence[str],
    exclude_keywords: Sequence[str],
    min_score: int,
    top_k: int,
    exclude_non_research: bool = True,
) -> List[CandidatePaper]:
    pos_kw = [k.strip().lower() for k in positive_keywords if k.strip()]
    neg_kw = [k.strip().lower() for k in exclude_keywords if k.strip()]

    kept: List[CandidatePaper] = []
    ingress_filter = (
        sg.IngressSecurityFilter(max_chars=4000, max_per_domain_per_day=500, require_biotech_domain=False, enable_dedup=False)
        if sg is not None else None
    )
    for p in papers:
        if exclude_non_research and is_non_research_paper(p):
            continue
        if ingress_filter is not None:
            sec_res = ingress_filter.process(f"{p.title}\n{p.abstract}", source_url=p.url or "")
            if not sec_res.accepted:
                continue
            p.title, _ = sg.sanitize_text_gate3(sg.extract_visible_text(p.title))
            p.title, _ = sg.strip_llm_control_tokens_gate4(p.title)
            p.abstract, _ = sg.sanitize_text_gate3(sg.extract_visible_text(p.abstract))
            p.abstract, _ = sg.strip_llm_control_tokens_gate4(p.abstract)
        haystack = " ".join(
            [p.title, p.abstract, p.category or "", " ".join(p.paper_keywords)]
        ).lower()
        if any(nk in haystack for nk in neg_kw):
            continue

        matched = [kw for kw in pos_kw if kw in haystack]
        score = len(matched) * 2
        if p.oa_fulltext_xml_url:
            score += 1
        if len(p.sources) > 1:
            score += 1

        if score < min_score:
            continue
        p.matched_keywords = matched
        p.score = score
        kept.append(p)

    kept.sort(key=lambda x: (x.score, x.pub_date, x.cited_by_count or 0), reverse=True)
    return kept[:top_k] if top_k > 0 else kept


def render_markdown_digest(
    papers: Sequence[CandidatePaper],
    start_date: str,
    end_date: str,
    selected_apis: Sequence[str],
) -> str:
    lines: List[str] = [
        f"# Literature Candidate Pool ({start_date} ~ {end_date})",
        "",
        f"> Sources: `{', '.join(selected_apis)}` | Total candidates: **{len(papers)}** | Generated: {dt.datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
    ]
    if not papers:
        lines.append("_No qualifying candidate papers in this window._")
        return "\n".join(lines) + "\n"

    for idx, p in enumerate(papers, start=1):
        doi_part = f"[{p.doi}]({p.url})" if p.doi else f"[Link]({p.url})"
        oa_part = f" | [OA Full-Text XML]({p.oa_fulltext_xml_url})" if p.oa_fulltext_xml_url else ""
        lines.append(f"## {idx}. {p.title}")
        lines.append(
            f"- **Journal / Date**: {p.journal or 'Unknown'} · `{p.pub_date or 'N/A'}` · Score `{p.score}`"
        )
        lines.append(f"- **Authors**: {format_authors(p.authors)}")
        lines.append(
            f"- **Links & Sources**: {doi_part}{oa_part} | Sources: `{', '.join(p.sources)}`"
        )
        if p.paper_keywords:
            lines.append(f"- **Paper Keywords**: `{'`, `'.join(p.paper_keywords)}`")
        if p.matched_keywords:
            lines.append(f"- **Matched Terms**: `{'`, `'.join(p.matched_keywords)}`")
        abstract_text = p.abstract if p.abstract else "_(No abstract provided by upstream API)_"
        lines.append(f"- **Abstract**: {abstract_text}")
        lines.append("")

    return "\n".join(lines)


def write_csv_digest(path: Path, papers: Sequence[CandidatePaper]) -> None:
    fieldnames = [
        "score",
        "pub_date",
        "journal",
        "title",
        "authors",
        "doi",
        "url",
        "paper_keywords",
        "matched_keywords",
        "abstract",
        "oa_fulltext_xml_url",
        "sources",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for p in papers:
            writer.writerow(
                {
                    "score": p.score,
                    "pub_date": p.pub_date,
                    "journal": p.journal,
                    "title": p.title,
                    "authors": format_authors(p.authors),
                    "doi": p.doi,
                    "url": p.url,
                    "paper_keywords": "; ".join(p.paper_keywords),
                    "matched_keywords": "; ".join(p.matched_keywords),
                    "abstract": p.abstract,
                    "oa_fulltext_xml_url": p.oa_fulltext_xml_url or "",
                    "sources": ", ".join(p.sources),
                }
            )


def format_console_preview(p: CandidatePaper, idx: int) -> str:
    kw_str = ", ".join(p.paper_keywords[:6]) if p.paper_keywords else "None"
    hit_str = ", ".join(p.matched_keywords[:6]) if p.matched_keywords else "None"
    abs_snip = (p.abstract[:220] + "...") if len(p.abstract) > 220 else (p.abstract or "(No abstract)")
    return (
        f"\n[{idx}] (score={p.score}) {p.title}\n"
        f"    Journal/Date: {p.journal or 'Unknown'} | {p.pub_date or 'N/A'} | DOI: {p.doi or 'N/A'}\n"
        f"    Authors: {format_authors(p.authors)}\n"
        f"    Paper Keywords: {kw_str} | Matched: {hit_str}\n"
        f"    Abstract: {abs_snip}"
    )


# ---------------------------------------------------------------------------
# CLI argument parsing and main flow
# ---------------------------------------------------------------------------


def parse_date_range(start_str: Optional[str], end_str: Optional[str], days: int) -> Tuple[str, str]:
    today = dt.date.today()
    end_d = dt.date.fromisoformat(end_str) if end_str else today
    if start_str:
        start_d = dt.date.fromisoformat(start_str)
    else:
        start_d = end_d - dt.timedelta(days=max(1, days))
    if start_d > end_d:
        raise ValueError(f"start-date ({start_d}) cannot be later than end-date ({end_d})")
    return start_d.isoformat(), end_d.isoformat()


def load_config(config_path: Optional[str]) -> Tuple[Dict[str, Any], Optional[Path]]:
    """Load standalone JSON config (prefers --config/--profile, otherwise auto-loads harvester_config.json in the same directory)."""
    if config_path:
        path = Path(config_path)
        return json.loads(path.read_text(encoding="utf-8")), path
    default_path = Path(__file__).resolve().parent.parent / "config" / "harvester_config.json"
    if not default_path.exists():
        default_path = Path(__file__).resolve().parent / "harvester_config.json"
    if default_path.exists():
        return json.loads(default_path.read_text(encoding="utf-8")), default_path
    return {}, None


def extract_config_issns(cfg: Dict[str, Any]) -> List[str]:
    if cfg.get("issns"):
        return [str(x).strip() for x in cfg["issns"] if str(x).strip()]
    journals = cfg.get("journals") or []
    return [str(j.get("issn", "")).strip() for j in journals if isinstance(j, dict) and j.get("issn")]


def split_csv(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Lab Weekly Literature Harvester — Scheduled Candidate Collector & Formatter (0 LLM Tokens)"
    )
    parser.add_argument(
        "--apis",
        default=None,
        help=f"Override enabled APIs (comma-separated or all); options: {','.join(SUPPORTED_APIS)}",
    )
    parser.add_argument(
        "--output-format",
        default=None,
        help=f"Override export formats (comma-separated or all); options: {','.join(SUPPORTED_FORMATS)}",
    )
    parser.add_argument("--start-date", help="Start date YYYY-MM-DD (takes precedence over --days)")
    parser.add_argument("--end-date", help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--days", type=int, default=7, help="Lookback days when --start-date is omitted (default: 7)")
    parser.add_argument(
        "--config", "--profile", dest="config",
        help="Path to standalone JSON config (default: config/harvester_config.json)",
    )
    parser.add_argument("--issns", help="Override Crossref/OpenAlex journal ISSN list (comma-separated)")
    parser.add_argument("--query", help="Query string for PubMed / Europe PMC / OpenAlex")
    parser.add_argument("--biorxiv-categories", help="bioRxiv subject category allowlist (comma-separated)")
    parser.add_argument("--keywords", help="Positive keywords for local pre-filtering (comma-separated)")
    parser.add_argument("--exclude-keywords", help="Exclusion keywords for local pre-filtering (comma-separated)")
    parser.add_argument(
        "--include-non-research",
        action="store_true",
        help="Keep Review / Meta-Analysis / Editorial / Erratum articles (excluded by default)",
    )
    parser.add_argument("--min-score", type=int, default=None, help="Minimum keyword score threshold (default: config or 2; 0 disables filtering)")
    parser.add_argument("--max-per-api", type=int, default=None, help="Max records fetched per API (default: config or 50)")
    parser.add_argument("--top-k", type=int, default=None, help="Max candidates in final output (default: config or 30)")
    parser.add_argument(
        "--abstract-max-chars",
        type=int,
        default=None,
        help="Max abstract characters to retain per paper (default: config or 1500; 0 disables truncation)",
    )
    parser.add_argument(
        "--mailto",
        default=os.environ.get("HARVESTER_MAILTO", "lab-digest-harvester@example.org"),
        help="Contact email for Crossref / OpenAlex Polite Pool (no email sent)",
    )
    parser.add_argument(
        "--ncbi-api-key",
        default=os.environ.get("NCBI_API_KEY"),
        help="Optional NCBI PubMed API key (or set NCBI_API_KEY env var)",
    )
    parser.add_argument("--output-dir", default="candidates", help="Output directory for candidate pool (default: candidates)")
    parser.add_argument("--seen-db", default="candidates/seen_keys.txt", help="Path to historical dedup keys file")
    parser.add_argument("--log-file", default="logs/harvester.log", help="Path to rotating log file")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--timeout", type=int, default=None, help="Per-request HTTP timeout in seconds (default: config or 25)")
    parser.add_argument("--retries", type=int, default=None, help="Max HTTP retry attempts (default: config or 3)")
    parser.add_argument("--digest-state-dir", help="Optional read-only ledger directory for pre-ranking deduplication")
    parser.add_argument("--publish-latest", action="store_true", help="Write current batch pointers for Actions, always including JSONL")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run mode: do not write output files or seen_keys DB")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    logger = setup_logger(args.log_file, args.log_level)

    t0 = time.monotonic()
    try:
        cfg, cfg_path = load_config(args.config)
        start_date, end_date = parse_date_range(args.start_date, args.end_date, args.days)
    except Exception as exc:
        logger.error("Failed to initialize arguments or config file: %s", exc)
        return 2

    apis_cfg = cfg.get("apis") or {}
    filt_cfg = cfg.get("filtering") or {}

    if args.apis is not None:
        raw_apis = args.apis.strip().lower()
        selected_apis = list(SUPPORTED_APIS) if raw_apis == "all" else split_csv(raw_apis)
    else:
        selected_apis = [a.lower() for a in (apis_cfg.get("enabled") or ["crossref", "europepmc", "biorxiv"])]
    invalid_apis = [a for a in selected_apis if a not in SUPPORTED_APIS]
    if invalid_apis or not selected_apis:
        logger.error("Unsupported APIs: %s (supported: %s)", invalid_apis, ", ".join(SUPPORTED_APIS))
        return 2

    if args.output_format is not None:
        raw_fmts = args.output_format.strip().lower()
        selected_formats = list(SUPPORTED_FORMATS) if raw_fmts == "all" else split_csv(raw_fmts)
    else:
        selected_formats = [f.lower() for f in (filt_cfg.get("output_formats") or ["jsonl", "md"])]
    if args.publish_latest and "jsonl" not in selected_formats:
        selected_formats.append("jsonl")
    invalid_fmts = [f for f in selected_formats if f not in SUPPORTED_FORMATS]
    if invalid_fmts or not selected_formats:
        logger.error("Unsupported output formats: %s (supported: %s)", invalid_fmts, ", ".join(SUPPORTED_FORMATS))
        return 2

    issns = split_csv(args.issns) or extract_config_issns(cfg) or list(DEFAULT_ISSNS)
    default_q = "(cloning OR nuclease OR ligase OR CRISPR OR recombinase OR RNA modification)"
    pubmed_query = args.query if args.query is not None else (apis_cfg.get("pubmed_query") or cfg.get("query") or default_q)
    epmc_query = args.query if args.query is not None else (apis_cfg.get("europepmc_query") or cfg.get("query") or default_q)
    openalex_query = args.query if args.query is not None else (apis_cfg.get("openalex_query") or cfg.get("query") or default_q)
    biorxiv_cats = (
        split_csv(args.biorxiv_categories)
        or apis_cfg.get("biorxiv_categories")
        or cfg.get("biorxiv_categories")
        or list(DEFAULT_BIORXIV_CATEGORIES)
    )
    pos_keywords = (
        split_csv(args.keywords)
        or filt_cfg.get("positive_keywords")
        or cfg.get("keywords")
        or list(DEFAULT_POSITIVE_KEYWORDS)
    )
    neg_keywords = (
        split_csv(args.exclude_keywords)
        or filt_cfg.get("exclude_keywords")
        or cfg.get("exclude_keywords")
        or list(DEFAULT_EXCLUDE_KEYWORDS)
    )
    exclude_non_research = False if args.include_non_research else bool(apis_cfg.get("exclude_non_research", True))

    def _resolve_int(cli_val, cfg_val, fallback):
        if cli_val is not None:
            return int(cli_val)
        if cfg_val is not None:
            return int(cfg_val)
        return int(fallback)

    max_per_api = _resolve_int(args.max_per_api, apis_cfg.get("max_per_api"), 50)
    timeout_sec = _resolve_int(args.timeout, apis_cfg.get("timeout_sec"), 25)
    retries = _resolve_int(args.retries, apis_cfg.get("retries"), 3)
    min_score = _resolve_int(args.min_score, filt_cfg.get("min_score"), 2)
    top_k = _resolve_int(args.top_k, filt_cfg.get("top_k"), 30)
    abstract_max_chars = _resolve_int(args.abstract_max_chars, filt_cfg.get("abstract_max_chars"), 1500)

    if cfg_path:
        logger.info("Loaded config file: %s (journals=%d)", cfg_path.name, len(issns))

    logger.info(
        "Starting harvest | dates=%s..%s | APIs=%s | formats=%s | exclude_non_research=%s | max_per_api=%d | top_k=%d | min_score=%d | dry_run=%s",
        start_date,
        end_date,
        ",".join(selected_apis),
        ",".join(selected_formats),
        exclude_non_research,
        max_per_api,
        top_k,
        min_score,
        args.dry_run,
    )

    client = HttpClient(
        mailto=args.mailto,
        timeout=timeout_sec,
        retries=retries,
        logger=logger,
    )

    all_papers: List[CandidatePaper] = []
    api_stats: Dict[str, Any] = {}

    for api_name in selected_apis:
        try:
            if api_name == "crossref":
                batch = fetch_crossref(
                    client,
                    start_date,
                    end_date,
                    issns,
                    max_per_api,
                    abstract_max_chars,
                    exclude_non_research,
                    logger,
                )
            elif api_name == "pubmed":
                batch = fetch_pubmed(
                    client,
                    start_date,
                    end_date,
                    pubmed_query,
                    max_per_api,
                    args.ncbi_api_key,
                    abstract_max_chars,
                    exclude_non_research,
                    logger,
                )
            elif api_name == "europepmc":
                batch = fetch_europepmc(
                    client,
                    start_date,
                    end_date,
                    epmc_query,
                    max_per_api,
                    abstract_max_chars,
                    exclude_non_research,
                    logger,
                )
            elif api_name == "biorxiv":
                batch = fetch_biorxiv(
                    client,
                    start_date,
                    end_date,
                    biorxiv_cats,
                    max_per_api,
                    abstract_max_chars,
                    logger,
                )
            elif api_name == "openalex":
                batch = fetch_openalex(
                    client,
                    start_date,
                    end_date,
                    issns,
                    openalex_query,
                    max_per_api,
                    abstract_max_chars,
                    exclude_non_research,
                    logger,
                )
            else:
                batch = []
            api_stats[api_name] = {"status": "ok", "count": len(batch)}
            all_papers.extend(batch)
        except Exception as exc:
            api_stats[api_name] = {"status": "error", "error": str(exc)}
            logger.exception("[%s] Harvest failed (isolated; continuing other sources): %s", api_name, exc)

    succeeded_apis = [a for a, st in api_stats.items() if st.get("status") == "ok"]
    failed_apis = [a for a, st in api_stats.items() if st.get("status") != "ok"]
    if selected_apis and not succeeded_apis:
        logger.error("ALL enabled APIs failed (%s); aborting without overwriting outputs.", ", ".join(failed_apis))
        return 1
    if failed_apis:
        logger.warning("Partial harvest failure — failed APIs: %s (succeeded: %s)", ", ".join(failed_apis), ", ".join(succeeded_apis))

    # Retain only identifier links, including for already seen articles.
    links = sorted({(normalize_doi(p.doi), numeric_pmid(p.pmid)) for p in all_papers
                    if normalize_doi(p.doi) and numeric_pmid(p.pmid)})
    merged = merge_and_dedupe(all_papers)
    seen_keys = load_seen_keys(args.seen_db)
    unseen = [p for p in merged if p.dedupe_key() not in seen_keys]
    if args.digest_state_dir:
        root = Path(args.digest_state_dir)
        pending, reviewed, quarantined = [
            read_ledger(root / name) for name in
            ("pending_queue.json", "reviewed_papers.json", "quarantined_papers.json")
        ]
        ids = [dict(doi=p.doi, pmid=p.pmid, title=p.title) for p in unseen]
        reconcile_batch(ids, pending, reviewed, quarantined,
                        (dict(doi=d, pmid=i) for d, i in links))
        # Remaining queue is processed by the digest even when no new papers pass.
        unseen = [p for p, rec in zip(unseen, ids) if "_paper_key" not in rec]
    final_candidates = score_and_filter(
        unseen,
        positive_keywords=pos_keywords,
        exclude_keywords=neg_keywords,
        min_score=min_score,
        top_k=top_k,
        exclude_non_research=exclude_non_research,
    )

    elapsed = time.monotonic() - t0
    logger.info(
        "Harvest stats | raw=%d | deduped=%d | after_seen=%d | exported=%d | elapsed=%.2fs",
        len(all_papers),
        len(merged),
        len(unseen),
        len(final_candidates),
        elapsed,
    )

    if args.dry_run:
        logger.info("[dry-run] Skipping file writes. Preview of top 5 items:")
        for idx, item in enumerate(final_candidates[:5], start=1):
            logger.info("%s", format_console_preview(item, idx))
        return 0

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{start_date.replace('-', '')}_{end_date.replace('-', '')}"
    written_files: Dict[str, str] = {}

    if "jsonl" in selected_formats:
        jsonl_file = out_dir / f"candidates_{stamp}.jsonl"
        with jsonl_file.open("w", encoding="utf-8") as fh:
            for idx, item in enumerate(final_candidates, start=1):
                rec = asdict(item)
                rec["candidate_id"] = f"cand_{idx:03d}"
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        written_files["jsonl"] = str(jsonl_file)

    if "md" in selected_formats:
        md_file = out_dir / f"candidates_{stamp}.md"
        md_file.write_text(
            render_markdown_digest(final_candidates, start_date, end_date, selected_apis),
            encoding="utf-8",
        )
        written_files["md"] = str(md_file)

    if "csv" in selected_formats:
        csv_file = out_dir / f"candidates_{stamp}.csv"
        write_csv_digest(csv_file, final_candidates)
        written_files["csv"] = str(csv_file)

    append_seen_keys(args.seen_db, [item.dedupe_key() for item in final_candidates])

    meta_file = out_dir / f"run_summary_{stamp}.json"
    summary = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "date_range": {"start": start_date, "end": end_date},
        "selected_apis": selected_apis,
        "output_formats": selected_formats,
        "exclude_non_research": exclude_non_research,
        "api_stats": api_stats,
        "failed_apis": failed_apis,
        "partial_failure": bool(failed_apis),
        "counts": {
            "raw": len(all_papers),
            "deduped": len(merged),
            "unseen": len(unseen),
            "output": len(final_candidates),
        },
        "output_files": written_files,
        "elapsed_sec": round(elapsed, 2),
    }
    meta_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.publish_latest:
        write_json(out_dir / "latest_links.json", [{"doi": d, "pmid": p} for d, p in links])
        write_json(out_dir / "latest_summary.json", summary)
        if final_candidates:
            for fmt, file in written_files.items():
                (out_dir / f"latest.{fmt}").write_bytes(Path(file).read_bytes())
            for fmt in {"md", "csv"} - set(written_files):
                (out_dir / f"latest.{fmt}").unlink(missing_ok=True)
        elif not (out_dir / "latest.jsonl").exists():
            # First successful empty run: downstream can exit without model calls.
            (out_dir / "latest.jsonl").touch()
    logger.info("Export complete | files=%s | summary=%s", written_files, meta_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())