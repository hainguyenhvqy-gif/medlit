"""Universal Importer for Deep Research reports (.md, .docx, .pdf, .html, .txt) and Bibliographic files (.ris, .bib, .nbib)."""

from __future__ import annotations

import ipaddress
import re
import urllib.parse
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from bs4 import BeautifulSoup
from defusedxml import ElementTree as SafeET
import pymupdf as fitz
import httpx

from ..domain.models import DiscoveryClaim
from ..storage.database import normalize_doi
from ..storage.vault import sha256_bytes


@dataclass
class RawCandidateReference:
    title: str = ""
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    journal: str = ""
    abstract: str = ""
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    pii: str | None = None
    url: str = ""
    publication_types: list[str] = field(default_factory=list)
    is_retracted_hint: bool = False
    raw_citation_text: str = ""
    provider_id: str = "report_import"
    source_name: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    article_number: str = ""


@dataclass
class ReportImportResult:
    report_id: str
    source_tool: str
    filename: str
    fmt: str
    sha256: str
    candidates: list[RawCandidateReference]
    discovery_claims: list[DiscoveryClaim]


DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", re.IGNORECASE)
PMID_TEXT_PATTERN = re.compile(r"\bPMID\s*[:#]?\s*(\d{6,9})\b", re.IGNORECASE)
PMCID_PATTERN = re.compile(r"\b(PMC\d{5,9})\b", re.IGNORECASE)
PUBMED_URL_PATTERN = re.compile(
    r"(?:pubmed\.ncbi\.nlm\.nih\.gov|ncbi\.nlm\.nih\.gov/pubmed)/(\d{6,9})\b", re.IGNORECASE
)
PMC_URL_PATTERN = re.compile(
    r"(?:pmc\.ncbi\.nlm\.nih\.gov/articles|ncbi\.nlm\.nih\.gov/pmc/articles)/(PMC\d{5,9})\b",
    re.IGNORECASE,
)
PII_URL_PATTERN = re.compile(
    r"sciencedirect\.com/science/article/(?:abs/|pii/)*(S[0-9X]{16,17})\b", re.IGNORECASE
)
PUBLISHER_DOI_URL_PATTERN = re.compile(
    r"(?:doi\.org|link\.springer\.com/(?:article|chapter)|onlinelibrary\.wiley\.com/doi(?:/full|/abs|/pdf|/epdf)?|ascopubs\.org/doi(?:/full|/abs)?|ahajournals\.org/doi)/(10\.\d{4,9}/[^\s?#\"'<>]+)",
    re.IGNORECASE,
)
TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
}


def clean_url(url: str) -> str:
    url = url.strip().rstrip(".,;)>]")
    if not url.startswith(("http://", "https://")):
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        # Unwrap Google ?q= or ?url= redirect wrapper without network if possible
        if parsed.netloc.endswith("google.com") and parsed.path == "/url":
            qs = urllib.parse.parse_qs(parsed.query)
            inner = qs.get("q", qs.get("url", [""]))[0]
            if inner.startswith(("http://", "https://")):
                return clean_url(inner)
        query_pairs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in TRACKING_PARAMS
        ]
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query_pairs), "")
        )
    except Exception:
        return url


def _is_safe_public_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    low = hostname.lower()
    if low in {"localhost", "127.0.0.1", "::1"} or low.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(low)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
    except ValueError:
        return True


def unwrap_redirect_url(url: str, resolve_network_redirects: bool = False) -> str:
    cleaned = clean_url(url)
    if not cleaned:
        return ""
    if not resolve_network_redirects:
        return cleaned
    if "grounding-api-redirect" not in cleaned and "bit.ly" not in cleaned:
        return cleaned
    parsed = urllib.parse.urlsplit(cleaned)
    if not _is_safe_public_host(parsed.hostname):
        return cleaned
    try:
        with httpx.Client(timeout=5.0, follow_redirects=True, max_redirects=3) as client:
            resp = client.head(cleaned)
            final_url = str(resp.url)
            if _is_safe_public_host(urllib.parse.urlsplit(final_url).hostname):
                return clean_url(final_url)
    except Exception:
        pass
    return cleaned


def extract_identifiers_from_string_and_url(
    text: str, url: str = ""
) -> tuple[str | None, str | None, str | None, str | None]:
    """Returns (doi, pmid, pmcid, pii)."""
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    pii: str | None = None

    combined = f"{text} {url}"
    if url:
        m_doi_url = PUBLISHER_DOI_URL_PATTERN.search(urllib.parse.unquote(url))
        if m_doi_url:
            doi = normalize_doi(m_doi_url.group(1))
        m_pm_url = PUBMED_URL_PATTERN.search(url)
        if m_pm_url:
            pmid = m_pm_url.group(1)
        m_pmc_url = PMC_URL_PATTERN.search(url)
        if m_pmc_url:
            pmcid = m_pmc_url.group(1).upper()
        m_pii_url = PII_URL_PATTERN.search(url)
        if m_pii_url:
            pii = m_pii_url.group(1).upper()

    if not doi:
        m_doi = DOI_PATTERN.search(urllib.parse.unquote(combined))
        if m_doi:
            doi = normalize_doi(m_doi.group(1))
    if not pmid:
        m_pmid = PMID_TEXT_PATTERN.search(combined)
        if m_pmid:
            pmid = m_pmid.group(1)
    if not pmcid:
        m_pmc = PMCID_PATTERN.search(combined)
        if m_pmc:
            pmcid = m_pmc.group(1).upper()
    return doi, pmid, pmcid, pii


# ----------------------------------------------------------------------
# Document format extractors (.docx XML hyperlinks, .pdf annotations, .html, .md/.txt)
# ----------------------------------------------------------------------


def _extract_docx_text_and_links(data: bytes) -> tuple[str, list[tuple[str, str]]]:
    """Extracts full text and [(anchor_text, target_url)] from DOCX OOXML including hidden w:hyperlink targets."""
    W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

    rels_map: dict[str, str] = {}
    paragraphs: list[str] = []
    links: list[tuple[str, str]] = []

    with zipfile.ZipFile(io_bytes(data)) as zf:
        if "word/_rels/document.xml.rels" in zf.namelist():
            rels_xml = zf.read("word/_rels/document.xml.rels")
            rels_root = SafeET.fromstring(rels_xml)
            for rel in rels_root:
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "")
                if rid and target.startswith(("http://", "https://")):
                    rels_map[rid] = target

        if "word/document.xml" in zf.namelist():
            doc_xml = zf.read("word/document.xml")
            doc_root = SafeET.fromstring(doc_xml)
            for p_elem in doc_root.iter(f"{W_NS}p"):
                p_texts = [t.text for t in p_elem.iter(f"{W_NS}t") if t.text]
                p_line = "".join(p_texts).strip()
                if p_line:
                    paragraphs.append(p_line)
                for h_elem in p_elem.iter(f"{W_NS}hyperlink"):
                    rid = h_elem.attrib.get(f"{R_NS}id", "")
                    target_url = rels_map.get(rid, "")
                    anchor_txt = "".join(
                        t.text for t in h_elem.iter(f"{W_NS}t") if t.text
                    ).strip()
                    if target_url:
                        context_title = anchor_txt if len(anchor_txt) > 12 else p_line
                        links.append((context_title, target_url))
    return "\n".join(paragraphs), links


def io_bytes(data: bytes):
    import io

    return io.BytesIO(data)


def _extract_pdf_report_text_and_links(data: bytes) -> tuple[str, list[tuple[str, str]]]:
    """Extracts text and PDF URI link annotations using PyMuPDF."""
    pages_text: list[str] = []
    links: list[tuple[str, str]] = []
    with fitz.open(stream=data, filetype="pdf") as doc:
        for page in doc:
            page_txt = page.get_text("text") or ""
            pages_text.append(page_txt)
            for lnk in page.get_links():
                uri = lnk.get("uri")
                if uri and str(uri).startswith(("http://", "https://")):
                    rect = lnk.get("from")
                    anchor = ""
                    if rect is not None:
                        expanded = fitz.Rect(
                            max(0, rect.x0 - 120),
                            max(0, rect.y0 - 6),
                            rect.x1 + 220,
                            rect.y1 + 6,
                        )
                        anchor = (page.get_text("text", clip=expanded) or "").strip()
                        anchor = re.sub(r"\s+", " ", anchor)
                    links.append((anchor, str(uri)))
    return "\n".join(pages_text), links


def _extract_html_text_and_links(data: bytes) -> tuple[str, list[tuple[str, str]]]:
    html_str = data.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html_str, "lxml")
    links: list[tuple[str, str]] = []
    for a_tag in soup.find_all("a", href=True):
        href = str(a_tag["href"]).strip()
        if href.startswith(("http://", "https://")):
            anchor = a_tag.get_text(" ", strip=True)
            parent_text = a_tag.parent.get_text(" ", strip=True) if a_tag.parent else anchor
            label = anchor if len(anchor) > 15 else parent_text
            links.append((label, href))
    return soup.get_text("\n", strip=True), links


def _parse_markdown_table_references(
    text: str, provider_id: str, source_name: str
) -> list[RawCandidateReference]:
    """Parses structured Markdown reference tables (e.g. from MedLit Prompt Pack)."""
    results: list[RawCandidateReference] = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("|")]
    if len(lines) < 3:
        return results

    header_idx = -1
    headers: list[str] = []
    for idx, ln in enumerate(lines):
        cols = [c.strip().lower() for c in ln.strip("|").split("|")]
        if any("title" in c or "tiêu đề" in c for c in cols) and (
            any("doi" in c or "pmid" in c or "year" in c or "năm" in c for c in cols)
        ):
            header_idx = idx
            headers = cols
            break

    if header_idx < 0:
        return results

    def find_col(*names: str) -> int:
        for i, h in enumerate(headers):
            if any(n in h for n in names):
                return i
        return -1

    c_title = find_col("title", "tiêu đề")
    c_author = find_col("author", "tác giả")
    c_year = find_col("year", "năm")
    c_journal = find_col("journal", "tạp chí")
    c_doi = find_col("doi")
    c_pmid = find_col("pmid")
    c_url = find_col("url", "link")

    for ln in lines[header_idx + 1 :]:
        if re.fullmatch(r"[\s|:-]+", ln):
            continue
        cells = [c.strip() for c in ln.strip("|").split("|")]
        if c_title < 0 or c_title >= len(cells):
            continue
        raw_title = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cells[c_title]).strip()
        if not raw_title or len(raw_title) < 6:
            continue

        raw_url = cells[c_url] if 0 <= c_url < len(cells) else ""
        md_link = re.search(r"\((https?://[^)\s]+)\)", ln)
        if md_link and not raw_url.startswith("http"):
            raw_url = md_link.group(1)
        raw_url = clean_url(raw_url)

        raw_doi_cell = cells[c_doi] if 0 <= c_doi < len(cells) else ""
        raw_pmid_cell = cells[c_pmid] if 0 <= c_pmid < len(cells) else ""
        doi, pmid, pmcid, pii = extract_identifiers_from_string_and_url(
            f"{raw_doi_cell} PMID:{raw_pmid_cell} {ln}", raw_url
        )
        if raw_pmid_cell.isdigit() and 6 <= len(raw_pmid_cell) <= 9:
            pmid = raw_pmid_cell

        year_val: int | None = None
        if 0 <= c_year < len(cells):
            m_yr = re.search(r"\b(19\d\d|20\d\d)\b", cells[c_year])
            if m_yr:
                year_val = int(m_yr.group(1))

        author_val = cells[c_author] if 0 <= c_author < len(cells) else ""
        journal_val = cells[c_journal] if 0 <= c_journal < len(cells) else ""

        results.append(
            RawCandidateReference(
                title=raw_title,
                authors=[author_val] if author_val and author_val.upper() != "UNKNOWN" else [],
                year=year_val,
                journal=journal_val if journal_val.upper() != "UNKNOWN" else "",
                doi=doi,
                pmid=pmid,
                pmcid=pmcid,
                pii=pii,
                url=raw_url,
                raw_citation_text=ln,
                provider_id=provider_id,
                source_name=source_name,
            )
        )
    return results


def _extract_prose_references_and_links(
    text: str,
    explicit_links: list[tuple[str, str]],
    provider_id: str,
    source_name: str,
    resolve_redirects: bool = False,
) -> list[RawCandidateReference]:
    candidates: list[RawCandidateReference] = []
    seen_keys: set[str] = set()

    def register(cand: RawCandidateReference) -> None:
        key = (
            cand.doi
            or (f"pmid:{cand.pmid}" if cand.pmid else "")
            or (f"pmcid:{cand.pmcid}" if cand.pmcid else "")
            or (f"pii:{cand.pii}" if cand.pii else "")
            or (f"url:{cand.url}" if cand.url else "")
            or cand.title.lower().strip()
        )
        if not key or key in seen_keys:
            return
        seen_keys.add(key)
        candidates.append(cand)

    # 1. Structured Markdown tables first
    for item in _parse_markdown_table_references(text, provider_id, source_name):
        register(item)

    # 2. Markdown inline links [anchor](url)
    all_links = list(explicit_links)
    for m_md in re.finditer(r"\[([^\]]{1,260})\]\((https?://[^)\s]+)\)", text):
        all_links.append((m_md.group(1).strip(), m_md.group(2).strip()))

    for anchor, raw_href in all_links:
        url = unwrap_redirect_url(raw_href, resolve_network_redirects=resolve_redirects)
        doi, pmid, pmcid, pii = extract_identifiers_from_string_and_url(anchor, url)
        # Skip generic non-scholarly navigation URLs unless they look like bibliography items
        is_scholarly_url = bool(doi or pmid or pmcid or pii) or any(
            dom in url.lower()
            for dom in (
                "pubmed",
                "ncbi.nlm.nih.gov",
                "doi.org",
                "springer.com",
                "sciencedirect.com",
                "wiley.com",
                "nature.com",
                "jamanetwork.com",
                "nejm.org",
                "thelancet.com",
                "bmj.com",
                "snmjournals.org",
                "ejnmmi",
                "esmo.org",
                "nccn.org",
                "asco",
                "radiology",
                "europepmc.org",
                "openalex.org",
                "semanticscholar.org",
                "arxiv.org",
                "medrxiv.org",
                "biorxiv.org",
            )
        )
        if not is_scholarly_url:
            continue
        clean_anchor = re.sub(r"\s+", " ", anchor).strip()
        m_yr = re.search(r"\b(19\d\d|20\d\d)\b", clean_anchor)
        register(
            RawCandidateReference(
                title=clean_anchor if len(clean_anchor) >= 12 else "",
                year=int(m_yr.group(1)) if m_yr else None,
                doi=doi,
                pmid=pmid,
                pmcid=pmcid,
                pii=pii,
                url=url,
                raw_citation_text=f"{clean_anchor} ({url})",
                provider_id=provider_id,
                source_name=source_name,
            )
        )

    # 3. Line-by-line numbered bibliography & standalone DOIs/PMIDs/PMCIDs
    in_ref_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(
            r"^(?:#{1,4}\s*)?(?:references|bibliography|tài liệu tham khảo|nguồn trích dẫn)\b",
            line,
            flags=re.IGNORECASE,
        ):
            in_ref_section = True
            continue

        m_url = re.search(r"(https?://\S+)", line)
        line_url = clean_url(m_url.group(1)) if m_url else ""
        doi, pmid, pmcid, pii = extract_identifiers_from_string_and_url(line, line_url)
        is_numbered_bib = in_ref_section and bool(
            re.match(r"^(?:\[\d+\]|\d+[.)]|[-*•])\s+\S+", line)
        )

        if not (doi or pmid or pmcid or pii or is_numbered_bib):
            continue

        cleaned_entry = re.sub(r"^(?:\[\d+\]|\d+[.)]|[-*•])\s+", "", line)
        cleaned_entry = re.sub(r"https?://\S+", "", cleaned_entry).strip(" .,;-")
        m_yr = re.search(r"\b(19\d\d|20\d\d)\b", cleaned_entry)
        year_val = int(m_yr.group(1)) if m_yr else None

        # Heuristic title extraction from Vancouver / APA reference string
        guessed_title = cleaned_entry
        parts = [p.strip() for p in re.split(r"\.\s+", cleaned_entry) if len(p.strip()) > 3]
        if len(parts) >= 2:
            # Usually Authors. Title. Journal... or Authors (Year). Title. Journal...
            guessed_title = max(parts[:3], key=len)
        guessed_title = re.sub(r"\b(?:doi|pmid)\s*:.*$", "", guessed_title, flags=re.IGNORECASE).strip(
            " .;"
        )

        register(
            RawCandidateReference(
                title=guessed_title[:400] if len(guessed_title) >= 10 else "",
                year=year_val,
                doi=doi,
                pmid=pmid,
                pmcid=pmcid,
                pii=pii,
                url=line_url,
                raw_citation_text=line[:600],
                provider_id=provider_id,
                source_name=source_name,
            )
        )
    return candidates


def _extract_discovery_claims(report_id: str, text: str) -> list[DiscoveryClaim]:
    """Extracts initial key claims & gap hypotheses from a Deep Research report for Pass 2 Evidence Gap Delta."""
    claims: list[DiscoveryClaim] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if re.match(
            r"^(?:#{1,4}\s*)?(?:references|bibliography|tài liệu tham khảo|bảng nguồn)",
            line,
            flags=re.IGNORECASE,
        ):
            break
        is_bullet = bool(re.match(r"^(?:[-*•]|\d+\.)\s+", line))
        clean = re.sub(r"^(?:[-*•]|\d+\.)\s+", "", line).strip()
        if not is_bullet or len(clean) < 35 or len(clean) > 500:
            continue
        if clean.startswith("|"):
            continue
        category = (
            "gap_hypothesis"
            if re.search(
                r"\b(?:gap|novel|future|khoảng trống|hướng mới|chưa rõ|mâu thuẫn|tranh cãi)\b",
                clean,
                flags=re.IGNORECASE,
            )
            else "finding"
        )
        claims.append(
            DiscoveryClaim(
                claim_id=f"dcl_{uuid.uuid4().hex[:10]}",
                report_id=report_id,
                claim_text=clean,
                category=category,
            )
        )
        if len(claims) >= 40:
            break
    return claims


def import_research_report(
    file_path: Path,
    *,
    source_tool: str = "ai_deep_research",
    resolve_redirects: bool = False,
) -> ReportImportResult:
    """Imports a Deep Research report (.md, .docx, .pdf, .html, .txt)."""
    data = file_path.read_bytes()
    digest = sha256_bytes(data)
    report_id = f"rpt_{digest[:12]}"
    ext = file_path.suffix.lower()

    if ext == ".docx":
        text, links = _extract_docx_text_and_links(data)
        fmt = "docx"
    elif ext == ".pdf":
        text, links = _extract_pdf_report_text_and_links(data)
        fmt = "pdf"
    elif ext in {".html", ".htm"}:
        text, links = _extract_html_text_and_links(data)
        fmt = "html"
    else:
        text = data.decode("utf-8", errors="replace")
        links = []
        fmt = ext.lstrip(".") or "txt"

    provider_id = (
        f"{source_tool}_report" if not source_tool.endswith("_report") else source_tool
    )
    candidates = _extract_prose_references_and_links(
        text,
        links,
        provider_id=provider_id,
        source_name=file_path.name,
        resolve_redirects=resolve_redirects,
    )
    claims = _extract_discovery_claims(report_id, text)
    return ReportImportResult(
        report_id=report_id,
        source_tool=source_tool,
        filename=file_path.name,
        fmt=fmt,
        sha256=digest,
        candidates=candidates,
        discovery_claims=claims,
    )


# ----------------------------------------------------------------------
# Bibliographic file importers (.ris, .nbib, .bib) — Embase / Scopus / PubMed
# ----------------------------------------------------------------------


def parse_ris_bytes(data: bytes, source_name: str = "import.ris") -> list[RawCandidateReference]:
    text = data.decode("utf-8-sig", errors="replace")
    records: list[RawCandidateReference] = []
    current: dict[str, list[str]] = {}

    def flush() -> None:
        if not current:
            return
        title = " ".join(
            current.get("TI") or current.get("T1") or current.get("CT") or []
        ).strip()
        if not title:
            current.clear()
            return
        authors = current.get("AU", []) + current.get("A1", [])
        journal = " ".join(
            current.get("JO") or current.get("JF") or current.get("T2") or current.get("JA") or []
        ).strip()
        abstract = " ".join(current.get("AB") or current.get("N2") or []).strip()
        raw_yr = " ".join(current.get("PY") or current.get("Y1") or current.get("DA") or [])
        m_yr = re.search(r"\b(19\d\d|20\d\d)\b", raw_yr)
        year_val = int(m_yr.group(1)) if m_yr else None
        raw_do = " ".join(current.get("DO") or [])
        raw_ur = (current.get("UR") or current.get("L1") or [""])[0]
        raw_an = " ".join(current.get("AN") or current.get("C2") or current.get("M1") or [])
        doi, pmid, pmcid, pii = extract_identifiers_from_string_and_url(
            f"{raw_do} {raw_an} {abstract}", clean_url(raw_ur)
        )
        if not pmid and raw_an.strip().isdigit() and 6 <= len(raw_an.strip()) <= 9:
            pmid = raw_an.strip()
        records.append(
            RawCandidateReference(
                title=title,
                authors=[a.strip() for a in authors if a.strip()],
                year=year_val,
                journal=journal,
                abstract=abstract,
                doi=doi,
                pmid=pmid,
                pmcid=pmcid,
                pii=pii,
                url=clean_url(raw_ur),
                volume=" ".join(current.get("VL", [])),
                issue=" ".join(current.get("IS", [])),
                pages="-".join(s for s in (" ".join(current.get("SP", [])), " ".join(current.get("EP", []))) if s),
                article_number=" ".join(current.get("C7", [])),
                provider_id="ris_import",
                source_name=source_name,
            )
        )
        current.clear()

    last_tag = ""
    for raw_line in text.splitlines():
        m = re.match(r"^([A-Z0-9]{2})\s*-\s?(.*)$", raw_line)
        if m:
            tag, val = m.group(1), m.group(2).strip()
            if tag == "ER":
                flush()
                last_tag = ""
            else:
                current.setdefault(tag, []).append(val)
                last_tag = tag
        elif last_tag and raw_line.strip():
            current[last_tag][-1] += " " + raw_line.strip()
    flush()
    return records


def parse_nbib_bytes(data: bytes, source_name: str = "pubmed.nbib") -> list[RawCandidateReference]:
    """Parses NCBI PubMed / MEDLINE (.nbib) format."""
    text = data.decode("utf-8-sig", errors="replace")
    records: list[RawCandidateReference] = []
    current: dict[str, list[str]] = {}

    def flush() -> None:
        if not current:
            return
        title = " ".join(current.get("TI", [])).strip()
        pmid_val = (current.get("PMID") or [""])[0].strip() or None
        if not title and not pmid_val:
            current.clear()
            return
        authors = current.get("FAU") or current.get("AU") or []
        journal = " ".join(current.get("JT") or current.get("TA") or []).strip()
        abstract = " ".join(current.get("AB", [])).strip()
        dp = " ".join(current.get("DP", []))
        m_yr = re.search(r"\b(19\d\d|20\d\d)\b", dp)
        year_val = int(m_yr.group(1)) if m_yr else None
        pmcid_val = (current.get("PMC") or [""])[0].strip().upper() or None
        doi_val: str | None = None
        pii_val: str | None = None
        for id_line in current.get("LID", []) + current.get("AID", []):
            if "[doi]" in id_line.lower():
                doi_val = normalize_doi(re.sub(r"\[doi\]", "", id_line, flags=re.IGNORECASE))
            elif "[pii]" in id_line.lower():
                pii_val = re.sub(r"\[pii\]", "", id_line, flags=re.IGNORECASE).strip()
        pub_types = [pt.strip() for pt in current.get("PT", []) if pt.strip()]
        is_retracted = any("retracted publication" in pt.lower() for pt in pub_types)

        records.append(
            RawCandidateReference(
                title=title,
                authors=[a.strip() for a in authors if a.strip()],
                year=year_val,
                journal=journal,
                abstract=abstract,
                doi=doi_val,
                pmid=pmid_val,
                pmcid=pmcid_val,
                pii=pii_val,
                url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid_val}/" if pmid_val else "",
                publication_types=pub_types,
                is_retracted_hint=is_retracted,
                provider_id="nbib_import",
                source_name=source_name,
            )
        )
        current.clear()

    last_tag = ""
    for raw_line in text.splitlines():
        if not raw_line.strip():
            flush()
            last_tag = ""
            continue
        m = re.match(r"^([A-Z]{2,4})\s*-\s(.*)$", raw_line)
        if m:
            tag, val = m.group(1).strip(), m.group(2).strip()
            if tag == "PMID" and current:
                flush()
            current.setdefault(tag, []).append(val)
            last_tag = tag
        elif raw_line.startswith("      ") and last_tag:
            current[last_tag][-1] += " " + raw_line.strip()
    flush()
    return records


def parse_bibtex_bytes(data: bytes, source_name: str = "refs.bib") -> list[RawCandidateReference]:
    text = data.decode("utf-8-sig", errors="replace")
    records: list[RawCandidateReference] = []
    for entry_match in re.finditer(r"@\w+\s*\{\s*[^,]+,([\s\S]*?)\n\}", text + "\n}"):
        body = entry_match.group(1)
        fields: dict[str, str] = {}
        for f_match in re.finditer(
            r"(\w+)\s*=\s*(?:\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}|\"([^\"]*)\"|(\d+))",
            body,
        ):
            key = f_match.group(1).lower()
            val = f_match.group(2) or f_match.group(3) or f_match.group(4) or ""
            fields[key] = re.sub(r"\s+", " ", val.replace("{", "").replace("}", "")).strip()
        title = fields.get("title", "")
        if not title:
            continue
        authors = [
            a.strip() for a in re.split(r"\s+and\s+", fields.get("author", "")) if a.strip()
        ]
        m_yr = re.search(r"\b(19\d\d|20\d\d)\b", fields.get("year", ""))
        doi, pmid, pmcid, pii = extract_identifiers_from_string_and_url(
            f"{fields.get('doi', '')} PMID:{fields.get('pmid', '')} {fields.get('pmcid', '')}",
            clean_url(fields.get("url", "")),
        )
        if fields.get("pmid", "").isdigit():
            pmid = fields["pmid"]
        records.append(
            RawCandidateReference(
                title=title,
                authors=authors,
                year=int(m_yr.group(1)) if m_yr else None,
                journal=fields.get("journal") or fields.get("booktitle") or "",
                volume=fields.get("volume", ""), issue=fields.get("number", ""),
                pages=fields.get("pages", "").replace("--", "-"), article_number=fields.get("eid", ""),
                abstract=fields.get("abstract", ""),
                doi=doi,
                pmid=pmid,
                pmcid=pmcid,
                pii=pii,
                url=clean_url(fields.get("url", "")),
                provider_id="bibtex_import",
                source_name=source_name,
            )
        )
    return records


def import_bibliographic_file(file_path: Path) -> list[RawCandidateReference]:
    data = file_path.read_bytes()
    ext = file_path.suffix.lower()
    if ext == ".ris":
        return parse_ris_bytes(data, source_name=file_path.name)
    if ext in {".nbib", ".medline"}:
        return parse_nbib_bytes(data, source_name=file_path.name)
    if ext == ".bib":
        return parse_bibtex_bytes(data, source_name=file_path.name)
    raise ValueError(f"Unsupported bibliographic file extension: {ext}")
