"""Exports Missing Full-Text Report, Provider Provenance Matrix, and PRISMA 2020 counts to Excel (.xlsx), CSV, and standalone Vietnamese HTML."""

from __future__ import annotations

import csv
import html
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from ..domain.enums import (
    EvidenceAccessLevel,
    IntegrityFlag,
    MetadataVerificationStatus,
    PriorityTier,
    ScreeningDecision,
)
from ..domain.models import UNSIGNED_BANNER, PaperRecord
from ..storage.database import MedLitWorkspace


PRIORITY_ORDER = {
    PriorityTier.P1: 0,
    PriorityTier.P2: 1,
    PriorityTier.P3: 2,
    PriorityTier.P4: 3,
}


def missing_sort_key(p: PaperRecord) -> tuple[int, int, str, str]:
    """Use the same ordering in chat, Excel, CSV and HTML."""
    return PRIORITY_ORDER.get(p.effective_priority, 9), -(p.year or 0), p.title.lower(), p.paper_id


def _missing_papers_sorted(papers: list[PaperRecord]) -> list[PaperRecord]:
    missing = [
        p
        for p in papers
        if p.screening_decision != ScreeningDecision.EXCLUDED
        and p.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
    ]
    missing.sort(key=missing_sort_key)
    return missing


def _has_warning(p: PaperRecord) -> bool:
    if any(f != IntegrityFlag.CLEAN for f in p.integrity_flags):
        return True
    return p.metadata_verification_status in {
        MetadataVerificationStatus.METADATA_DRIFT,
        MetadataVerificationStatus.UNVERIFIED_GHOST,
        MetadataVerificationStatus.PENDING_HUMAN_CONFIRMATION,
        MetadataVerificationStatus.AMBIGUOUS,
    }


def export_missing_and_prisma_bundle(ws: MedLitWorkspace) -> dict[str, Any]:
    out_dir = ws.workspace_dir / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)

    papers = ws.list_papers()
    missing = _missing_papers_sorted(papers)
    prisma = ws.compute_prisma_counts()
    prov_matrix = ws.compute_provider_provenance_matrix()
    rev_num, rev_id = ws.get_head_revision()

    xlsx_path = out_dir / "missing_papers_report.xlsx"
    csv_path = out_dir / "missing_papers_report.csv"
    html_path = out_dir / "missing_papers_dashboard.html"

    _write_excel_report(xlsx_path, ws, papers, missing, prisma.model_dump(), prov_matrix, rev_id)
    _write_csv_report(csv_path, missing)
    _write_html_dashboard(html_path, ws, papers, missing, prisma.model_dump(), prov_matrix, rev_num, rev_id)

    p1_missing = sum(1 for p in missing if p.effective_priority == PriorityTier.P1)
    p2_missing = sum(1 for p in missing if p.effective_priority == PriorityTier.P2)
    warnings_cnt = sum(1 for p in papers if _has_warning(p))

    return {
        "xlsx_path": str(xlsx_path),
        "csv_path": str(csv_path),
        "html_path": str(html_path),
        "missing_total": len(missing),
        "p1_missing": p1_missing,
        "p2_missing": p2_missing,
        "warning_papers": warnings_cnt,
        "signature_banner": UNSIGNED_BANNER,
    }


def _write_csv_report(csv_path: Path, missing: list[PaperRecord]) -> None:
    headers = [
        "Signature_Status",
        "Priority",
        "Paper_ID",
        "Title",
        "Authors",
        "Year",
        "Journal",
        "DOI",
        "PMID",
        "PMCID",
        "Evidence_Access_Level",
        "Verification_Status",
        "Integrity_Flags",
        "Priority_Rationale",
        "Missing_Reason",
        "P1_Resolution",
        "Publisher_URL",
        "PubMed_URL",
        "PMC_URL",
        "Open_Access_URL",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for p in missing:
            writer.writerow(
                [
                    "UNSIGNED (actor=agent_relay)",
                    p.effective_priority.value,
                    p.paper_id,
                    p.title,
                    "; ".join(p.authors),
                    p.year or "",
                    p.journal,
                    p.doi or "",
                    p.pmid or "",
                    p.pmcid or "",
                    p.evidence_access_level.value,
                    p.metadata_verification_status.value,
                    ",".join(f.value for f in p.integrity_flags),
                    p.priority_rationale,
                    p.missing_reason,
                    p.p1_missing_resolution.value,
                    p.publisher_url,
                    p.pubmed_url,
                    p.pmc_url,
                    p.open_access_url,
                ]
            )


def _write_excel_report(
    xlsx_path: Path,
    ws: MedLitWorkspace,
    papers: list[PaperRecord],
    missing: list[PaperRecord],
    prisma_dict: dict[str, Any],
    prov_matrix: dict[str, dict[str, int]],
    rev_id: str,
) -> None:
    wb = Workbook()
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    header_font = Font(color="FFFFFF", bold=True)
    banner_fill = PatternFill("solid", fgColor="FFF3CD")
    banner_font = Font(color="856404", bold=True)
    p1_fill = PatternFill("solid", fgColor="FADBD8")
    p2_fill = PatternFill("solid", fgColor="FDEBD0")

    # Sheet 1: Missing Full-Text Papers (P1 first)
    ws1 = wb.active
    assert ws1 is not None
    ws1.title = "Tai_Lieu_Can_Bo_Sung"
    ws1.append([f"{UNSIGNED_BANNER} | Workspace: {ws.slug} | Revision: {rev_id}"])
    ws1["A1"].fill = banner_fill
    ws1["A1"].font = banner_font

    cols1 = [
        "Priority",
        "Paper ID",
        "Title",
        "Authors",
        "Year",
        "Journal",
        "DOI",
        "PMID",
        "PMCID",
        "Access Level",
        "Verification",
        "Integrity Flags",
        "Priority Rationale",
        "Missing Reason",
        "Publisher URL",
        "PubMed URL",
        "PMC URL",
        "Open Access URL",
        "P1 Resolution",
    ]
    ws1.append(cols1)
    for cell in ws1[2]:
        cell.fill = header_fill
        cell.font = header_font

    for p in missing:
        ws1.append(
            [
                p.effective_priority.value,
                p.paper_id,
                p.title,
                "; ".join(p.authors[:6]),
                p.year or "",
                p.journal,
                p.doi or "",
                p.pmid or "",
                p.pmcid or "",
                p.evidence_access_level.value,
                p.metadata_verification_status.value,
                ", ".join(f.value for f in p.integrity_flags),
                p.priority_rationale,
                p.missing_reason,
                p.publisher_url,
                p.pubmed_url,
                p.pmc_url,
                p.open_access_url,
                p.p1_missing_resolution.value,
            ]
        )
        row_idx = ws1.max_row
        if p.effective_priority == PriorityTier.P1:
            ws1.cell(row=row_idx, column=1).fill = p1_fill
        elif p.effective_priority == PriorityTier.P2:
            ws1.cell(row=row_idx, column=1).fill = p2_fill

    # Sheet 2: Full Library (All 5 Axes)
    ws2 = wb.create_sheet("Thu_Vien_Day_Du")
    ws2.append([UNSIGNED_BANNER])
    ws2["A1"].fill = banner_fill
    ws2["A1"].font = banner_font
    cols2 = [
        "Paper ID",
        "Stage",
        "Decision",
        "Exclusion Code",
        "Priority",
        "Access Level",
        "Download Status",
        "Verification Status",
        "Integrity Flags",
        "Cohort Cluster",
        "Audit 10% Sample",
        "Year",
        "Title",
        "Journal",
        "DOI",
        "PMID",
        "PMCID",
        "Screening / Priority Rationale",
    ]
    ws2.append(cols2)
    for cell in ws2[2]:
        cell.fill = header_fill
        cell.font = header_font

    for p in papers:
        ws2.append(
            [
                p.paper_id,
                p.screening_stage.value,
                p.screening_decision.value,
                p.exclusion_reason_code.value if p.exclusion_reason_code else "",
                p.effective_priority.value,
                p.evidence_access_level.value,
                p.download_status.value,
                p.metadata_verification_status.value,
                ", ".join(f.value for f in p.integrity_flags),
                p.cohort_cluster_id or "",
                "YES" if p.is_exclusion_audit_sample else "",
                p.year or "",
                p.title,
                p.journal,
                p.doi or "",
                p.pmid or "",
                p.pmcid or "",
                p.screening_reason or p.priority_rationale,
            ]
        )

    # Sheet 3: PRISMA 2020 & Provider Provenance & 10% Exclusion Audit
    ws3 = wb.create_sheet("PRISMA_2020_Va_Nguon")
    ws3.append([UNSIGNED_BANNER])
    ws3["A1"].fill = banner_fill
    ws3["A1"].font = banner_font
    ws3.append(["Chỉ số PRISMA 2020", "Số lượng"])
    for cell in ws3[2]:
        cell.fill = header_fill
        cell.font = header_font
    for k, v in prisma_dict.items():
        ws3.append([k, str(v) if isinstance(v, dict) else v])

    ws3.append([])
    ws3.append(
        [
            "Nguồn phát hiện (Provider)",
            "Tổng lượt dẫn",
            "Bài duy nhất trong kho",
            "Bài chỉ nguồn này tìm thấy",
            "P1 tìm thấy riêng",
            "Lệch / Không xác minh",
            "Đã có toàn văn L4",
        ]
    )
    hdr_row = ws3.max_row
    for cell in ws3[hdr_row]:
        cell.fill = header_fill
        cell.font = header_font
    for prov_id, st in sorted(prov_matrix.items()):
        ws3.append(
            [
                prov_id,
                st["raw_mentions"],
                st["unique_papers_found"],
                st["exclusive_papers"],
                st["exclusive_p1"],
                st["unverified_or_drift"],
                st["fulltext_l4_available"],
            ]
        )

    for sheet in (ws1, ws2, ws3):
        for col in sheet.columns:
            col_letter = col[0].column_letter
            max_len = max((len(str(c.value or "")) for c in col[:40]), default=12)
            sheet.column_dimensions[col_letter].width = min(55, max(12, max_len + 3))
            for c in col:
                c.alignment = Alignment(vertical="top", wrap_text=True)

    wb.save(xlsx_path)


def _write_html_dashboard(
    html_path: Path,
    ws: MedLitWorkspace,
    papers: list[PaperRecord],
    missing: list[PaperRecord],
    prisma_dict: dict[str, Any],
    prov_matrix: dict[str, dict[str, int]],
    rev_num: int,
    rev_id: str,
) -> None:
    esc = html.escape
    title = ws.get_meta("title", ws.slug)
    question = ws.get_meta("research_question", title)

    eligible_cnt = sum(1 for p in papers if p.screening_decision != ScreeningDecision.EXCLUDED)
    l4_cnt = sum(
        1
        for p in papers
        if p.screening_decision != ScreeningDecision.EXCLUDED
        and p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
    )
    p1_missing = sum(1 for p in missing if p.effective_priority == PriorityTier.P1)
    p2_missing = sum(1 for p in missing if p.effective_priority == PriorityTier.P2)
    warn_papers = [p for p in papers if _has_warning(p)]
    audit_samples = [p for p in papers if p.is_exclusion_audit_sample]

    prov_rows_html = "".join(
        f"<tr><td><strong>{esc(pid)}</strong></td><td>{st['unique_papers_found']}</td>"
        f"<td>{st['exclusive_papers']}</td><td>{st['exclusive_p1']}</td>"
        f"<td>{st['fulltext_l4_available']}</td><td>{st['unverified_or_drift']}</td></tr>"
        for pid, st in sorted(prov_matrix.items())
    )

    missing_rows_html: list[str] = []
    for p in missing:
        prio = p.effective_priority.value
        badge_cls = "p1" if prio == "P1" else ("p2" if prio == "P2" else "p3")
        links: list[str] = []
        if p.doi:
            links.append(
                f'<a class="btn" href="https://doi.org/{esc(p.doi)}" target="_blank" rel="noopener">Open DOI</a>'
            )
        if p.pubmed_url:
            links.append(
                f'<a class="btn" href="{esc(p.pubmed_url)}" target="_blank" rel="noopener">Open PubMed</a>'
            )
        if p.pmc_url:
            links.append(
                f'<a class="btn" href="{esc(p.pmc_url)}" target="_blank" rel="noopener">Open PMC</a>'
            )
        if p.open_access_url:
            links.append(
                f'<a class="btn" href="{esc(p.open_access_url)}" target="_blank" rel="noopener">Open OA</a>'
            )
        flags_txt = ", ".join(f.value for f in p.integrity_flags if f != IntegrityFlag.CLEAN)
        warn_html = f'<div class="warn-tag">Cảnh báo: {esc(flags_txt)}</div>' if flags_txt else ""
        missing_rows_html.append(
            f"<tr>"
            f'<td><span class="badge {badge_cls}">{esc(prio)}</span><br><small>{esc(p.paper_id)}</small></td>'
            f"<td><strong>{esc(p.title)}</strong><br>"
            f"<small>{esc(', '.join(p.authors[:4]))} ({p.year or 'N/A'}) · <em>{esc(p.journal)}</em></small>"
            f"{warn_html}</td>"
            f"<td><small>DOI: {esc(p.doi or '—')}<br>PMID: {esc(p.pmid or '—')}<br>"
            f"Mức: {esc(p.evidence_access_level.value)}<br>Xác minh: {esc(p.metadata_verification_status.value)}</small></td>"
            f"<td><small>{esc(p.priority_rationale)}</small></td>"
            f"<td><small>{esc(p.missing_reason)}</small></td>"
            f'<td class="links">{"".join(links) or "—"}</td>'
            f"</tr>"
        )

    audit_rows_html = "".join(
        f"<tr><td><code>{esc(p.paper_id)}</code></td><td>{esc(p.title)} ({p.year or ''})</td>"
        f"<td><code>{esc(p.exclusion_reason_code.value if p.exclusion_reason_code else '')}</code></td>"
        f"<td><small>{esc(p.screening_reason)}</small></td></tr>"
        for p in audit_samples
    )

    page_html = f"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MedLit — Báo cáo Tài liệu Còn thiếu · {esc(title)}</title>
<style>
  body {{ font-family: "Segoe UI", system-ui, -apple-system, sans-serif; background: #f6f8fa; color: #1b2430; margin: 0; padding: 24px; line-height: 1.45; }}
  .wrap {{ max-width: 1380px; margin: 0 auto; }}
  .unsigned-banner {{ background: #fff3cd; border: 2px solid #e0a800; color: #664d03; padding: 12px 16px; border-radius: 8px; font-weight: 700; margin-bottom: 18px; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; color: #102a43; }}
  .sub {{ color: #486581; margin-bottom: 20px; font-size: 14px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 24px; }}
  .kpi {{ background: #fff; border: 1px solid #d9e2ec; border-radius: 8px; padding: 14px; }}
  .kpi .num {{ font-size: 26px; font-weight: 700; color: #102a43; }}
  .kpi.alert-p1 .num {{ color: #c81e1e; }}
  .kpi.alert-p2 .num {{ color: #c05621; }}
  .kpi .lbl {{ font-size: 12px; color: #627d98; margin-top: 4px; }}
  .card {{ background: #fff; border: 1px solid #d9e2ec; border-radius: 10px; padding: 18px; margin-bottom: 22px; overflow-x: auto; }}
  h2 {{ margin: 0 0 12px; font-size: 18px; color: #102a43; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
  th, td {{ border-bottom: 1px solid #e4e7eb; padding: 10px 8px; text-align: left; vertical-align: top; }}
  th {{ background: #f0f4f8; color: #243b53; font-weight: 600; }}
  .badge {{ display: inline-block; padding: 3px 8px; border-radius: 999px; font-weight: 700; font-size: 12px; }}
  .badge.p1 {{ background: #fde8e8; color: #c81e1e; }}
  .badge.p2 {{ background: #feecdc; color: #b43403; }}
  .badge.p3 {{ background: #e1effe; color: #1e429f; }}
  .btn {{ display: inline-block; margin: 2px 4px 2px 0; padding: 4px 8px; background: #1e3a5f; color: #fff; text-decoration: none; border-radius: 5px; font-size: 12px; }}
  .btn:hover {{ background: #2c5282; }}
  .warn-tag {{ display: inline-block; margin-top: 4px; padding: 2px 6px; background: #fde8e8; color: #9b1c1c; border-radius: 4px; font-size: 11.5px; font-weight: 600; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="unsigned-banner">⚠️ {esc(UNSIGNED_BANNER)} — Trạng thái: {esc(ws.get_discovery_state().value)} · Revision {rev_num} ({esc(rev_id)})</div>
  <h1>{esc(title)}</h1>
  <div class="sub"><strong>Câu hỏi nghiên cứu:</strong> {esc(question)} · <strong>Thư mục thả PDF bổ sung:</strong> <code>{esc(str(ws.workspace_dir / 'inbox'))}</code></div>

  <div class="kpis">
    <div class="kpi"><div class="num">{prisma_dict['records_identified']}</div><div class="lbl">Tổng bản ghi phát hiện</div></div>
    <div class="kpi"><div class="num">{len(papers)}</div><div class="lbl">Số bài sau loại trùng</div></div>
    <div class="kpi"><div class="num">{eligible_cnt}</div><div class="lbl">Số bài phù hợp / giữ lại</div></div>
    <div class="kpi"><div class="num">{l4_cnt}</div><div class="lbl">Đã có toàn văn hợp lệ (L4)</div></div>
    <div class="kpi"><div class="num">{len(missing)}</div><div class="lbl">Chưa có toàn văn</div></div>
    <div class="kpi alert-p1"><div class="num">{p1_missing}</div><div class="lbl">🔴 P1 bắt buộc đọc còn thiếu</div></div>
    <div class="kpi alert-p2"><div class="num">{p2_missing}</div><div class="lbl">🟠 P2 quan trọng còn thiếu</div></div>
    <div class="kpi"><div class="num">{len(warn_papers)}</div><div class="lbl">Bài có cảnh báo xác minh/rút bài</div></div>
  </div>

  <div class="card">
    <h2>1. Đóng góp theo từng nguồn thu thập (Provider Provenance)</h2>
    <table>
      <thead><tr><th>Nguồn</th><th>Số bài phát hiện</th><th>Tìm thấy duy nhất</th><th>P1 duy nhất</th><th>Có toàn văn L4</th><th>Lệch / Chưa xác minh</th></tr></thead>
      <tbody>{prov_rows_html or '<tr><td colspan="6">Chưa có dữ liệu nguồn.</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>2. Danh sách Tài liệu Cần Bổ Sung PDF Toàn Văn (Sắp xếp P1 lên đầu)</h2>
    <p><small>Sau khi tải PDF hợp pháp từ tài khoản thư viện/nhà xuất bản, thả các tệp PDF vào thư mục <code>inbox/</code> rồi chạy <code>medlit import-pdfs --workspace "{esc(str(ws.workspace_dir))}"</code>.</small></p>
    <table>
      <thead><tr><th>Ưu tiên</th><th>Tài liệu</th><th>Định danh &amp; Mức truy cập</th><th>Lý do xếp hạng</th><th>Lý do chưa có PDF</th><th>Truy cập</th></tr></thead>
      <tbody>{"".join(missing_rows_html) or '<tr><td colspan="6">Tất cả bài giữ lại đã có toàn văn L4!</td></tr>'}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>3. Mẫu Kiểm toán Ngẫu nhiên 10% Bài Bị Loại (PRISMA Exclusion Audit Sample — {len(audit_samples)} bài)</h2>
    <table>
      <thead><tr><th>Paper ID</th><th>Tiêu đề</th><th>Mã loại trừ</th><th>Lý giải</th></tr></thead>
      <tbody>{audit_rows_html or '<tr><td colspan="4">Chưa có bài bị loại.</td></tr>'}</tbody>
    </table>
  </div>
</div>
</body>
</html>
"""
    html_path.write_text(page_html, encoding="utf-8")
