"""Adapter for pinned openags/paper-search-mcp with unconditional Sci-Hub kill switch + Crossref/PubMed/OpenAlex verification."""

from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import re
import urllib.parse
import uuid
from xml.etree import ElementTree as StdET
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as SafeET
import httpx

from ..acquisition.report_importer import RawCandidateReference
from ..domain.enums import IntegrityFlag, MetadataVerificationStatus
from ..domain.models import PaperRecord
from ..storage.database import MedLitWorkspace, normalize_doi, normalize_title_key
from ..storage.user_config import UserConfig


class SciHubForbiddenError(PermissionError):
    """Raised immediately if any code path attempts to invoke Sci-Hub."""


def _forbidden_scihub_trap(*_args: Any, **_kwargs: Any) -> Any:
    raise SciHubForbiddenError(
        "Sci-Hub (download_scihub / SciHubFetcher) is unconditionally prohibited by MedLit policy."
    )


def install_scihub_kill_switch() -> None:
    """Poisons SciHubFetcher and server.download_scihub in paper_search_mcp at import time."""
    from paper_search_mcp import server as ps_server
    from paper_search_mcp.academic_platforms import sci_hub as ps_scihub

    ps_scihub.SciHubFetcher.__init__ = _forbidden_scihub_trap  # type: ignore[method-assign]
    ps_scihub.SciHubFetcher.download_pdf = _forbidden_scihub_trap  # type: ignore[method-assign]

    if hasattr(ps_server, "sci_hub_fetcher"):
        ps_server.sci_hub_fetcher = None
    if hasattr(ps_server, "download_scihub"):
        tool_obj = getattr(ps_server, "download_scihub")
        if hasattr(tool_obj, "fn"):
            tool_obj.fn = _forbidden_scihub_trap
        setattr(ps_server, "download_scihub", _forbidden_scihub_trap)


# Install kill switch immediately upon module import
install_scihub_kill_switch()


def _paper_obj_to_candidate(p_obj: Any, source_override: str = "") -> RawCandidateReference:
    d = p_obj.to_dict() if hasattr(p_obj, "to_dict") else {}
    raw_authors = getattr(p_obj, "authors", None) or d.get("authors") or []
    if isinstance(raw_authors, str):
        authors = [a.strip() for a in raw_authors.split(";") if a.strip()]
    else:
        authors = [str(a).strip() for a in raw_authors if str(a).strip()]

    pub_date = str(getattr(p_obj, "published_date", "") or d.get("published_date") or "")
    m_yr = re.search(r"\b(19\d\d|20\d\d)\b", pub_date)
    year_val = int(m_yr.group(1)) if m_yr else None

    src = source_override or str(getattr(p_obj, "source", "") or d.get("source") or "paper_search_mcp")
    raw_id = str(getattr(p_obj, "paper_id", "") or d.get("paper_id") or "").strip()
    raw_doi = normalize_doi(str(getattr(p_obj, "doi", "") or d.get("doi") or ""))
    url = str(getattr(p_obj, "url", "") or d.get("url") or "")
    pdf_url = str(getattr(p_obj, "pdf_url", "") or d.get("pdf_url") or "")
    extra = getattr(p_obj, "extra", None) or {}
    if not isinstance(extra, dict):
        extra = {}

    pmid: str | None = None
    pmcid: str | None = None
    if src == "pubmed" and raw_id.isdigit():
        pmid = raw_id
    elif str(extra.get("pmid", "")).isdigit():
        pmid = str(extra["pmid"])
    if raw_id.upper().startswith("PMC") and raw_id[3:].isdigit():
        pmcid = raw_id.upper()
    elif str(extra.get("pmcid", "")).upper().startswith("PMC"):
        pmcid = str(extra["pmcid"]).upper()

    journal = str(extra.get("journal") or extra.get("venue") or extra.get("container_title") or "")
    return RawCandidateReference(
        title=str(getattr(p_obj, "title", "") or d.get("title") or "").strip(),
        authors=authors,
        year=year_val,
        journal=journal,
        abstract=str(getattr(p_obj, "abstract", "") or d.get("abstract") or "").strip(),
        doi=raw_doi,
        pmid=pmid,
        pmcid=pmcid,
        url=pdf_url or url,
        provider_id=f"mcp_{src}",
        source_name=src,
    )


def search_via_paper_search_mcp(
    query: str,
    *,
    sources: list[str] | None = None,
    max_results_per_source: int = 25,
    config: UserConfig | None = None,
    errors_out: dict[str, str] | None = None,
) -> dict[str, list[RawCandidateReference]]:
    """Executes multi-source academic search using pinned paper-search-mcp searchers in Python."""
    install_scihub_kill_switch()
    cfg = config or UserConfig.load()
    cfg.apply_to_environ_for_subsystems()

    from paper_search_mcp.academic_platforms.crossref import CrossRefSearcher
    from paper_search_mcp.academic_platforms.europepmc import EuropePMCSearcher
    from paper_search_mcp.academic_platforms.openalex import OpenAlexSearcher
    from paper_search_mcp.academic_platforms.pubmed import PubMedSearcher
    from paper_search_mcp.academic_platforms.semantic import SemanticSearcher

    target_sources = sources or ["pubmed", "europepmc", "openalex", "crossref", "semantic"]
    searcher_map: dict[str, Any] = {
        "pubmed": PubMedSearcher,
        "europepmc": EuropePMCSearcher,
        "openalex": OpenAlexSearcher,
        "crossref": CrossRefSearcher,
        "semantic": SemanticSearcher,
    }

    output: dict[str, list[RawCandidateReference]] = {}
    for src in target_sources:
        cls = searcher_map.get(src.lower())
        if cls is None:
            continue
        try:
            searcher = cls()
            papers = searcher.search(query, max_results=max_results_per_source)
            output[src] = [_paper_obj_to_candidate(p, source_override=src) for p in (papers or [])]
            if not output[src] and src.lower() == "openalex" and not cfg.openalex_api_key and errors_out is not None:
                errors_out[src] = "0 results (OpenAlex may require free OPENALEX_API_KEY to avoid HTTP 429)."
        except Exception as exc:
            output[src] = []
            if errors_out is not None:
                errors_out[src] = f"{type(exc).__name__}: {exc}"
    return output


def search_pubmed_eutilities_structured(
    boolean_query: str,
    *,
    max_results: int = 200,
    relevance: bool = False,
    config: UserConfig | None = None,
) -> list[RawCandidateReference]:
    """High-recall structured NCBI PubMed ESearch + EFetch XML supporting full MeSH/tiab Boolean queries."""
    cfg = config or UserConfig.load()
    params: dict[str, Any] = {
        "db": "pubmed",
        "term": boolean_query,
        "retmax": max_results,
        "retmode": "json",
    }
    if relevance:
        params["sort"] = "relevance"
    if cfg.ncbi_api_key:
        params["api_key"] = cfg.ncbi_api_key
    if cfg.unpaywall_email:
        params["email"] = cfg.unpaywall_email

    results: list[RawCandidateReference] = []
    with httpx.Client(timeout=25.0, headers={"User-Agent": "MedLit/0.1"}) as client:
        es_resp = client.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", params=params
        )
        es_resp.raise_for_status()
        pmids: list[str] = es_resp.json().get("esearchresult", {}).get("idlist", [])
        if not pmids:
            return results

        for start in range(0, len(pmids), 100):
            batch = pmids[start : start + 100]
            ef_params: dict[str, Any] = {
                "db": "pubmed",
                "id": ",".join(batch),
                "retmode": "xml",
            }
            if cfg.ncbi_api_key:
                ef_params["api_key"] = cfg.ncbi_api_key
            ef_resp = client.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi", params=ef_params
            )
            ef_resp.raise_for_status()
            root = SafeET.fromstring(ef_resp.content)
            for article_node in root.findall(".//PubmedArticle"):
                results.append(_parse_pubmed_xml_article(article_node))
    return results


def _parse_pubmed_xml_article(node: StdET.Element) -> RawCandidateReference:
    pmid = (node.findtext(".//MedlineCitation/PMID") or "").strip() or None
    title_el = node.find(".//ArticleTitle")
    title = "".join(title_el.itertext()).strip() if title_el is not None else ""
    abs_parts: list[str] = []
    for ab_el in node.findall(".//Abstract/AbstractText"):
        label = ab_el.attrib.get("Label", "")
        txt = "".join(ab_el.itertext()).strip()
        if txt:
            abs_parts.append(f"{label}: {txt}" if label else txt)
    abstract = "\n".join(abs_parts)

    authors: list[str] = []
    for au in node.findall(".//AuthorList/Author"):
        last = (au.findtext("LastName") or "").strip()
        fore = (au.findtext("ForeName") or au.findtext("Initials") or "").strip()
        if last:
            authors.append(f"{last}, {fore}" if fore else last)

    journal = (
        node.findtext(".//Journal/Title")
        or node.findtext(".//MedlineJournalInfo/MedlineTA")
        or ""
    ).strip()
    year_txt = (
        node.findtext(".//Journal/JournalIssue/PubDate/Year")
        or node.findtext(".//Journal/JournalIssue/PubDate/MedlineDate")
        or ""
    )
    m_yr = re.search(r"\b(19\d\d|20\d\d)\b", year_txt)
    year_val = int(m_yr.group(1)) if m_yr else None

    doi: str | None = None
    pmcid: str | None = None
    pii: str | None = None
    for aid in node.findall(".//PubmedData/ArticleIdList/ArticleId"):
        id_type = aid.attrib.get("IdType", "").lower()
        val = (aid.text or "").strip()
        if id_type == "doi" and val:
            doi = normalize_doi(val)
        elif id_type == "pmc" and val:
            pmcid = val.upper() if val.upper().startswith("PMC") else f"PMC{val}"
        elif id_type == "pii" and val:
            pii = val

    pub_types = [
        (pt.text or "").strip()
        for pt in node.findall(".//PublicationTypeList/PublicationType")
        if (pt.text or "").strip()
    ]
    has_retraction_element = (
        node.find(".//CommentsCorrectionsList/CommentsCorrections[@RefType='RetractionIn']")
        is not None
    )
    is_retracted = has_retraction_element or any(
        "retracted publication" in pt.lower() for pt in pub_types
    )

    return RawCandidateReference(
        title=title,
        authors=authors,
        year=year_val,
        journal=journal,
        abstract=abstract,
        doi=doi,
        pmid=pmid,
        pmcid=pmcid,
        pii=pii,
        volume=node.findtext(".//JournalIssue/Volume") or "",
        issue=node.findtext(".//JournalIssue/Issue") or "",
        pages=node.findtext(".//Pagination/MedlinePgn") or "",
        url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
        publication_types=pub_types,
        is_retracted_hint=is_retracted,
        provider_id="pubmed_eutils",
        source_name="pubmed",
    )


def safe_download_with_fallback(
    *,
    source: str,
    paper_id: str,
    doi: str = "",
    title: str = "",
    save_dir: Path,
    **illegal_kwargs: Any,
) -> str:
    """Invokes paper-search-mcp download_with_fallback with Sci-Hub permanently disabled and poisoned."""
    install_scihub_kill_switch()
    if illegal_kwargs.get("use_scihub"):
        raise SciHubForbiddenError("Passing use_scihub=True is forbidden.")

    from paper_search_mcp import server as ps_server

    dl_fn = (
        ps_server.download_with_fallback.fn
        if hasattr(ps_server.download_with_fallback, "fn")
        else ps_server.download_with_fallback
    )
    coro = dl_fn(
        source=source,
        paper_id=paper_id,
        doi=doi,
        title=title,
        save_path=str(save_dir),
        use_scihub=False,
        scihub_base_url="",
    )
    return asyncio.run(coro)


# ----------------------------------------------------------------------
# Crossref `updated-by` Retraction/Correction Inspection & Metadata Verification
# ----------------------------------------------------------------------


def inspect_crossref_work_payload(work: dict[str, Any]) -> dict[str, Any]:
    """
    Parses a Crossref /works/{doi} 'message' payload.
    CRITICAL: Checks `updated-by` on the original paper for retractions/corrections/EoC,
    AND `update-to` if the record itself is a notice, plus `relation.is-retracted-by`.
    """
    flags: list[IntegrityFlag] = []
    updates: list[dict[str, Any]] = []

    for upd in work.get("updated-by") or []:
        u_type = str(upd.get("type") or upd.get("updated-type") or "").lower()
        u_doi = normalize_doi(str(upd.get("DOI") or ""))
        updates.append({"direction": "updated-by", "type": u_type, "doi": u_doi or ""})
        if "retract" in u_type:
            if IntegrityFlag.RETRACTED not in flags:
                flags.append(IntegrityFlag.RETRACTED)
        elif "concern" in u_type:
            if IntegrityFlag.EXPRESSION_OF_CONCERN not in flags:
                flags.append(IntegrityFlag.EXPRESSION_OF_CONCERN)
        elif any(k in u_type for k in ("correct", "errat", "corrigend")):
            if IntegrityFlag.HAS_CORRECTION not in flags:
                flags.append(IntegrityFlag.HAS_CORRECTION)

    relation = work.get("relation") or {}
    if isinstance(relation, dict) and relation.get("is-retracted-by"):
        if IntegrityFlag.RETRACTED not in flags:
            flags.append(IntegrityFlag.RETRACTED)
        for item in relation["is-retracted-by"]:
            if isinstance(item, dict):
                updates.append(
                    {
                        "direction": "relation:is-retracted-by",
                        "type": "retraction",
                        "doi": normalize_doi(str(item.get("id") or "")) or "",
                    }
                )

    for uto in work.get("update-to") or []:
        u_type = str(uto.get("type") or uto.get("updated-type") or "").lower()
        u_doi = normalize_doi(str(uto.get("DOI") or ""))
        updates.append({"direction": "update-to", "type": u_type, "target_doi": u_doi or ""})

    import html as html_mod

    titles = work.get("title") or []
    raw_title = html_mod.unescape(str(titles[0]).strip()) if titles else ""
    # Strip inline XML/HTML markup (e.g. <sup>18</sup>F) returned by Crossref titles
    title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", raw_title)).strip()
    containers = work.get("container-title") or []
    journal = str(containers[0]).strip() if containers else ""
    year_val: int | None = None
    for date_key in ("published-print", "published-online", "published", "issued"):
        parts = (work.get(date_key) or {}).get("date-parts") or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            year_val = parts[0][0]
            break

    authors: list[str] = []
    for au in work.get("author") or []:
        fam = str(au.get("family") or "").strip()
        giv = str(au.get("given") or "").strip()
        if fam:
            authors.append(f"{fam}, {giv}" if giv else fam)

    return {
        "doi": normalize_doi(str(work.get("DOI") or "")),
        "title": title,
        "journal": journal,
        "volume": str(work.get("volume") or ""),
        "issue": str(work.get("issue") or ""),
        "pages": str(work.get("page") or ""),
        "article_number": str(work.get("article-number") or ""),
        "year": year_val,
        "authors": authors,
        "integrity_flags": flags,
        "updates": updates,
    }


def verify_and_enrich_workspace_papers(
    ws: MedLitWorkspace,
    *,
    config: UserConfig | None = None,
    max_checks: int = 150,
    progress=None,
) -> dict[str, int]:
    """
    Verifies DOI/PMID/Title against Crossref (`updated-by`), PubMed, and OpenAlex (`OPENALEX_API_KEY`).
    Detects retractions, metadata drift, and ghost citations.
    """
    from ..domain.enums import ScreeningDecision

    cfg = config or UserConfig.load()
    papers = ws.list_papers()
    # Prioritize retained / P1-P2 papers first
    papers.sort(
        key=lambda p: (
            1 if p.screening_decision == ScreeningDecision.EXCLUDED else 0,
            p.effective_priority.value,
        )
    )
    checked = 0
    verified = 0
    retracted_found = 0
    drifted = 0
    openalex_breaker = {"tripped": False}

    headers = {"User-Agent": f"MedLit/0.1 (mailto:{cfg.unpaywall_email or 'medlit@localhost'})"}
    with httpx.Client(timeout=12.0, headers=headers) as client:
        for paper in papers[:max_checks]:
            if progress:
                progress(checked, min(len(papers), max_checks))
            # Never overwrite local papers pending human confirmation
            if paper.metadata_verification_status in {
                MetadataVerificationStatus.PENDING_HUMAN_CONFIRMATION,
                MetadataVerificationStatus.MANUALLY_VERIFIED_LOCAL,
            }:
                continue

            checked += 1
            updated = False

            # 1. Crossref DOI check + updated-by retraction check
            if paper.doi:
                url = f"https://api.crossref.org/works/{urllib.parse.quote(paper.doi, safe='')}"
                params = {"mailto": cfg.unpaywall_email} if cfg.unpaywall_email else {}
                try:
                    resp = client.get(url, params=params)
                    if resp.status_code == 200:
                        info = inspect_crossref_work_payload(resp.json().get("message", {}))
                        updated = _apply_crossref_verification(paper, info)
                        if paper.metadata_verification_status == MetadataVerificationStatus.VERIFIED_ACADEMIC:
                            verified += 1
                        elif paper.metadata_verification_status == MetadataVerificationStatus.METADATA_DRIFT:
                            drifted += 1
                        if IntegrityFlag.RETRACTED in paper.integrity_flags:
                            retracted_found += 1
                    elif resp.status_code == 404 and not paper.pmid:
                        paper.metadata_verification_status = MetadataVerificationStatus.UNVERIFIED_GHOST
                        updated = True
                except httpx.HTTPError:
                    pass

            # 2. OpenAlex fallback for PII, missing DOI, or Open Access URL & is_retracted
            if not openalex_breaker["tripped"] and (
                not paper.doi
                or not paper.open_access_url
                or paper.metadata_verification_status == MetadataVerificationStatus.UNVERIFIED_GHOST
            ):
                oa_changed = _enrich_from_openalex(client, paper, cfg, breaker=openalex_breaker)
                updated = updated or oa_changed
                if oa_changed and IntegrityFlag.RETRACTED in paper.integrity_flags:
                    retracted_found += 1

            if updated:
                with ws.conn:
                    ws._upsert_paper_no_export(paper)

    ws.export_revision("verify_and_enrich_metadata")
    return {
        "checked": checked,
        "verified": verified,
        "metadata_drift": drifted,
        "retracted_detected": retracted_found,
        "openalex_rate_limited": openalex_breaker["tripped"],
    }


def _apply_crossref_verification(paper: PaperRecord, info: dict[str, Any]) -> bool:
    cr_title = info.get("title") or ""
    cr_year = info.get("year")
    if cr_title and paper.title and not paper.title.startswith(("10.", "http")):
        sim = SequenceMatcher(
            None, normalize_title_key(paper.title), normalize_title_key(cr_title)
        ).ratio()
        if sim < 0.55:
            paper.metadata_verification_status = MetadataVerificationStatus.METADATA_DRIFT
            paper.notes = (
                f"{paper.notes} [Cảnh báo lệch tiêu đề DOI Crossref: '{cr_title}']"
            ).strip()
        elif paper.year and cr_year and abs(paper.year - cr_year) > 1:
            paper.metadata_verification_status = MetadataVerificationStatus.METADATA_DRIFT
            paper.notes = (
                f"{paper.notes} [Cảnh báo lệch năm xuất bản: báo cáo ghi {paper.year}, Crossref ghi {cr_year}]"
            ).strip()
        else:
            paper.metadata_verification_status = MetadataVerificationStatus.VERIFIED_ACADEMIC
            paper.title = cr_title
    else:
        if cr_title:
            paper.title = cr_title
        paper.metadata_verification_status = MetadataVerificationStatus.VERIFIED_ACADEMIC

    if cr_year and not paper.year:
        paper.year = cr_year
    if paper.metadata_verification_status == MetadataVerificationStatus.VERIFIED_ACADEMIC:
        for field in ("volume", "issue", "pages", "article_number"):
            if info.get(field):
                setattr(paper, field, info[field])
    if info.get("journal") and not paper.journal:
        paper.journal = info["journal"]
    if info.get("authors") and not paper.authors:
        paper.authors = info["authors"]

    for flg in info.get("integrity_flags") or []:
        if flg not in paper.integrity_flags:
            paper.integrity_flags = [
                f for f in paper.integrity_flags if f != IntegrityFlag.CLEAN
            ] + [flg]
    if info.get("updates"):
        paper.retraction_or_update_details = info["updates"]
    return True


def _enrich_from_openalex(
    client: httpx.Client,
    paper: PaperRecord,
    cfg: UserConfig,
    breaker: dict[str, bool] | None = None,
) -> bool:
    params: dict[str, Any] = {}
    if cfg.openalex_api_key:
        params["api_key"] = cfg.openalex_api_key
    if cfg.unpaywall_email:
        params["mailto"] = cfg.unpaywall_email

    try:
        work: dict[str, Any] | None = None
        r: httpx.Response | None = None
        if paper.doi:
            r = client.get(
                f"https://api.openalex.org/works/https://doi.org/{paper.doi}",
                params=params,
            )
            if r.status_code == 200:
                work = r.json()
        elif paper.pmid:
            r = client.get(
                f"https://api.openalex.org/works/pmid:{paper.pmid}",
                params=params,
            )
            if r.status_code == 200:
                work = r.json()
        elif len(paper.title) >= 20:
            q_params = {**params, "search": paper.title, "per-page": 3}
            r = client.get("https://api.openalex.org/works", params=q_params)
            if r.status_code == 200:
                candidates = r.json().get("results") or []
                for cand in candidates:
                    c_title = str(cand.get("title") or "")
                    sim = SequenceMatcher(
                        None, normalize_title_key(paper.title), normalize_title_key(c_title)
                    ).ratio()
                    if sim >= 0.90:
                        work = cand
                        break
                    elif sim >= 0.78 and paper.metadata_verification_status == MetadataVerificationStatus.UNVERIFIED_GHOST:
                        paper.metadata_verification_status = MetadataVerificationStatus.PROBABLE_MATCH

        if r is not None and r.status_code in {401, 403, 429} and breaker is not None:
            breaker["tripped"] = True
            return False

        if not work:
            return False

        paper.openalex_id = str(work.get("id") or "")
        ids = work.get("ids") or {}
        if not paper.doi and ids.get("doi"):
            paper.doi = normalize_doi(str(ids["doi"]))
            if paper.doi:
                paper.publisher_url = f"https://doi.org/{paper.doi}"
        if not paper.pmid and ids.get("pmid"):
            m_pm = re.search(r"(\d{6,9})", str(ids["pmid"]))
            if m_pm:
                paper.pmid = m_pm.group(1)
                paper.pubmed_url = f"https://pubmed.ncbi.nlm.nih.gov/{paper.pmid}/"
        if not paper.pmcid and ids.get("pmcid"):
            m_pmc = re.search(r"(PMC\d+)", str(ids["pmcid"]), flags=re.IGNORECASE)
            if m_pmc:
                paper.pmcid = m_pmc.group(1).upper()
                paper.pmc_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{paper.pmcid}/"

        oa = work.get("open_access") or {}
        if oa.get("oa_url") and not paper.open_access_url:
            paper.open_access_url = str(oa["oa_url"])
        if work.get("is_retracted") and IntegrityFlag.RETRACTED not in paper.integrity_flags:
            paper.integrity_flags = [
                f for f in paper.integrity_flags if f != IntegrityFlag.CLEAN
            ] + [IntegrityFlag.RETRACTED]
        if paper.metadata_verification_status == MetadataVerificationStatus.UNVERIFIED_GHOST:
            paper.metadata_verification_status = MetadataVerificationStatus.VERIFIED_ACADEMIC
        return True
    except httpx.HTTPError:
        return False
