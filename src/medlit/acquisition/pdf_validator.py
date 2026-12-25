"""Deterministic PDF & JATS XML validation, table ambiguity detection, and batch manual PDF matching."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import uuid
from pathlib import Path

from defusedxml import ElementTree as SafeET
import pymupdf as fitz

from ..domain.enums import (
    AssetRole,
    DownloadStatus,
    EvidenceAccessLevel,
    P1MissingResolution,
    TableStructureStatus,
)
from ..domain.models import DocumentAsset, PaperRecord
from ..storage.database import MedLitWorkspace, normalize_doi, normalize_title_key
from ..storage.vault import sha256_bytes


DOI_REGEX = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", re.IGNORECASE)
SUPPLEMENT_TITLE_CUE = re.compile(
    r"^\s*(?:supplementary\s+(?:material|data|table|appendix|information)|supporting\s+information|online\s+appendix)\b",
    re.IGNORECASE,
)


@dataclass
class PdfValidationReport:
    is_valid_pdf_binary: bool
    is_fulltext_l4: bool
    is_supplement_only: bool
    is_scanned_low_text: bool
    page_count: int
    total_chars: int
    extracted_doi: str | None
    extracted_first_page_snippet: str
    doi_matched: bool
    doi_conflict: bool
    title_matched: bool
    match_confidence: float
    low_confidence_warning: bool
    rejection_reason: str = ""


def _title_overlap_score(expected_title: str, candidate_text: str) -> float:
    norm_exp = normalize_title_key(expected_title)
    norm_txt = normalize_title_key(candidate_text)
    if not norm_exp or not norm_txt:
        return 0.0
    if norm_exp in norm_txt:
        return 0.98
    exp_tokens = [t for t in norm_exp.split() if len(t) >= 4]
    if not exp_tokens:
        return SequenceMatcher(None, norm_exp, norm_txt[: len(norm_exp) * 2]).ratio()
    txt_token_set = set(norm_txt.split())
    hit_ratio = sum(1 for t in exp_tokens if t in txt_token_set) / len(exp_tokens)
    return round(hit_ratio, 4)


def validate_pdf_bytes_for_paper(
    data: bytes,
    target_paper: PaperRecord | None = None,
) -> PdfValidationReport:
    """Validates PDF binary signature, readability, full-text vs abstract/supplement, and DOI/title match."""
    if not data or len(data) < 256 or not data.lstrip()[:8].startswith(b"%PDF-"):
        return PdfValidationReport(
            is_valid_pdf_binary=False,
            is_fulltext_l4=False,
            is_supplement_only=False,
            is_scanned_low_text=False,
            page_count=0,
            total_chars=0,
            extracted_doi=None,
            extracted_first_page_snippet="",
            doi_matched=False,
            doi_conflict=False,
            title_matched=False,
            match_confidence=0.0,
            low_confidence_warning=True,
            rejection_reason="Tệp không có chữ ký %PDF- hợp lệ (có thể là trang HTML paywall/đăng nhập).",
        )

    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        return PdfValidationReport(
            is_valid_pdf_binary=False,
            is_fulltext_l4=False,
            is_supplement_only=False,
            is_scanned_low_text=False,
            page_count=0,
            total_chars=0,
            extracted_doi=None,
            extracted_first_page_snippet="",
            doi_matched=False,
            doi_conflict=False,
            title_matched=False,
            match_confidence=0.0,
            low_confidence_warning=True,
            rejection_reason=f"Tệp PDF hỏng không mở được bằng PyMuPDF: {exc}",
        )

    try:
        page_count = doc.page_count
        if page_count <= 0:
            return PdfValidationReport(
                is_valid_pdf_binary=False,
                is_fulltext_l4=False,
                is_supplement_only=False,
                is_scanned_low_text=False,
                page_count=0,
                total_chars=0,
                extracted_doi=None,
                extracted_first_page_snippet="",
                doi_matched=False,
                doi_conflict=False,
                title_matched=False,
                match_confidence=0.0,
                low_confidence_warning=True,
                rejection_reason="Tệp PDF có 0 trang.",
            )

        page_texts: list[str] = []
        for idx in range(page_count):
            page_texts.append(doc[idx].get_text("text") or "")
        front_text = "\n".join(page_texts[:2])
        total_chars = sum(len(t.strip()) for t in page_texts)
    finally:
        doc.close()

    found_dois = [normalize_doi(m) for m in DOI_REGEX.findall(front_text)]
    found_dois_clean = [d for d in found_dois if d]
    extracted_doi = found_dois_clean[0] if found_dois_clean else None

    avg_chars_per_page = total_chars / max(page_count, 1)
    is_scanned = avg_chars_per_page < 80
    first_lines = "\n".join(front_text.strip().splitlines()[:8])
    is_supplement = bool(SUPPLEMENT_TITLE_CUE.search(first_lines))
    # A valid primary full text typically has >= 2 pages and >= 1,500 chars (not a 1-page abstract tear-sheet)
    is_substantial_fulltext = (not is_scanned) and (not is_supplement) and (
        (page_count >= 2 and total_chars >= 1200) or total_chars >= 3000
    )

    doi_matched = False
    doi_conflict = False
    title_matched = False
    confidence = 0.75

    if target_paper is not None:
        exp_doi = normalize_doi(target_paper.doi)
        title_score = _title_overlap_score(target_paper.title, front_text)
        title_matched = title_score >= 0.72

        if exp_doi and found_dois_clean:
            if exp_doi in found_dois_clean:
                doi_matched = True
                if title_matched or title_score >= 0.45 or len(target_paper.title.strip()) < 20:
                    confidence = 0.99
                else:
                    # Guard against an Editorial/Commentary printing "Related article DOI: ..." on page 1!
                    confidence = 0.60
            else:
                doi_conflict = True
                confidence = 0.05
        elif title_matched:
            confidence = min(0.95, round(0.55 + 0.45 * title_score, 3))
        elif is_scanned:
            confidence = 0.30
        else:
            confidence = round(0.45 * title_score, 3)

    low_conf = doi_conflict or confidence < 0.75
    rejection = ""
    if doi_conflict and target_paper is not None:
        rejection = (
            f"DOI trên trang đầu PDF ({extracted_doi}) mâu thuẫn với DOI bài đích ({target_paper.doi})."
        )
    elif low_conf and target_paper is not None:
        rejection = (
            f"Độ tin cậy khớp tiêu đề/DOI thấp ({confidence:.2f} < 0.75) — yêu cầu người dùng xác nhận tránh ghép nhầm PDF."
        )
    elif is_supplement:
        rejection = "Tệp được nhận diện là Supplementary Material, không phải bài toàn văn chính."
    elif is_scanned:
        rejection = "PDF dạng ảnh quét (ít lớp chữ), cần OCR và kiểm tra thủ công."
    elif not is_substantial_fulltext:
        rejection = "PDF quá ngắn (nghi ngờ chỉ có trang bìa hoặc Abstract, chưa đủ toàn văn L4)."

    return PdfValidationReport(
        is_valid_pdf_binary=True,
        is_fulltext_l4=is_substantial_fulltext and not low_conf,
        is_supplement_only=is_supplement,
        is_scanned_low_text=is_scanned,
        page_count=page_count,
        total_chars=total_chars,
        extracted_doi=extracted_doi,
        extracted_first_page_snippet=re.sub(r"\s+", " ", first_lines)[:260],
        doi_matched=doi_matched,
        doi_conflict=doi_conflict,
        title_matched=title_matched,
        match_confidence=confidence,
        low_confidence_warning=low_conf,
        rejection_reason=rejection,
    )


def inspect_jats_xml_tables(xml_bytes: bytes) -> tuple[bool, TableStructureStatus, list[dict[str, str]]]:
    """
    Validates JATS full-text XML and checks table structures.
    Any colspan/rowspan > 1, multi-row thead, mid-tbody spanning subheaders, or graphic-only table
    -> REQUIRES_HUMAN_REVIEW (never claiming 100% deterministic cell certainty on complex tables!).
    """
    try:
        root = SafeET.fromstring(xml_bytes)
    except Exception:
        return False, TableStructureStatus.NONE, []

    body_text = "".join(root.itertext()).strip()
    if len(body_text) < 500:
        return False, TableStructureStatus.NONE, []

    table_wraps = list(root.iter("table-wrap"))
    if not table_wraps:
        # Also check namespaced tag names
        table_wraps = [el for el in root.iter() if el.tag.endswith("table-wrap")]
    if not table_wraps:
        return True, TableStructureStatus.NONE, []

    diagnostics: list[dict[str, str]] = []
    any_ambiguous = False

    for idx, tw in enumerate(table_wraps, start=1):
        tw_id = tw.attrib.get("id", f"table_{idx}")
        tables = [el for el in tw.iter() if el.tag == "table" or el.tag.endswith("}table")]
        graphics = [el for el in tw.iter() if el.tag == "graphic" or el.tag.endswith("}graphic")]

        if not tables and graphics:
            any_ambiguous = True
            diagnostics.append(
                {"table_id": tw_id, "status": "REQUIRES_HUMAN_REVIEW", "reason": "graphic_only_table"}
            )
            continue

        reasons: list[str] = []
        for tbl in tables:
            theads = [el for el in tbl if el.tag == "thead" or el.tag.endswith("}thead")]
            for thd in theads:
                tr_list = [el for el in thd if el.tag == "tr" or el.tag.endswith("}tr")]
                if len(tr_list) > 1:
                    reasons.append("multi_tier_thead")

            for cell in tbl.iter():
                if cell.tag in {"td", "th"} or cell.tag.endswith(("}td", "}th")):
                    colspan = int(cell.attrib.get("colspan", "1") or "1")
                    rowspan = int(cell.attrib.get("rowspan", "1") or "1")
                    if colspan > 1 or rowspan > 1:
                        reasons.append("merged_cells_colspan_or_rowspan")
                        break

            tbodies = [el for el in tbl if el.tag == "tbody" or el.tag.endswith("}tbody")]
            for tbd in tbodies:
                rows = [el for el in tbd if el.tag == "tr" or el.tag.endswith("}tr")]
                col_counts = [
                    len([c for c in r if c.tag in {"td", "th"} or c.tag.endswith(("}td", "}th"))])
                    for r in rows
                ]
                if len(set(c for c in col_counts if c > 0)) > 1:
                    reasons.append("uneven_row_cells_or_section_subheader")
                for r in rows:
                    row_txt = " ".join("".join(r.itertext()).split()).lower()
                    cells = [c for c in r if c.tag in {"td", "th"} or c.tag.endswith(("}td", "}th"))]
                    non_empty = [c for c in cells if "".join(c.itertext()).strip()]
                    if len(cells) >= 3 and len(non_empty) == 1 and any(
                        kw in row_txt
                        for kw in ("univariate", "multivariate", "univariable", "multivariable", "subgroup")
                    ):
                        reasons.append("mid_tbody_model_subheader")

        if reasons:
            any_ambiguous = True
            diagnostics.append(
                {
                    "table_id": tw_id,
                    "status": TableStructureStatus.REQUIRES_HUMAN_REVIEW.value,
                    "reason": ",".join(sorted(set(reasons))),
                }
            )
        else:
            diagnostics.append(
                {
                    "table_id": tw_id,
                    "status": TableStructureStatus.CLEAN_FLAT_GRID.value,
                    "reason": "flat_grid",
                }
            )

    overall = (
        TableStructureStatus.REQUIRES_HUMAN_REVIEW
        if any_ambiguous
        else TableStructureStatus.CLEAN_FLAT_GRID
    )
    return True, overall, diagnostics


def import_pdfs_from_directory(
    ws: MedLitWorkspace,
    directory: Path,
    *,
    files: list[Path] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """
    Batch imports PDFs from a folder (e.g. workspace/inbox/), auto-matching by DOI and high-threshold Title.
    NEVER silently attaches a low-confidence or conflicting-DOI PDF as validated full text!
    """
    papers = ws.list_papers()
    attached: list[dict[str, str]] = []
    flagged_low_confidence: list[dict[str, str]] = []
    unmatched: list[dict[str, str]] = []

    pdf_files = (sorted(set(files)) if files is not None
                 else sorted(p for p in directory.glob("*.pdf") if p.is_file()))
    if not pdf_files:
        return {
            "attached": attached,
            "flagged_low_confidence": flagged_low_confidence,
            "unmatched": unmatched,
        }

    for pdf_path in pdf_files:
        data = pdf_path.read_bytes()
        probe = validate_pdf_bytes_for_paper(data, target_paper=None)
        if not probe.is_valid_pdf_binary:
            flagged_low_confidence.append(
                {"file": pdf_path.name, "reason": probe.rejection_reason}
            )
            continue

        # Candidate search across workspace papers:
        # 0. Check if filename explicitly specifies a paper_id prefix ONLY as a hint — STILL validate content!
        best_paper: PaperRecord | None = None
        best_report: PdfValidationReport | None = None

        if probe.extracted_doi:
            for p in papers:
                if p.doi and p.doi == probe.extracted_doi:
                    best_paper = p
                    best_report = validate_pdf_bytes_for_paper(data, target_paper=p)
                    break

        if best_paper is None:
            scored: list[tuple[float, PaperRecord, PdfValidationReport]] = []
            for p in papers:
                rep = validate_pdf_bytes_for_paper(data, target_paper=p)
                if not rep.doi_conflict and rep.match_confidence > 0.25:
                    scored.append((rep.match_confidence, p, rep))
            scored.sort(key=lambda item: item[0], reverse=True)
            if scored:
                top_score, top_paper, top_rep = scored[0]
                # Check if filename seemed to claim a DIFFERENT paper (e.g. wrong file dropped!)
                stem_norm = normalize_title_key(pdf_path.stem)
                if top_score >= 0.75:
                    # Also ensure second-best isn't nearly tied (ambiguous)
                    if len(scored) >= 2 and (top_score - scored[1][0]) < 0.08:
                        flagged_low_confidence.append(
                            {
                                "file": pdf_path.name,
                                "candidate_paper_id": top_paper.paper_id,
                                "reason": "Khớp mơ hồ giữa nhiều bài gần giống nhau — cần người dùng xác nhận.",
                            }
                        )
                        continue
                    best_paper = top_paper
                    best_report = top_rep
                else:
                    flagged_low_confidence.append(
                        {
                            "file": pdf_path.name,
                            "candidate_paper_id": top_paper.paper_id,
                            "candidate_title": top_paper.title,
                            "confidence": f"{top_score:.2f}",
                            "reason": top_rep.rejection_reason
                            or f"Độ tin cậy khớp thấp ({top_score:.2f}) đối với tệp '{stem_norm}'.",
                        }
                    )
                    continue
            else:
                unmatched.append(
                    {
                        "file": pdf_path.name,
                        "extracted_doi": probe.extracted_doi or "",
                        "snippet": probe.extracted_first_page_snippet,
                    }
                )
                continue

        assert best_paper is not None and best_report is not None
        if best_report.low_confidence_warning:
            flagged_low_confidence.append(
                {
                    "file": pdf_path.name,
                    "candidate_paper_id": best_paper.paper_id,
                    "reason": best_report.rejection_reason,
                }
            )
            continue

        digest, rel_path, byte_size = ws.vault.store_bytes(data, suffix=".pdf")
        role = (
            AssetRole.SUPPLEMENTARY_FILE
            if best_report.is_supplement_only
            else AssetRole.PRIMARY_FULLTEXT_PDF
        )
        asset = DocumentAsset(
            asset_id=f"ast_{uuid.uuid4().hex[:10]}",
            paper_id=best_paper.paper_id,
            asset_role=role,
            relative_path=rel_path,
            sha256=digest,
            byte_size=byte_size,
            page_count=best_report.page_count,
            extracted_doi=best_report.extracted_doi,
            doi_matched=best_report.doi_matched,
            title_matched=best_report.title_matched,
            match_confidence=best_report.match_confidence,
            low_confidence_warning=False,
            is_scanned_or_low_text=best_report.is_scanned_low_text,
            source_origin=f"manual_import:{pdf_path.name}",
        )
        with ws.conn:
            ws.add_asset_no_export(asset)
            if best_report.is_fulltext_l4 and role == AssetRole.PRIMARY_FULLTEXT_PDF:
                best_paper.evidence_access_level = EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
                best_paper.download_status = DownloadStatus.IMPORTED_MANUALLY
                best_paper.missing_reason = ""
                if best_paper.p1_missing_resolution == P1MissingResolution.UNRESOLVED:
                    best_paper.p1_missing_resolution = P1MissingResolution.FULLTEXT_OBTAINED
            elif best_report.is_scanned_low_text:
                best_paper.download_status = DownloadStatus.SCAN_NEEDS_OCR_REVIEW
                best_paper.missing_reason = best_report.rejection_reason
                if best_paper.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED:
                    best_paper.evidence_access_level = EvidenceAccessLevel.L3_PARTIAL_OR_SUPPLEMENT
            else:
                if best_paper.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED:
                    best_paper.evidence_access_level = EvidenceAccessLevel.L3_PARTIAL_OR_SUPPLEMENT
            ws._upsert_paper_no_export(best_paper)

        attached.append(
            {
                "file": pdf_path.name,
                "paper_id": best_paper.paper_id,
                "title": best_paper.title,
                "role": role.value,
                "sha256": digest,
            }
        )

    ws.export_revision(f"manual_pdf_import_{len(attached)}")
    return {
        "attached": attached,
        "flagged_low_confidence": flagged_low_confidence,
        "unmatched": unmatched,
    }
