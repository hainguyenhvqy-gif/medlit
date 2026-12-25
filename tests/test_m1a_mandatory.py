"""Comprehensive mandatory automated test suite for MedLit Milestone 1a (Spec v4.1)."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import zipfile
from pathlib import Path

import pymupdf as fitz
from openpyxl import load_workbook
import pytest

from medlit.acquisition.deduplicator import merge_candidates_into_workspace
from medlit.acquisition.pdf_validator import (
    import_pdfs_from_directory,
    inspect_jats_xml_tables,
)
from medlit.acquisition.report_importer import (
    RawCandidateReference,
    import_bibliographic_file,
    import_research_report,
)
from medlit.acquisition.screening import (
    apply_screening_batch,
    evaluate_external_gold_recall,
    record_fulltext_screening_consent,
)
from medlit.domain.enums import (
    ActorType,
    DiscoveryState,
    EvidenceAccessLevel,
    IntegrityFlag,
    MetadataVerificationStatus,
    PriorityTier,
    ScreeningDecision,
    ScreeningStage,
    SignatureStatus,
    TableStructureStatus,
)
from medlit.domain.models import (
    UNSIGNED_BANNER,
    CorpusApprovalConsents,
    CorpusManifest,
    PrismaCounts,
)
from medlit.domain.state_machine import StateTransitionError
from medlit.integrations.paper_search_adapter import (
    SciHubForbiddenError,
    inspect_crossref_work_payload,
    safe_download_with_fallback,
)
from medlit.integrations.zotero_bridge import ZoteroLocalBridge
from medlit.interfaces.cli import main as cli_main
from medlit.interfaces.skill_installer import install_global_skill, run_skill_doctor
from medlit.outputs.missing_exporter import export_missing_and_prisma_bundle
from medlit.storage.database import (
    DuplicateWorkspaceUuidError,
    MedLitWorkspace,
    SyncConflictError,
)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "medlit_home"
    db_root = tmp_path / "local_db_root"
    monkeypatch.setenv("MEDLIT_HOME", str(home))
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(db_root))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_alpha")
    return {"tmp": tmp_path, "home": home, "db_root": db_root}


def _make_real_pdf_bytes(title: str, doi: str, pages: int = 3, body_repeat: int = 8) -> bytes:
    doc = fitz.open()
    try:
        for pno in range(pages):
            page = doc.new_page()
            header = f"{title}\nDOI: {doi}\nPage {pno + 1}\n\n"
            body = (
                "Methods and Results: Pre-treatment 18F-FDG PET/CT metabolic tumor volume (MTV) "
                "and total lesion glycolysis (TLG) predicted overall survival in esophageal squamous cell carcinoma. "
            ) * body_repeat
            rc = page.insert_textbox(fitz.Rect(40, 40, 550, 780), header + body, fontsize=10)
            assert rc >= 0, "insert_textbox overflowed page rect in test helper"
        return doc.tobytes()
    finally:
        doc.close()


# ----------------------------------------------------------------------
# 1. Sci-Hub Permanent Kill-Switch Tests
# ----------------------------------------------------------------------


def test_scihub_is_permanently_poisoned_and_never_called(tmp_path: Path) -> None:
    from paper_search_mcp import server as ps_server
    from paper_search_mcp.academic_platforms.sci_hub import SciHubFetcher

    with pytest.raises(SciHubForbiddenError):
        SciHubFetcher()

    if hasattr(ps_server, "download_scihub"):
        fn = getattr(ps_server, "download_scihub")
        with pytest.raises(SciHubForbiddenError):
            fn("10.1000/test")

    with pytest.raises(SciHubForbiddenError):
        safe_download_with_fallback(
            source="crossref",
            paper_id="10.1000/nonexistent_paywalled_work",
            doi="10.1000/nonexistent_paywalled_work",
            save_dir=tmp_path,
            use_scihub=True,
        )


# ----------------------------------------------------------------------
# 2. Crossref `updated-by` Retraction & Correction Detection
# ----------------------------------------------------------------------


def test_crossref_updated_by_detects_retraction_on_original_article() -> None:
    # Original paper carries `updated-by`, NOT `update-to`
    original_work_payload = {
        "DOI": "10.1007/s00259-021-09999-x",
        "title": ["Metabolic tumor volume in esophageal cancer"],
        "container-title": ["European Journal of Nuclear Medicine and Molecular Imaging"],
        "published-print": {"date-parts": [[2021, 5, 1]]},
        "author": [{"family": "Tanaka", "given": "Kenji"}],
        "updated-by": [
            {
                "DOI": "10.1007/s00259-023-08888-z",
                "type": "retraction",
                "updated-type": "retraction",
            }
        ],
    }
    parsed = inspect_crossref_work_payload(original_work_payload)
    assert IntegrityFlag.RETRACTED in parsed["integrity_flags"]
    assert parsed["updates"][0]["direction"] == "updated-by"
    assert parsed["updates"][0]["doi"] == "10.1007/s00259-023-08888-z"

    correction_payload = {
        "DOI": "10.1007/s00259-022-01111-a",
        "title": ["Another PET/CT study"],
        "updated-by": [{"DOI": "10.1007/s00259-022-01112-b", "type": "correction"}],
    }
    parsed_corr = inspect_crossref_work_payload(correction_payload)
    assert IntegrityFlag.HAS_CORRECTION in parsed_corr["integrity_flags"]
    assert IntegrityFlag.RETRACTED not in parsed_corr["integrity_flags"]


# ----------------------------------------------------------------------
# 3. Universal Importer: .md, .docx (hidden XML hyperlinks), .pdf (link annotations), .ris, .nbib
# ----------------------------------------------------------------------


def test_universal_importer_five_formats(tmp_path: Path) -> None:
    # 3a. Markdown Deep Research report
    md_file = tmp_path / "chatgpt_report.md"
    md_file.write_text(
        "# Deep Research Report\n"
        "- Pre-treatment MTV independently predicts overall survival in ESCC across multiple cohorts.\n"
        "- Combining MTV with L3 skeletal muscle index (SMI) remains an underexplored prognostic gap.\n\n"
        "## BẢNG NGUỒN TÀI LIỆU CHUẨN\n"
        "| STT | Title | First Author | Year | Journal | Study Type | DOI | PMID | Direct URL |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| 1 | Prognostic value of MTV in esophageal squamous cell carcinoma | Hong | 2022 | J Nucl Med | Cohort | 10.2967/jnumed.121.263001 | 35115367 | https://pubmed.ncbi.nlm.nih.gov/35115367/?utm_source=chatgpt.com |\n",
        encoding="utf-8",
    )
    rep_md = import_research_report(md_file, source_tool="chatgpt")
    assert len(rep_md.candidates) >= 1
    assert rep_md.candidates[0].doi == "10.2967/jnumed.121.263001"
    assert rep_md.candidates[0].pmid == "35115367"
    assert "utm_source" not in rep_md.candidates[0].url
    assert len(rep_md.discovery_claims) == 2

    # 3b. DOCX with hidden OOXML w:hyperlink (visible text lacks DOI/PMID!)
    docx_file = tmp_path / "gemini_report.docx"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/_rels/document.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            'Target="https://link.springer.com/article/10.1007/s00259-023-06123-4?utm_source=chatgpt.com" TargetMode="External"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            'Target="https://www.sciencedirect.com/science/article/pii/S0167814023001234" TargetMode="External"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            "<w:body>"
            "<w:p><w:r><w:t>Total lesion glycolysis study in ESCC (2023) </w:t></w:r>"
            '<w:hyperlink r:id="rId1"><w:r><w:t>[Springer Source]</w:t></w:r></w:hyperlink></w:p>'
            "<w:p><w:r><w:t>Radiotherapy oncology volumetric PET study (2023) </w:t></w:r>"
            '<w:hyperlink r:id="rId2"><w:r><w:t>[ScienceDirect]</w:t></w:r></w:hyperlink></w:p>'
            "</w:body></w:document>",
        )
    docx_file.write_bytes(buf.getvalue())
    rep_docx = import_research_report(docx_file, source_tool="gemini")
    dois = {c.doi for c in rep_docx.candidates if c.doi}
    piis = {c.pii for c in rep_docx.candidates if c.pii}
    assert "10.1007/s00259-023-06123-4" in dois
    assert "S0167814023001234" in piis

    # 3c. PDF report with URI link annotations
    pdf_rep_file = tmp_path / "exported_report.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 80), "Key multicenter esophageal PET/CT cohort study [PubMed Link]")
    page.insert_link(
        {
            "kind": fitz.LINK_URI,
            "from": fitz.Rect(50, 65, 380, 90),
            "uri": "https://pubmed.ncbi.nlm.nih.gov/36987654/",
        }
    )
    pdf_rep_file.write_bytes(doc.tobytes())
    doc.close()
    rep_pdf = import_research_report(pdf_rep_file, source_tool="chatgpt")
    assert any(c.pmid == "36987654" for c in rep_pdf.candidates)

    # 3d. RIS bibliographic file (Embase/Scopus style)
    ris_file = tmp_path / "embase_export.ris"
    ris_file.write_text(
        "TY  - JOUR\n"
        "TI  - Metabolic tumor volume and total lesion glycolysis in esophageal cancer\n"
        "AU  - Takahashi, M.\n"
        "PY  - 2024\n"
        "JO  - Annals of Nuclear Medicine\n"
        "DO  - 10.1007/s12149-024-01900-1\n"
        "ER  - \n",
        encoding="utf-8",
    )
    ris_cands = import_bibliographic_file(ris_file)
    assert len(ris_cands) == 1
    assert ris_cands[0].doi == "10.1007/s12149-024-01900-1"

    # 3e. NBIB PubMed MEDLINE file (including Retracted Publication type)
    nbib_file = tmp_path / "pubmed_export.nbib"
    nbib_file.write_text(
        "PMID- 34001122\n"
        "PMC - PMC8123456\n"
        "DP  - 2021 Jun\n"
        "TI  - Pretreatment FDG-PET volumetric parameters in thoracic esophageal squamous\n"
        "      cell carcinoma.\n"
        "FAU - Sato, Hiroki\n"
        "JT  - Clinical Nuclear Medicine\n"
        "LID - 10.1097/RLU.0000000000003600 [doi]\n"
        "PT  - Journal Article\n"
        "PT  - Retracted Publication\n",
        encoding="utf-8",
    )
    nbib_cands = import_bibliographic_file(nbib_file)
    assert len(nbib_cands) == 1
    assert nbib_cands[0].pmid == "34001122"
    assert nbib_cands[0].pmcid == "PMC8123456"
    assert nbib_cands[0].doi == "10.1097/rlu.0000000000003600"
    assert nbib_cands[0].is_retracted_hint is True


# ----------------------------------------------------------------------
# 4. Multi-Machine Revision DAG: Fast-Forward vs Divergent SYNC_CONFLICT
# ----------------------------------------------------------------------


def test_multi_machine_fast_forward_and_divergent_sync_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared_onedrive_ws = tmp_path / "OneDrive" / "research" / "escc-pet"
    root_a = tmp_path / "local_A"
    root_b = tmp_path / "local_B"
    monkeypatch.setenv("MEDLIT_HOME", str(tmp_path / "home_shared_test"))

    # Step 1: Machine A initializes workspace (rev 1)
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(root_a))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_A")
    ws_a = MedLitWorkspace.init_workspace(
        shared_onedrive_ws, slug="escc-pet", title="ESCC PET Study"
    )
    rev_a1, _ = ws_a.get_head_revision()
    assert rev_a1 == 1
    ws_a.close()

    # Step 2: Machine B opens synced folder (restores rev 1 into root_B)
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(root_b))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_B")
    ws_b = MedLitWorkspace.open_workspace(shared_onedrive_ws)
    assert ws_b.get_head_revision()[0] == 1
    ws_b.close()

    # Step 3: Machine A saves protocol (advances to rev 2)
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(root_a))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_A")
    ws_a = MedLitWorkspace.open_workspace(shared_onedrive_ws)
    ws_a.save_protocol({"research_question": "MTV and TLG in ESCC?"})
    assert ws_a.get_head_revision()[0] == 2
    ws_a.close()

    # Step 4: Machine B (still untouched at rev 1 locally) opens -> MUST fast-forward to rev 2!
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(root_b))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_B")
    ws_b = MedLitWorkspace.open_workspace(shared_onedrive_ws)
    assert ws_b.get_head_revision()[0] == 2
    assert ws_b.get_active_protocol() is not None
    ws_b.close()

    # Step 5: Simulate offline split-brain (Machine A & Machine B both branch off rev 2 before OneDrive syncs)
    # Hide Machine A's rev 3 backup temporarily while Machine B writes its own rev 3 from rev 2
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(root_a))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_A")
    ws_a = MedLitWorkspace.open_workspace(shared_onedrive_ws)
    merge_candidates_into_workspace(
        ws_a,
        [RawCandidateReference(title="Paper from Machine A", doi="10.1000/a1", year=2024)],
    )
    ws_a.close()

    rev3_a_files = list((shared_onedrive_ws / "backups").glob("rev-0003-*-machine_A.sqlite"))
    assert len(rev3_a_files) == 1
    parked = tmp_path / rev3_a_files[0].name
    shutil.move(str(rev3_a_files[0]), str(parked))

    # Machine B writes its own rev 3 branching from rev 2
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(root_b))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_B")
    ws_b = MedLitWorkspace.open_workspace(shared_onedrive_ws)
    merge_candidates_into_workspace(
        ws_b,
        [RawCandidateReference(title="Paper from Machine B", doi="10.1000/b1", year=2024)],
    )
    ws_b.close()

    # OneDrive now delivers Machine A's rev-0003 file alongside Machine B's rev-0003 file!
    shutil.move(str(parked), str(shared_onedrive_ws / "backups" / parked.name))

    # Opening on EITHER machine MUST stop with SyncConflictError and preserve both backup files!
    with pytest.raises(SyncConflictError, match="SYNC_CONFLICT"):
        MedLitWorkspace.open_workspace(shared_onedrive_ws)
    assert len(list((shared_onedrive_ws / "backups").glob("rev-0003-*.sqlite"))) == 2


# ----------------------------------------------------------------------
# 5. Cloned Directory Same-Machine `workspace_uuid` Collision & Path Relocation Recovery
# ----------------------------------------------------------------------


def test_duplicate_workspace_uuid_blocked_and_recovery_on_new_path(
    isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = isolated_env["tmp"]
    ws_orig = tmp_path / "project_1" / "research" / "topic"
    ws = MedLitWorkspace.init_workspace(ws_orig, slug="topic", title="Original Topic")
    ws.save_protocol({"research_question": "Original question?"})
    pdf_bytes = _make_real_pdf_bytes("Test ESCC Paper", "10.1000/escc.1")
    src_pdf = tmp_path / "local_vn.pdf"
    src_pdf.write_bytes(pdf_bytes)
    ws.register_local_non_doi_paper(
        title="Nghiên cứu PET/CT ung thư thực quản tại Việt Nam",
        authors=["Nguyễn Văn A"],
        year=2025,
        journal="Tạp chí Y học Việt Nam",
        source_file=src_pdf,
    )
    ws.close()

    # Case A: Copy directory while original still exists -> MUST block with DuplicateWorkspaceUuidError
    ws_clone = tmp_path / "project_1_copy" / "research" / "topic"
    shutil.copytree(ws_orig, ws_clone)
    with pytest.raises(DuplicateWorkspaceUuidError, match="DUPLICATE_WORKSPACE_UUID"):
        MedLitWorkspace.open_workspace(ws_clone)

    # Forking the clone resolves collision cleanly into a separate DB slot
    forked = MedLitWorkspace.fork_cloned_workspace(ws_clone)
    assert forked.workspace_uuid != json.loads((ws_orig / "workspace.json").read_text())["workspace_uuid"]
    assert len(forked.list_papers()) == 1
    forked.close()

    # Case B: Move workspace to brand-new path AND wipe local DB root completely -> 100% recovery!
    moved_ws = tmp_path / "brand_new_machine_folder" / "topic"
    shutil.move(str(ws_orig), str(moved_ws))
    fresh_db_root = tmp_path / "completely_empty_local_db_root"
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(fresh_db_root))

    recovered = MedLitWorkspace.open_workspace(moved_ws)
    try:
        assert recovered.get_active_protocol() is not None
        papers = recovered.list_papers()
        assert len(papers) == 1
        assets = recovered.list_assets(papers[0].paper_id)
        assert len(assets) == 1
        assert recovered.vault.verify_integrity(assets[0].relative_path, assets[0].sha256)
    finally:
        recovered.close()


# ----------------------------------------------------------------------
# 6. Guardrails: Full Prompt Storage, Consent Gate, Unsigned Manifest Lock, JATS, Zotero, PDF Mismatch & Cohort Safety
# ----------------------------------------------------------------------


def test_guardrails_prompts_consent_unsigned_manifest_jats_zotero_and_pdf_matching(
    isolated_env: dict[str, Path],
) -> None:
    tmp_path = isolated_env["tmp"]

    # 6a. Unsigned CorpusManifest cannot enable AI analysis or NotebookLM upload
    with pytest.raises(ValueError, match="Unsigned manifests must keep"):
        CorpusManifest(
            manifest_version=1,
            workspace_uuid="u1",
            machine_id="m1",
            protocol_version=1,
            prisma_counts=PrismaCounts(),
            consents=CorpusApprovalConsents(
                approve_corpus_selection=True,
                allow_ai_deep_analysis=True,
                allow_notebooklm_upload=False,
            ),
            signature_status=SignatureStatus.UNSIGNED_AGENT_RELAY,
        )

    # 6b. JATS XML table ambiguity check (flat grid vs colspan/mid-tbody subheaders)
    flat_jats = (
        b"<article><body><p>" + (b"Clinical text. " * 50) + b"</p>"
        b'<table-wrap id="T1"><table><thead><tr><th>Variable</th><th>HR</th><th>p</th></tr></thead>'
        b"<tbody><tr><td>MTV</td><td>2.31</td><td>0.004</td></tr></tbody></table></table-wrap></body></article>"
    )
    ok_flat, st_flat, _ = inspect_jats_xml_tables(flat_jats)
    assert ok_flat is True
    assert st_flat == TableStructureStatus.CLEAN_FLAT_GRID

    complex_jats = (
        b"<article><body><p>" + (b"Clinical text. " * 50) + b"</p>"
        b'<table-wrap id="T2"><table><thead><tr><th colspan="2">Univariate</th><th colspan="2">Multivariate</th></tr></thead>'
        b"<tbody><tr><td>MTV</td><td>2.5</td><td>1.9</td><td>0.02</td></tr></tbody></table></table-wrap></body></article>"
    )
    ok_cmp, st_cmp, _ = inspect_jats_xml_tables(complex_jats)
    assert ok_cmp is True
    assert st_cmp == TableStructureStatus.REQUIRES_HUMAN_REVIEW

    # 6c. Zotero Copy-Bridge (copies zotero.sqlite to temp dir, rescues matching PDF)
    fake_zotero = tmp_path / "Zotero"
    (fake_zotero / "storage" / "ABCD1234").mkdir(parents=True)
    zotero_pdf_bytes = _make_real_pdf_bytes(
        "Prognostic value of pretreatment MTV in esophageal cancer",
        "10.2967/jnumed.2024.001",
    )
    (fake_zotero / "storage" / "ABCD1234" / "paper.pdf").write_bytes(zotero_pdf_bytes)
    zdb = sqlite3.connect(fake_zotero / "zotero.sqlite")
    zdb.executescript(
        """
        CREATE TABLE deletedItems (itemID INT PRIMARY KEY);
        CREATE TABLE items (itemID INT PRIMARY KEY, key TEXT);
        CREATE TABLE itemAttachments (itemID INT PRIMARY KEY, parentItemID INT, contentType TEXT, path TEXT);
        CREATE TABLE fields (fieldID INT PRIMARY KEY, fieldName TEXT);
        CREATE TABLE itemDataValues (valueID INT PRIMARY KEY, value TEXT);
        CREATE TABLE itemData (itemID INT, fieldID INT, valueID INT);
        INSERT INTO items VALUES (1, 'PARENT01'), (2, 'ABCD1234');
        INSERT INTO itemAttachments VALUES (2, 1, 'application/pdf', 'storage:paper.pdf');
        INSERT INTO fields VALUES (10, 'title'), (11, 'DOI');
        INSERT INTO itemDataValues VALUES (100, 'Prognostic value of pretreatment MTV in esophageal cancer'), (101, '10.2967/jnumed.2024.001');
        INSERT INTO itemData VALUES (1, 10, 100), (1, 11, 101);
        """
    )
    zdb.close()

    bridge = ZoteroLocalBridge(fake_zotero)
    z_idx = bridge.build_local_pdf_index()
    assert len(z_idx) == 1
    assert ZoteroLocalBridge.match_paper(z_idx, doi="10.2967/jnumed.2024.001", pmid=None, title="") is not None

    # 6d. Workspace screening prompt storage, cohort separation (0 false merges), PDF mismatch detection & consent gate
    ws_dir = tmp_path / "ws_guard"
    ws = MedLitWorkspace.init_workspace(ws_dir, slug="ws-guard", title="Guardrail Test")
    try:
        ws.save_protocol({"research_question": "Does MTV predict survival in ESCC?"})

        # Two DIFFERENT papers from the SAME clinical trial cohort (NCT01234567) MUST NOT be merged!
        merge_candidates_into_workspace(
            ws,
            [
                RawCandidateReference(
                    title="Primary survival results of FDG-PET MTV in trial NCT01234567",
                    authors=["Kim JH"],
                    year=2023,
                    abstract="Patients in NCT01234567 underwent baseline FDG PET/CT before chemoradiotherapy.",
                    doi="10.1000/trial.primary",
                ),
                RawCandidateReference(
                    title="Secondary sarcopenia SMI analysis of FDG-PET in trial NCT01234567",
                    authors=["Kim JH"],
                    year=2024,
                    abstract="Subgroup analysis of NCT01234567 evaluating L3 SMI and TLG.",
                    doi="10.1000/trial.secondary",
                ),
            ],
            default_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
        )
        papers = ws.list_papers()
        assert len(papers) == 2, "Distinct papers sharing a cohort must NEVER be merged into one!"
        assert papers[0].cohort_cluster_id is not None
        assert papers[0].cohort_cluster_id == papers[1].cohort_cluster_id
        primary_paper = next(p for p in papers if p.doi == "10.1000/trial.primary")
        secondary_paper = next(p for p in papers if p.doi == "10.1000/trial.secondary")

        full_prompt_text = "FULL SYSTEM RUBRIC: Evaluate ESCC pre-treatment MTV/TLG prognostic eligibility..."
        scr_res = apply_screening_batch(
            ws,
            stage=ScreeningStage.TITLE_ABSTRACT,
            decisions=[
                {
                    "paper_id": primary_paper.paper_id,
                    "decision": "INCLUDED",
                    "priority": "P1",
                    "rationale": "Direct MTV OS primary endpoint.",
                },
                {
                    "paper_id": secondary_paper.paper_id,
                    "decision": "INCLUDED",
                    "priority": "P2",
                    "rationale": "SMI + TLG secondary analysis.",
                },
            ],
            actor_type=ActorType.MODEL,
            actor_id="test-model-v1",
            prompt_text=full_prompt_text,
        )
        stored_prompt = ws.get_prompt(scr_res["prompt_sha256"])
        assert stored_prompt is not None
        assert stored_prompt.prompt_text == full_prompt_text

        # Drop 1 matching PDF, 1 WRONG-DOI PDF, and 1 Editorial mentioning primary DOI with wrong title!
        inbox = ws_dir / "inbox"
        (inbox / "good_match.pdf").write_bytes(
            _make_real_pdf_bytes(primary_paper.title, "10.1000/trial.primary")
        )
        (inbox / "wrong_paper_dropped.pdf").write_bytes(
            _make_real_pdf_bytes("Unrelated breast cancer MRI study", "10.1000/totally.wrong.doi")
        )
        (inbox / "editorial_mentioning_doi.pdf").write_bytes(
            _make_real_pdf_bytes("Invited Commentary on Recent Oncology Trials", "10.1000/trial.secondary")
        )

        imp_res = import_pdfs_from_directory(ws, inbox)
        assert len(imp_res["attached"]) == 1
        assert imp_res["attached"][0]["paper_id"] == primary_paper.paper_id
        assert any(f["file"] == "editorial_mentioning_doi.pdf" for f in imp_res["flagged_low_confidence"])
        # Second paper MUST remain unattached (not L4)!
        p2_reloaded = ws.get_paper(secondary_paper.paper_id)
        assert p2_reloaded is not None
        assert p2_reloaded.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED

        # AI FULLTEXT_SCREENING must be blocked before user grants consent!
        with pytest.raises(StateTransitionError, match="consent"):
            apply_screening_batch(
                ws,
                stage=ScreeningStage.FULLTEXT,
                decisions=[
                    {
                        "paper_id": primary_paper.paper_id,
                        "decision": "INCLUDED",
                        "priority": "P1",
                        "rationale": "Confirmed in full text.",
                    }
                ],
                actor_type=ActorType.MODEL,
                actor_id="test-model-v1",
                prompt_text=full_prompt_text,
            )

        # Grant consent -> FULLTEXT_SCREENING succeeds!
        ws.transition_discovery_state(DiscoveryState.DOWNLOADING)
        ws.transition_discovery_state(DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT)
        record_fulltext_screening_consent(ws, allow_ai_read_fulltext=True)
        apply_screening_batch(
            ws,
            stage=ScreeningStage.FULLTEXT,
            decisions=[
                {
                    "paper_id": primary_paper.paper_id,
                    "decision": "INCLUDED",
                    "priority": "P1",
                    "rationale": "Confirmed full text multivariable HR.",
                }
            ],
            actor_type=ActorType.MODEL,
            actor_id="test-model-v1",
            prompt_text=full_prompt_text,
        )
        assert ws.get_discovery_state() == DiscoveryState.AWAITING_USER_REVIEW

        # Non-DOI local paper without existing file MUST fail
        with pytest.raises(ValueError, match="MUST attach an existing source file"):
            ws.register_local_non_doi_paper(
                title="Ghost Vietnamese Citation",
                authors=["Ghost"],
                year=2024,
                journal="None",
                source_file=tmp_path / "does_not_exist.pdf",
            )

        # Missing export must carry UNSIGNED banner and zero CorpusManifest files
        bundle = export_missing_and_prisma_bundle(ws)
        wb = load_workbook(bundle["xlsx_path"])
        assert UNSIGNED_BANNER in str(wb["Tai_Lieu_Can_Bo_Sung"]["A1"].value)
        assert UNSIGNED_BANNER in Path(bundle["html_path"]).read_text(encoding="utf-8")
        assert list((ws_dir / "manifests").glob("*.json")) == []

        # External gold recall evaluator measures both post_search_recall and post_screening_recall
        gold_file = tmp_path / "external_gold.json"
        gold_file.write_text(
            json.dumps(
                [
                    {"doi": "10.1000/trial.primary", "title": papers[0].title},
                    {"doi": "10.1000/trial.secondary", "title": papers[1].title},
                ]
            ),
            encoding="utf-8",
        )
        rec = evaluate_external_gold_recall(ws, gold_file)
        assert rec["post_search_recall"] == 1.0
        assert rec["post_screening_recall"] == 1.0
        assert rec["meets_95_percent_threshold"] is True
    finally:
        ws.close()


def test_skill_installer_and_doctor_in_isolated_home(isolated_env: dict[str, Path]) -> None:
    fake_home = isolated_env["tmp"] / "fake_user_home"
    (fake_home / ".codex").mkdir(parents=True)
    res = install_global_skill(home_dir=fake_home)
    assert "agents_open_standard" in res["installed_targets"]
    assert "antigravity_global" in res["installed_targets"]
    assert "claude_code" in res["installed_targets"]
    assert "codex_legacy" in res["installed_targets"]
    for path in res["installed_targets"].values():
        assert (Path(path).parent / "references/workflow.md").is_file()

    doc = run_skill_doctor(home_dir=fake_home)
    assert doc["scihub_kill_switch_active"] is True
    assert doc["all_installed_targets_discoverable"] is True
    assert cli_main(["skill", "doctor", "--json"]) == 0


def test_agent_safe_export_only_returns_shareable_sources(isolated_env, capsys):
    from medlit.domain.enums import AssetRole
    from medlit.domain.models import DocumentAsset, PaperRecord

    folder = isolated_env["tmp"] / "agent-export"
    ws = MedLitWorkspace.init_workspace(folder, slug="agent-export", title="Synthetic library research")
    ws.save_protocol({"research_question": "Do library reminders work?"})
    ws.transition_discovery_state(DiscoveryState.TITLE_ABSTRACT_SCREENING)
    for paper_id, share in (("shareable", True), ("private", False)):
        ws.save_paper(PaperRecord(
            paper_id=paper_id, title=f"Synthetic test paper {paper_id}",
            metadata_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
            evidence_access_level=EvidenceAccessLevel.L4_FULLTEXT_VALIDATED,
            screening_stage=ScreeningStage.TITLE_ABSTRACT, screening_decision=ScreeningDecision.INCLUDED,
            ai_cloud_permitted=share,
        ))
    with ws.conn:
        for i, role in enumerate((AssetRole.PRIMARY_FULLTEXT_PDF, AssetRole.SUPPLEMENTARY_FILE,
                                  AssetRole.JATS_FULLTEXT_XML)):
            digest, path, size = ws.vault.store_bytes(f"test file {i}".encode())
            ws.add_asset_no_export(DocumentAsset(asset_id=f"asset-{i}", paper_id="shareable", asset_role=role,
                                                relative_path=path, sha256=digest, byte_size=size))
            if i == 0:
                expected_path = path
            if i == 2:
                (folder / path).write_bytes(b"changed")
    ws.transition_discovery_state(DiscoveryState.DOWNLOADING)
    ws.transition_discovery_state(DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT)
    ws.close()

    args = ["list-for-screening", "--workspace", str(folder), "--agent-safe"]
    assert cli_main(["review", "--workspace", str(folder)]) == 0
    before = json.loads(capsys.readouterr().out)
    assert before["next_action"] == "ASK_USER_FOR_FULLTEXT_SCREENING_CONSENT"
    assert before["payload"]["counts"]["fulltext_shareable"] == 1
    assert before["payload"]["fulltext_consent"] is None
    assert cli_main(args + ["--stage", "FULLTEXT"]) != 0
    capsys.readouterr()
    assert cli_main(["consent-fulltext-screening", "--workspace", str(folder), "--allow", "true"]) == 0
    capsys.readouterr()
    assert cli_main(args + ["--stage", "FULLTEXT"]) == 0
    found = json.loads(capsys.readouterr().out)["payload"]["candidates"]
    assert [paper["paper_id"] for paper in found] == ["shareable"]
    assert found[0]["assets"] == [expected_path]
    assert cli_main(args + ["--stage", "TITLE_ABSTRACT", "--include-screened"]) == 0
    found = json.loads(capsys.readouterr().out)["payload"]["candidates"]
    assert [paper["paper_id"] for paper in found] == ["shareable"]
    assert found[0]["assets"] == []
    assert cli_main(["review", "--workspace", str(folder)]) == 0
    review = json.loads(capsys.readouterr().out)["payload"]
    assert review["counts"]["fulltext"] == 2
    assert review["counts"]["fulltext_shareable"] == 1
    assert "assets" not in review and review["missing"] == []


@pytest.mark.parametrize("has_fulltext", [True, False])
def test_missing_papers_before_consent(isolated_env, capsys, monkeypatch, has_fulltext):
    from medlit.acquisition import downloader
    from medlit.domain.models import PaperRecord

    folder = isolated_env["tmp"] / "pdf-review"
    ws = MedLitWorkspace.init_workspace(folder, slug="pdf-review", title="Synthetic review")
    ws.save_protocol({"research_question": "How should missing reports be handled?"})
    ws.transition_discovery_state(DiscoveryState.TITLE_ABSTRACT_SCREENING)
    for i in range(8):
        ws.save_paper(PaperRecord(
            paper_id=f"paper{i}", title=f"Trial {i}", authors=["Lee"], year=2020 + i,
            priority=PriorityTier.P1 if i in (1, 2) else PriorityTier.P3,
            abstract="Abstract only" if i else "", pmid=str(10000 + i),
            doi=f"10.1000/trial.{i}" if i in (2, 6) else None, priority_rationale="Relevant outcome",
            metadata_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
            screening_stage=ScreeningStage.TITLE_ABSTRACT,
            screening_decision=ScreeningDecision.EXCLUDED if i == 7 else ScreeningDecision.INCLUDED,
        ))
    if has_fulltext:
        ws.save_paper(PaperRecord(
            paper_id="complete", title="Article with full text",
            metadata_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
            evidence_access_level=EvidenceAccessLevel.L4_FULLTEXT_VALIDATED,
            screening_stage=ScreeningStage.TITLE_ABSTRACT, screening_decision=ScreeningDecision.INCLUDED,
        ))
    ws.close()
    monkeypatch.setattr(downloader, "_try_resolve_pmcid_via_europepmc", lambda *args: [])
    monkeypatch.setattr(downloader, "_try_fetch_legal_oa_pdf", lambda *args, **kwargs: False)

    def run(cmd, *flags, success=True):
        rc = cli_main([cmd, "--workspace", str(folder), *flags, "--json"])
        result = json.loads(capsys.readouterr().out)
        assert (rc == 0) == success, result
        return result

    fetched = run("download")
    assert fetched["ask_user"] is None
    assert fetched["next_action"] == "REVIEW_MISSING_PDFS"
    assert fetched["next_argv"][1] == "review"
    assert run("status")["next_action"] == "REVIEW_MISSING_PDFS"
    preview = run("review", "--limit", "5")
    assert preview["payload"]["missing_truncated"]
    assert len(preview["payload"]["missing"]) == 5
    assert preview["ask_user"] is None
    review = run("review")
    assert review["next_action"] == "AWAIT_USER_PDF_DECISION"
    assert review["ask_user"] and review["next_argv"] == []
    payload = review["payload"]
    assert payload["counts"]["pending_pdf"] == 7
    assert payload["counts"]["pending_with_abstract"] == 6
    assert payload["counts"]["pending_without_abstract"] == 1
    assert payload["pending_by_priority"] == {"P1": 2, "P2": 0, "P3": 5, "P4": 0}
    assert not payload["missing_truncated"]
    rows = payload["missing"]
    assert [p["number"] for p in rows] == list(range(1, 8))
    assert [p["paper_id"] for p in rows] == ["paper2", "paper1", "paper6", "paper5", "paper4", "paper3", "paper0"]
    assert rows[0]["link"] == "https://doi.org/10.1000/trial.2"
    assert rows[1]["link"] == "https://pubmed.ncbi.nlm.nih.gov/10001/"
    assert all(p["reason"] and "abstract" not in p and "assets" not in p for p in rows)
    assert set(payload["exports"]) == {"excel", "dashboard"}

    proceed = run("review", "--proceed-with-available")
    assert proceed["next_action"] == (
        "ASK_USER_FOR_FULLTEXT_SCREENING_CONSENT" if has_fulltext else "HUMAN_REVIEW_SOURCES"
    )
    assert proceed["revision_id"] == fetched["revision_id"]
    assert proceed["payload"]["fulltext_consent"] is None
    assert proceed["payload"]["missing"] == rows
    run("list-for-screening", "--stage", "FULLTEXT", "--agent-safe", success=False)

    resolution = ["--p1-resolution", "ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION"]
    run("override-paper", "--paper-id", "paper0", *resolution, success=False)
    run("override-paper", "--paper-id", rows[0]["paper_id"], *resolution)
    updated = run("review")["payload"]
    assert updated["counts"]["kept_as_abstract"] == 1
    assert updated["counts"]["pending_pdf"] == 6
    assert updated["missing"][0]["paper_id"] == "paper1"
    assert all(p["paper_id"] != "paper2" for p in updated["missing"])

    pdf = folder / "inbox" / "provided.pdf"
    pdf.write_bytes(_make_real_pdf_bytes("Trial 6", "10.1000/trial.6"))
    imported = run("import-pdfs", "--file", str(pdf))
    assert imported["payload"]["import_result"]["attached"][0]["paper_id"] == "paper6"
    assert imported["next_action"] == "REVIEW_MISSING_PDFS"
    after = run("review")
    assert after["next_action"] == "AWAIT_USER_PDF_DECISION"
    assert after["payload"]["counts"]["fulltext"] == 1 + int(has_fulltext)
    assert after["payload"]["counts"]["pending_pdf"] == 5
    assert after["payload"]["fulltext_consent"] is None
    assert all(p["paper_id"] != "paper6" for p in after["payload"]["missing"])
    assert run("review", "--proceed-with-available")["next_action"] == "ASK_USER_FOR_FULLTEXT_SCREENING_CONSENT"
    assert run("consent-fulltext-screening", "--allow", "false")["next_action"] == "HUMAN_REVIEW_SOURCES"
    assert run("review")["payload"]["fulltext_consent"] is False


def test_cli_config_prompt_pack_and_agent_relay_override(isolated_env: dict[str, Path]) -> None:
    tmp_path = isolated_env["tmp"]
    assert (
        cli_main(
            [
                "config",
                "--unpaywall-email",
                "researcher@example.org",
                "--openalex-key",
                "oa_test_key",
                "--semantic-scholar-key",
                "s2_test_key",
                "--json",
            ]
        )
        == 0
    )
    from medlit.storage.user_config import UserConfig

    cfg = UserConfig.load()
    assert cfg.unpaywall_email == "researcher@example.org"
    assert cfg.openalex_api_key == "oa_test_key"
    assert cfg.semantic_scholar_api_key == "s2_test_key"

    ws_dir = tmp_path / "ws_cli_smoke"
    assert (
        cli_main(
            [
                "init",
                "--workspace",
                str(ws_dir),
                "--slug",
                "cli-smoke",
                "--title",
                "CLI Smoke Topic",
                "--json",
            ]
        )
        == 0
    )
    assert cli_main(["prompt-pack", "--workspace", str(ws_dir), "--json"]) == 0
    pack_md = ws_dir / "outputs" / "deep_research_prompt_pack.md"
    assert pack_md.is_file()
    assert "BẢNG NGUỒN TÀI LIỆU CHUẨN" in pack_md.read_text(encoding="utf-8")
