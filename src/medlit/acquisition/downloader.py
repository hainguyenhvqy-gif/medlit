"""Legal Open-Access PDF + JATS XML downloader with Zotero Copy-Bridge rescue (Sci-Hub strictly prohibited)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import urllib.parse
import uuid

import httpx

from ..domain.enums import (
    AssetRole,
    DiscoveryState,
    DownloadStatus,
    EvidenceAccessLevel,
    P1MissingResolution,
    ScreeningDecision,
)
from ..domain.models import DocumentAsset, PaperRecord
from ..integrations.paper_search_adapter import (
    install_scihub_kill_switch,
    safe_download_with_fallback,
)
from ..integrations.zotero_bridge import ZoteroLocalBridge
from ..storage.database import MedLitWorkspace
from ..storage.user_config import UserConfig
from .pdf_validator import inspect_jats_xml_tables, validate_pdf_bytes_for_paper


def fetch_legal_fulltexts_for_workspace(
    ws: MedLitWorkspace,
    *,
    config: UserConfig | None = None,
    max_papers: int = 100,
    deep_mcp_fallback: bool = False,
    progress=None,
    skip_pdf_if_xml: bool = False,
) -> dict[str, int]:
    """
    Attempts lawful full-text retrieval (Zotero copy-bridge -> PMC/EuropePMC JATS XML -> EuropePMC/Unpaywall/OA PDF).
    Transitions workspace to AWAITING_FULLTEXT_SCREENING_CONSENT (if L4 obtained and consent unset)
    or AWAITING_USER_REVIEW.
    """
    install_scihub_kill_switch()
    cfg = config or UserConfig.load()
    cfg.apply_to_environ_for_subsystems()

    ws.transition_discovery_state(DiscoveryState.DOWNLOADING, action_note="start_downloading")

    zotero = ZoteroLocalBridge(cfg.zotero_data_dir)
    zotero_index = zotero.build_local_pdf_index() if zotero.is_available() else []

    papers = [
        p
        for p in ws.list_papers()
        if p.screening_decision != ScreeningDecision.EXCLUDED
        and p.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
    ]
    # Prioritize P1 -> P2 -> P3 -> P4
    papers.sort(key=lambda p: p.effective_priority.value)

    rescued_zotero = 0
    downloaded_jats = 0
    downloaded_pdf = 0
    still_missing = 0

    headers = {
        "User-Agent": f"MedLit/0.1 (+https://github.com; mailto:{cfg.unpaywall_email or 'medlit@localhost'})"
    }
    with httpx.Client(timeout=15.0, follow_redirects=True, headers=headers) as client:
        for index, paper in enumerate(papers[:max_papers]):
            if progress:
                progress(index, min(len(papers), max_papers))
            obtained_l4 = False

            # 1. Try Zotero local copy-bridge rescue first
            if zotero_index:
                z_match = ZoteroLocalBridge.match_paper(
                    zotero_index, doi=paper.doi, pmid=paper.pmid, title=paper.title
                )
                if z_match and z_match.pdf_path.is_file():
                    pdf_bytes = z_match.pdf_path.read_bytes()
                    rep = validate_pdf_bytes_for_paper(pdf_bytes, target_paper=paper)
                    if rep.is_fulltext_l4 and not rep.low_confidence_warning:
                        _store_validated_pdf(
                            ws,
                            paper,
                            pdf_bytes,
                            rep,
                            status=DownloadStatus.RESCUED_FROM_ZOTERO,
                            origin=f"zotero:{z_match.item_key}",
                        )
                        rescued_zotero += 1
                        obtained_l4 = True

            # 2. Resolve PMCID + direct OA PDF URLs via Europe PMC core metadata
            epmc_pdf_urls: list[str] = []
            if (not paper.pmcid or not paper.open_access_url) and (paper.pmid or paper.doi):
                epmc_pdf_urls = _try_resolve_pmcid_via_europepmc(client, paper)

            if paper.pmcid:
                jats_ok = _try_fetch_europepmc_jats_xml(client, ws, paper)
                if jats_ok:
                    downloaded_jats += 1
                    obtained_l4 = True

            # 3. Try legal Open-Access PDF channels if primary PDF not yet stored
            has_primary_pdf = any(
                a.asset_role == AssetRole.PRIMARY_FULLTEXT_PDF for a in ws.list_assets(paper.paper_id)
            )
            if not has_primary_pdf and not (skip_pdf_if_xml and obtained_l4):
                pdf_ok = _try_fetch_legal_oa_pdf(
                    client,
                    ws,
                    paper,
                    cfg,
                    extra_pdf_urls=epmc_pdf_urls,
                    deep_mcp_fallback=deep_mcp_fallback,
                )
                if pdf_ok:
                    downloaded_pdf += 1
                    obtained_l4 = True

            if not obtained_l4:
                still_missing += 1
                if paper.download_status == DownloadStatus.NOT_ATTEMPTED:
                    paper.download_status = DownloadStatus.PAYWALLED
                if not paper.missing_reason:
                    paper.missing_reason = (
                        "Chưa có bản Open Access hợp pháp trên PMC/Europe PMC/Unpaywall (cần bổ sung PDF từ thư viện hoặc nhà xuất bản)."
                    )
                with ws.conn:
                    ws._upsert_paper_no_export(paper)

    # Determine next mandatory pause gate:
    # Check if any L4 paper has not yet completed FULLTEXT screening
    all_papers = ws.list_papers()
    needs_ft_screening = any(
        p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        and p.screening_decision != ScreeningDecision.EXCLUDED
        and (p.screening_stage.value != "FULLTEXT" or p.screening_decision == ScreeningDecision.PENDING)
        for p in all_papers
    )
    consent = ws.get_meta("ai_fulltext_screening_consent", "")
    if needs_ft_screening and consent == "":
        ws.transition_discovery_state(
            DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT,
            action_note="await_fulltext_screening_consent",
        )
    else:
        ws.transition_discovery_state(
            DiscoveryState.AWAITING_USER_REVIEW,
            action_note="finish_downloading_await_review",
        )

    return {
        "attempted": min(len(papers), max_papers),
        "rescued_from_zotero": rescued_zotero,
        "downloaded_jats_xml": downloaded_jats,
        "downloaded_oa_pdf": downloaded_pdf,
        "still_missing_fulltext": still_missing,
    }


def _try_resolve_pmcid_via_europepmc(client: httpx.Client, paper: PaperRecord) -> list[str]:
    q = f"EXT_ID:{paper.pmid} AND SRC:MED" if paper.pmid else f'DOI:"{paper.doi}"'
    pdf_urls: list[str] = []
    try:
        r = client.get(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            params={"query": q, "format": "json", "resultType": "core", "pageSize": 1},
        )
        if r.status_code == 200:
            items = r.json().get("resultList", {}).get("result", [])
            if items:
                hit = items[0]
                if hit.get("pmcid"):
                    paper.pmcid = str(hit["pmcid"]).upper()
                    paper.pmc_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{paper.pmcid}/"
                ft_list = (hit.get("fullTextUrlList") or {}).get("fullTextUrl") or []
                for entry in ft_list:
                    avail = str(entry.get("availabilityCode") or "").upper()
                    style = str(entry.get("documentStyle") or "").lower()
                    u = str(entry.get("url") or "").strip()
                    if u and avail in {"OA", "F"}:
                        if style == "pdf":
                            pdf_urls.append(u)
                        if not paper.open_access_url:
                            paper.open_access_url = u
    except httpx.HTTPError:
        pass
    return pdf_urls


def _try_fetch_europepmc_jats_xml(
    client: httpx.Client, ws: MedLitWorkspace, paper: PaperRecord
) -> bool:
    if not paper.pmcid:
        return False
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{paper.pmcid}/fullTextXML"
    try:
        resp = client.get(url)
        if resp.status_code != 200 or len(resp.content) < 1000:
            with ws.conn:
                ws.record_download_attempt_no_export(
                    paper.paper_id, "europepmc_jats_xml", url, "not_available", f"HTTP {resp.status_code}"
                )
            return False
        is_valid, tbl_status, _diag = inspect_jats_xml_tables(resp.content)
        if not is_valid:
            return False

        digest, rel_path, size = ws.vault.store_bytes(resp.content, suffix=".jats.xml")
        asset = DocumentAsset(
            asset_id=f"ast_{uuid.uuid4().hex[:10]}",
            paper_id=paper.paper_id,
            asset_role=AssetRole.JATS_FULLTEXT_XML,
            relative_path=rel_path,
            sha256=digest,
            mime_type="application/xml",
            byte_size=size,
            doi_matched=True,
            title_matched=True,
            match_confidence=1.0,
            table_structure_status=tbl_status,
            source_origin=url,
        )
        paper.evidence_access_level = EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        if paper.download_status in {DownloadStatus.NOT_ATTEMPTED, DownloadStatus.PAYWALLED}:
            paper.download_status = DownloadStatus.DOWNLOADED_OA
        paper.missing_reason = ""
        if paper.p1_missing_resolution == P1MissingResolution.UNRESOLVED:
            paper.p1_missing_resolution = P1MissingResolution.FULLTEXT_OBTAINED

        with ws.conn:
            ws.add_asset_no_export(asset)
            ws.record_download_attempt_no_export(paper.paper_id, "europepmc_jats_xml", url, "ok", "")
            ws._upsert_paper_no_export(paper)
        return True
    except httpx.HTTPError as exc:
        with ws.conn:
            ws.record_download_attempt_no_export(
                paper.paper_id, "europepmc_jats_xml", url, "network_error", str(exc)
            )
        return False


def _extract_citation_pdf_meta(html_bytes: bytes, base_url: str) -> str:
    import re

    snippet = html_bytes[:65536].decode("utf-8", errors="ignore")
    m = re.search(
        r'<meta\s+[^>]*name=["\']citation_pdf_url["\'][^>]*content=["\']([^"\']+)["\']',
        snippet,
        flags=re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*name=["\']citation_pdf_url["\']',
            snippet,
            flags=re.IGNORECASE,
        )
    if not m:
        return ""
    return urllib.parse.urljoin(base_url, m.group(1).strip())


def _try_fetch_legal_oa_pdf(
    client: httpx.Client,
    ws: MedLitWorkspace,
    paper: PaperRecord,
    cfg: UserConfig,
    *,
    extra_pdf_urls: list[str] | None = None,
    deep_mcp_fallback: bool = False,
) -> bool:
    candidate_urls: list[tuple[str, str]] = []
    if paper.pmcid:
        candidate_urls.append(
            (
                "europepmc_pdf",
                f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={paper.pmcid}&blobtype=pdf",
            )
        )
    for u in extra_pdf_urls or []:
        if all(existing != u for _, existing in candidate_urls):
            candidate_urls.append(("europepmc_oa_link", u))
    if paper.doi and cfg.unpaywall_email:
        upw_url = _resolve_unpaywall_pdf_url(client, paper.doi, cfg.unpaywall_email)
        if upw_url:
            paper.open_access_url = upw_url
            if all(existing != upw_url for _, existing in candidate_urls):
                candidate_urls.append(("unpaywall_oa", upw_url))
    if paper.open_access_url and all(u != paper.open_access_url for _, u in candidate_urls):
        candidate_urls.append(("openalex_oa", paper.open_access_url))

    for channel, url in candidate_urls:
        try:
            resp = client.get(url)
            if resp.status_code in {401, 403}:
                paper.download_status = DownloadStatus.AUTH_OR_CAPTCHA_BLOCKED
                paper.missing_reason = f"{channel} trả về HTTP {resp.status_code} (yêu cầu xác thực / chặn bot)."
                with ws.conn:
                    ws.record_download_attempt_no_export(
                        paper.paper_id, channel, url, "blocked_http", f"HTTP {resp.status_code}"
                    )
                continue
            if resp.status_code != 200:
                with ws.conn:
                    ws.record_download_attempt_no_export(
                        paper.paper_id, channel, url, "http_error", f"HTTP {resp.status_code}"
                    )
                continue

            content_bytes = resp.content
            actual_url = str(resp.url)
            # If OA landing page is HTML containing <meta name="citation_pdf_url">, follow once legally
            if not content_bytes.lstrip()[:8].startswith(b"%PDF-"):
                meta_pdf = _extract_citation_pdf_meta(content_bytes, actual_url)
                if meta_pdf and meta_pdf != actual_url:
                    pdf_resp = client.get(meta_pdf)
                    if pdf_resp.status_code == 200:
                        content_bytes = pdf_resp.content
                        actual_url = str(pdf_resp.url)

            rep = validate_pdf_bytes_for_paper(content_bytes, target_paper=paper)
            if rep.is_fulltext_l4 and not rep.low_confidence_warning:
                _store_validated_pdf(
                    ws,
                    paper,
                    content_bytes,
                    rep,
                    status=DownloadStatus.DOWNLOADED_OA,
                    origin=f"{channel}:{actual_url}",
                )
                with ws.conn:
                    ws.record_download_attempt_no_export(paper.paper_id, channel, actual_url, "ok", "")
                return True
            else:
                with ws.conn:
                    ws.record_download_attempt_no_export(
                        paper.paper_id, channel, actual_url, "validation_rejected", rep.rejection_reason
                    )
        except httpx.HTTPError as exc:
            with ws.conn:
                ws.record_download_attempt_no_export(
                    paper.paper_id, channel, url, "network_error", str(exc)
                )

    # Opt-in deep OA fallback via pinned paper-search-mcp download_with_fallback (use_scihub=False enforced!)
    if deep_mcp_fallback and (paper.doi or paper.pmcid):
        with tempfile.TemporaryDirectory(prefix="medlit-mcp-dl-") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            src = "pmc" if paper.pmcid else "crossref"
            pid = paper.pmcid or (paper.doi or "")
            try:
                res_str = safe_download_with_fallback(
                    source=src,
                    paper_id=pid,
                    doi=paper.doi or "",
                    title=paper.title,
                    save_dir=tmp_dir,
                )
                downloaded_files = list(tmp_dir.glob("*.pdf"))
                if downloaded_files:
                    raw_bytes = downloaded_files[0].read_bytes()
                    rep = validate_pdf_bytes_for_paper(raw_bytes, target_paper=paper)
                    if rep.is_fulltext_l4 and not rep.low_confidence_warning:
                        _store_validated_pdf(
                            ws,
                            paper,
                            raw_bytes,
                            rep,
                            status=DownloadStatus.DOWNLOADED_OA,
                            origin="paper_search_mcp_oa_fallback",
                        )
                        with ws.conn:
                            ws.record_download_attempt_no_export(
                                paper.paper_id, "paper_search_mcp", pid, "ok", ""
                            )
                        return True
                    else:
                        with ws.conn:
                            ws.record_download_attempt_no_export(
                                paper.paper_id,
                                "paper_search_mcp",
                                pid,
                                "validation_rejected",
                                rep.rejection_reason,
                            )
                else:
                    with ws.conn:
                        ws.record_download_attempt_no_export(
                            paper.paper_id, "paper_search_mcp", pid, "no_oa_file", str(res_str)[:240]
                        )
            except Exception as exc:
                with ws.conn:
                    ws.record_download_attempt_no_export(
                        paper.paper_id, "paper_search_mcp", pid, "error", str(exc)[:240]
                    )
    return False


def _resolve_unpaywall_pdf_url(client: httpx.Client, doi: str, email: str) -> str:
    url = f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi, safe='')}"
    try:
        r = client.get(url, params={"email": email})
        if r.status_code == 200:
            data = r.json()
            best = data.get("best_oa_location") or {}
            if best.get("url_for_pdf"):
                return str(best["url_for_pdf"])
            for loc in data.get("oa_locations") or []:
                if loc.get("url_for_pdf"):
                    return str(loc["url_for_pdf"])
    except httpx.HTTPError:
        pass
    return ""


def _store_validated_pdf(
    ws: MedLitWorkspace,
    paper: PaperRecord,
    pdf_bytes: bytes,
    rep: object,
    *,
    status: DownloadStatus,
    origin: str,
) -> None:
    from .pdf_validator import PdfValidationReport

    assert isinstance(rep, PdfValidationReport)
    digest, rel_path, size = ws.vault.store_bytes(pdf_bytes, suffix=".pdf")
    asset = DocumentAsset(
        asset_id=f"ast_{uuid.uuid4().hex[:10]}",
        paper_id=paper.paper_id,
        asset_role=AssetRole.PRIMARY_FULLTEXT_PDF,
        relative_path=rel_path,
        sha256=digest,
        mime_type="application/pdf",
        byte_size=size,
        page_count=rep.page_count,
        extracted_doi=rep.extracted_doi,
        doi_matched=rep.doi_matched,
        title_matched=rep.title_matched,
        match_confidence=rep.match_confidence,
        low_confidence_warning=rep.low_confidence_warning,
        is_scanned_or_low_text=rep.is_scanned_low_text,
        source_origin=origin,
    )
    paper.evidence_access_level = EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
    paper.download_status = status
    paper.missing_reason = ""
    if paper.p1_missing_resolution == P1MissingResolution.UNRESOLVED:
        paper.p1_missing_resolution = P1MissingResolution.FULLTEXT_OBTAINED

    with ws.conn:
        ws.add_asset_no_export(asset)
        ws._upsert_paper_no_export(paper)
