"""Unified MedLit CLI (Milestone 1a) emitting standardized JSON State Envelopes."""

from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
from urllib.parse import quote
import socket
import sys
import threading
import webbrowser
from typing import Any

from ..acquisition.corpus_manager import list_corpus_versions, verify_all_workspace_signatures
from ..acquisition.deduplicator import merge_candidates_into_workspace
from ..acquisition.downloader import fetch_legal_fulltexts_for_workspace
from ..acquisition.pdf_validator import import_pdfs_from_directory
from ..acquisition.prompt_builder import build_prompt_pack, write_prompt_pack_files
from ..acquisition.report_importer import import_bibliographic_file, import_research_report
from ..acquisition.screening import (
    apply_screening_batch,
    estimate_screening_tokens,
    evaluate_external_gold_recall,
    record_fulltext_screening_consent,
)
from ..domain.enums import (
    ActorType,
    AssetRole,
    DiscoveryState,
    EnvelopeState,
    EvidenceAccessLevel,
    ExclusionReasonCode,
    IntegrityFlag,
    MetadataVerificationStatus,
    P1MissingResolution,
    PriorityTier,
    ScreeningDecision,
    ScreeningStage,
)
from ..domain.models import UNSIGNED_BANNER, CliStateEnvelope, PaperRecord
from ..domain.state_machine import StateTransitionError, unresolved_p1_papers
from ..integrations.paper_search_adapter import (
    search_pubmed_eutilities_structured,
    search_via_paper_search_mcp,
    verify_and_enrich_workspace_papers,
)
from ..outputs.bib_exporter import export_bibtex_and_ris
from ..outputs.missing_exporter import export_missing_and_prisma_bundle, missing_sort_key
from ..security.signing import generate_researcher_keypair, get_researcher_key_info
from ..storage.database import (
    DuplicateWorkspaceUuidError,
    MedLitWorkspace,
    SyncConflictError,
)
from ..storage.user_config import UserConfig, get_machine_id, get_projects_root, project_directory
from .skill_installer import install_global_skill, run_skill_doctor


def _agent_source_paths(ws, paper) -> list[str]:
    vault = (ws.workspace_dir / "vault").resolve()
    if vault.parent != ws.workspace_dir:
        return []
    paths = []
    for asset in ws.list_assets(paper.paper_id):
        if asset.asset_role not in {AssetRole.PRIMARY_FULLTEXT_PDF, AssetRole.JATS_FULLTEXT_XML}:
            continue
        if asset.is_scanned_or_low_text:
            continue
        try:
            path = ws.vault.resolve_relative(asset.relative_path)
            if ws.vault.is_asset_location(path) and ws.vault.verify_integrity(asset.relative_path, asset.sha256):
                paths.append(path.relative_to(ws.workspace_dir).as_posix())
        except (OSError, ValueError):
            continue
    return paths


def _needs_pdf(p: PaperRecord) -> bool:
    return (
        p.screening_decision == ScreeningDecision.INCLUDED
        and p.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        and p.p1_missing_resolution != P1MissingResolution.ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION
    )


def _shareable_fulltext(p: PaperRecord) -> bool:
    from .ai_jobs import allowed

    return (
        p.screening_decision == ScreeningDecision.INCLUDED
        and p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        and allowed(p)
        and p.metadata_verification_status == MetadataVerificationStatus.VERIFIED_ACADEMIC
        and not {IntegrityFlag.RETRACTED, IntegrityFlag.EXPRESSION_OF_CONCERN}.intersection(p.integrity_flags)
    )


def _review_payload(ws: MedLitWorkspace, limit: int | None) -> dict[str, Any]:
    papers = ws.list_papers()
    retained = [p for p in papers if p.screening_decision == ScreeningDecision.INCLUDED]
    full = [p for p in retained if p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED]
    missing = [p for p in retained if p.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED]
    pending = [p for p in missing if _needs_pdf(p)]
    pending.sort(key=missing_sort_key)
    with_abstract = sum(bool(p.abstract.strip()) for p in pending)
    rows = []
    for number, p in enumerate(pending[:limit], 1):
        link = None
        pmc = f"https://pmc.ncbi.nlm.nih.gov/articles/{p.pmcid}/" if (
            p.pmcid and p.pmcid.startswith("PMC") and p.pmcid[3:].isdigit()
        ) else None
        if p.doi and p.doi.startswith("10.") and "/" in p.doi:
            link = "https://doi.org/" + quote(p.doi, safe="/")
        elif p.pmid and p.pmid.isdigit():
            link = f"https://pubmed.ncbi.nlm.nih.gov/{p.pmid}/"
        rows.append({
            "number": number, "first_author": p.authors[0] if p.authors else "",
            "pmid": p.pmid, "pmc_link": pmc, "integrity_flags": [f.value for f in p.integrity_flags],
            "paper_id": p.paper_id, "title": p.title, "year": p.year,
            "priority": p.effective_priority.value, "link": link or pmc, "doi": p.doi,
            "download_status": p.download_status.value,
            "metadata_status": p.metadata_verification_status.value,
            "has_abstract": bool(p.abstract.strip()), "reason": p.priority_rationale or p.screening_reason,
        })
    outputs = ws.workspace_dir / "outputs"
    return {
        "workspace": str(ws.workspace_dir),
        "title": ws.get_meta("title", ws.slug),
        "question": ws.get_meta("research_question", ""),
        "inbox": str(ws.workspace_dir / "inbox"),
        "library": str(ws.workspace_dir / "library"),
        "reports": str(ws.workspace_dir / "reports"),
        "pdf": str(ws.workspace_dir / "vault" / "pdf"),
        "counts": {
            "found": len(papers), "retained": len(retained), "fulltext": len(full),
            "missing_fulltext": len(missing), "pending_pdf": len(pending),
            "pending_with_abstract": with_abstract,
            "pending_without_abstract": len(pending) - with_abstract,
            "kept_as_abstract": len(missing) - len(pending),
            "unscreened": sum(p.screening_stage == ScreeningStage.UNSCREENED for p in papers),
            "awaiting_human_decision": sum(
                p.screening_decision == ScreeningDecision.PENDING and p.screening_stage != ScreeningStage.UNSCREENED
                for p in papers
            ),
            "fulltext_shareable": sum(_shareable_fulltext(p) for p in full),
        },
        "pending_by_priority": {
            tier.value: sum(p.effective_priority == tier for p in pending) for tier in PriorityTier
        },
        "missing_truncated": len(rows) < len(pending),
        "fulltext_consent": {"true": True, "false": False}.get(ws.get_meta("ai_fulltext_screening_consent", "")),
        "missing": rows,
        "exports": {
            name: str(outputs / filename)
            for name, filename in (
                ("excel", "missing_papers_report.xlsx"),
                ("dashboard", "missing_papers_dashboard.html"),
            ) if (outputs / filename).is_file()
        },
    }


def _build_workspace_envelope(
    ws: MedLitWorkspace,
    *,
    payload: dict[str, Any] | None = None,
    override_state: EnvelopeState | None = None,
    review: dict[str, Any] | None = None,
    proceed_with_available: bool = False,
) -> CliStateEnvelope:
    rev_num, rev_id = ws.get_head_revision()
    disc_state = ws.get_discovery_state()
    prisma = ws.compute_prisma_counts()
    prov = ws.compute_provider_provenance_matrix()
    papers = ws.list_papers()

    missing = [
        p
        for p in papers
        if p.screening_decision != ScreeningDecision.EXCLUDED
        and p.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
    ]
    p1_unretrieved = sum(1 for p in missing if p.effective_priority == PriorityTier.P1)
    p2_unretrieved = sum(1 for p in missing if p.effective_priority == PriorityTier.P2)
    p3_p4_unretrieved = len(missing) - p1_unretrieved - p2_unretrieved
    pending_local = sum(
        1
        for p in papers
        if p.metadata_verification_status == MetadataVerificationStatus.PENDING_HUMAN_CONFIRMATION
    )
    unresolved_p1_cnt = len(unresolved_p1_papers(papers))

    ws_arg = str(ws.workspace_dir)
    env_state = override_state or EnvelopeState.OK
    ask_user: dict[str, Any] | None = None
    next_action = ""
    next_argv: list[str] = ["medlit", "status", "--workspace", ws_arg, "--json"]

    if disc_state == DiscoveryState.DRAFT:
        next_action = "SAVE_ELIGIBILITY_PROTOCOL"
        next_argv = ["medlit", "protocol", "save", "--workspace", ws_arg, "--file", "<protocol.json>", "--json"]
    elif disc_state == DiscoveryState.PROTOCOL_READY:
        next_action = "RUN_SEARCH_OR_IMPORT_REPORTS"
        next_argv = ["medlit", "search", "--workspace", ws_arg, "--pubmed-query", "<boolean_query>", "--json"]
    elif disc_state in {DiscoveryState.SEARCHING, DiscoveryState.TITLE_ABSTRACT_SCREENING}:
        unscreened = sum(1 for p in papers if p.screening_stage == ScreeningStage.UNSCREENED)
        if unscreened > 0:
            next_action = "SCREEN_TITLE_ABSTRACT"
            next_argv = ["medlit", "list-for-screening", "--workspace", ws_arg, "--stage", "TITLE_ABSTRACT", "--json"]
        else:
            next_action = "DOWNLOAD_LEGAL_FULLTEXTS"
            next_argv = ["medlit", "download", "--workspace", ws_arg, "--json"]
    elif (
        (
            disc_state == DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT
            or (disc_state == DiscoveryState.AWAITING_USER_REVIEW
                and not ws.get_meta("ai_fulltext_screening_consent", ""))
        )
        and not proceed_with_available
        and any(_needs_pdf(p) for p in papers)
    ):
        # Show the actual list before requesting a decision. The full-text consent gate stays closed.
        if review is None or review["missing_truncated"]:
            next_action = "REVIEW_MISSING_PDFS"
            next_argv = ["medlit", "review", "--workspace", ws_arg, "--json"]
        else:
            env_state = EnvelopeState.ASK_USER
            next_action = "AWAIT_USER_PDF_DECISION"
            next_argv = []
            ask_user = {
                "question": (
                    f"Còn {review['counts']['pending_pdf']} bài cần bổ sung toàn văn. "
                    "Bạn muốn gửi thêm PDF hay tiếp tục với các tài liệu hiện có?"
                ),
                "options": [
                    "Tôi sẽ gửi PDF hoặc đường dẫn tệp",
                    "Tôi muốn xử lý từng bài theo số trong danh sách",
                    "Tiếp tục với tài liệu hiện có",
                ],
            }
    elif disc_state == DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT and (
        l4_ready := sum(_shareable_fulltext(p) for p in papers)
    ):
        env_state = EnvelopeState.ASK_USER
        ask_user = {
            "question": (
                f"Bạn có đồng ý cho AI trong phiên này đọc và sàng lọc {l4_ready} bài toàn văn "
                "đủ điều kiện chia sẻ không?"
            ),
            "options": [
                "Đồng ý cho AI đọc toàn văn để sàng lọc đủ điều kiện",
                "Không đồng ý — Giữ PENDING để người nghiên cứu tự duyệt",
            ],
        }
        next_action = "ASK_USER_FOR_FULLTEXT_SCREENING_CONSENT"
        next_argv = [
            "medlit",
            "consent-fulltext-screening",
            "--workspace",
            ws_arg,
            "--allow",
            "<true|false>",
            "--json",
        ]
    elif disc_state == DiscoveryState.FULLTEXT_SCREENING:
        next_action = "APPLY_FULLTEXT_SCREENING_DECISIONS"
        next_argv = ["medlit", "list-for-screening", "--workspace", ws_arg, "--stage", "FULLTEXT", "--json"]
    elif disc_state in {
        DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT,
        DiscoveryState.AWAITING_USER_REVIEW,
        DiscoveryState.READY_FOR_LOCK,
    }:
        env_state = EnvelopeState.ASK_USER
        ask_user = {
            "question": "Bạn muốn xem lại bộ nguồn hay điều chỉnh danh sách tài liệu?",
            "options": ["Xem lại bộ nguồn", "Điều chỉnh danh sách tài liệu"],
        }
        next_action = "HUMAN_REVIEW_SOURCES"
        next_argv = []

    corpus_vers = list_corpus_versions(ws)
    has_signed = any(v.get("signature_status") == "SIGNED_ED25519" for v in corpus_vers)
    banner = (
        f"ĐÃ KÝ ED25519 ({len(corpus_vers)} phiên bản Corpus)"
        if has_signed
        else UNSIGNED_BANNER
    )

    return CliStateEnvelope(
        ok=True,
        workspace_slug=ws.slug,
        workspace_uuid=ws.workspace_uuid,
        revision=rev_num,
        revision_id=rev_id,
        machine_id=get_machine_id(),
        discovery_state=disc_state,
        corpus_versions=corpus_vers,
        state=env_state,
        signature_banner=banner,
        prisma_counts=prisma,
        missing_priority_counts={
            "p1_unretrieved": p1_unretrieved,
            "p1_unresolved_blocking": unresolved_p1_cnt,
            "p2_unretrieved": p2_unretrieved,
            "p3_p4_unretrieved": p3_p4_unretrieved,
            "pending_human_confirmation_local": pending_local,
        },
        provider_provenance=prov,
        payload=review if review is not None else payload or {},
        ask_user=ask_user,
        next_action=next_action,
        next_argv=next_argv,
    )


def _emit(data: dict[str, Any] | CliStateEnvelope) -> None:
    obj = data.model_dump() if isinstance(data, CliStateEnvelope) else data
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="medlit", description="MedLit Standalone Deep Research Skill CLI (M1a)")
    sub = p.add_subparsers(dest="cmd", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize or open a research workspace")
    p_init.add_argument("--workspace", required=True)
    p_init.add_argument("--slug", required=True)
    p_init.add_argument("--title", required=True)
    p_init.add_argument("--question", default="")
    p_init.add_argument("--json", action="store_true", default=True)

    # status
    p_st = sub.add_parser("status", help="Inspect workspace state and PRISMA counts")
    p_st.add_argument("--workspace", required=True)
    p_st.add_argument("--json", action="store_true", default=True)

    p_review = sub.add_parser("review", help="Show missing PDFs and review status without exporting full texts")
    p_review.add_argument("--workspace", required=True)
    p_review.add_argument("--limit", type=int, choices=range(1, 1001), metavar="1..1000",
                          help="Limit the preview (default: list all pending papers)")
    p_review.add_argument("--proceed-with-available", action="store_true",
                          help="Show the next step after the user opts to continue. Does not grant consent or accept abstracts.")
    p_review.add_argument("--json", action="store_true", default=True)

    # config
    p_cfg = sub.add_parser("config", help="View or update user configuration (~/.medlit/config.toml)")
    p_cfg.add_argument("--unpaywall-email", default=None)
    p_cfg.add_argument("--openalex-key", default=None)
    p_cfg.add_argument("--ncbi-key", default=None)
    p_cfg.add_argument("--semantic-scholar-key", default=None)
    p_cfg.add_argument("--zotero-dir", default=None)
    p_cfg.add_argument("--json", action="store_true", default=True)

    # protocol
    p_prot = sub.add_parser("protocol", help="Manage EligibilityProtocol")
    prot_sub = p_prot.add_subparsers(dest="prot_cmd", required=True)
    p_psave = prot_sub.add_parser("save")
    p_psave.add_argument("--workspace", required=True)
    p_psave.add_argument("--file", required=True)
    p_psave.add_argument("--json", action="store_true", default=True)
    p_pshow = prot_sub.add_parser("show")
    p_pshow.add_argument("--workspace", required=True)
    p_pshow.add_argument("--json", action="store_true", default=True)

    # prompt-pack
    p_pp = sub.add_parser("prompt-pack", help="Generate Deep Research Prompt Pack for ChatGPT & Gemini")
    p_pp.add_argument("--workspace", required=True)
    p_pp.add_argument("--json", action="store_true", default=True)

    # import-report
    p_ir = sub.add_parser("import-report", help="Import AI Deep Research report (.md, .docx, .pdf, .html, .txt)")
    p_ir.add_argument("--workspace", required=True)
    p_ir.add_argument("--file", required=True)
    p_ir.add_argument("--tool", default="ai_deep_research")
    p_ir.add_argument("--resolve-redirects", action="store_true")
    p_ir.add_argument("--json", action="store_true", default=True)

    # import-bib
    p_ib = sub.add_parser("import-bib", help="Import bibliographic records (.ris, .bib, .nbib)")
    p_ib.add_argument("--workspace", required=True)
    p_ib.add_argument("--file", required=True)
    p_ib.add_argument("--json", action="store_true", default=True)

    # search
    p_sr = sub.add_parser("search", help="Run structured PubMed + Paper Search MCP search and deduplicate")
    p_sr.add_argument("--workspace", required=True)
    p_sr.add_argument("--from-protocol", action="store_true", help="Read search queries directly from active EligibilityProtocol")
    p_sr.add_argument("--pubmed-query", default="")
    p_sr.add_argument("--mcp-query", default="")
    p_sr.add_argument("--sources", default="pubmed,europepmc,openalex,crossref,semantic")
    p_sr.add_argument("--max-results", type=int, default=120)
    p_sr.add_argument("--mcp-per-source", type=int, default=25)
    p_sr.add_argument("--verify-metadata", action="store_true")
    p_sr.add_argument("--json", action="store_true", default=True)

    # verify-metadata
    p_vm = sub.add_parser("verify-metadata", help="Verify DOIs/PMIDs and check Crossref updated-by retractions")
    p_vm.add_argument("--workspace", required=True)
    p_vm.add_argument("--max-checks", type=int, default=150)
    p_vm.add_argument("--json", action="store_true", default=True)

    # list-for-screening
    p_ls = sub.add_parser("list-for-screening", help="Export compact candidate records for screening or estimate tokens")
    p_ls.add_argument("--workspace", required=True)
    p_ls.add_argument("--stage", choices=["TITLE_ABSTRACT", "FULLTEXT"], default="TITLE_ABSTRACT")
    p_ls.add_argument("--limit", type=int, default=250)
    p_ls.add_argument("--output", default="")
    p_ls.add_argument("--estimate-tokens", action="store_true")
    p_ls.add_argument("--agent-safe", action="store_true", help="Filter by AI access and list verified primary assets only")
    p_ls.add_argument("--include-screened", action="store_true", help="Include retained papers already screened")
    p_ls.add_argument("--json", action="store_true", default=True)

    # screen-apply
    p_sa = sub.add_parser("screen-apply", help="Record screening & P1-P4 decisions with full prompt text")
    p_sa.add_argument("--workspace", required=True)
    p_sa.add_argument("--stage", choices=["TITLE_ABSTRACT", "FULLTEXT"], required=True)
    p_sa.add_argument("--decisions-file", required=True)
    p_sa.add_argument("--prompt-file", required=True)
    p_sa.add_argument("--actor-type", choices=["model", "agent_relay"], default="model")
    p_sa.add_argument("--actor-id", default="host_agent_model")
    p_sa.add_argument("--more-batches", action="store_true", help="Keep full-text screening open for another batch")
    p_sa.add_argument("--json", action="store_true", default=True)

    # download
    p_dl = sub.add_parser("download", help="Fetch legal OA PDFs, Europe PMC JATS XML, and local Zotero copy matches")
    p_dl.add_argument("--workspace", required=True)
    p_dl.add_argument("--max-papers", type=int, default=120)
    p_dl.add_argument("--deep-mcp-fallback", action="store_true", help="Also run slower paper-search-mcp OpenAIRE/CORE fallback")
    p_dl.add_argument("--json", action="store_true", default=True)

    # consent-fulltext-screening
    p_cf = sub.add_parser("consent-fulltext-screening", help="Record user answer for AI full-text screening gate")
    p_cf.add_argument("--workspace", required=True)
    p_cf.add_argument("--allow", choices=["true", "false"], required=True)
    p_cf.add_argument("--json", action="store_true", default=True)

    # import-pdfs
    p_ip = sub.add_parser("import-pdfs", help="Batch match and import PDFs from inbox/ or specified directory")
    p_ip.add_argument("--workspace", required=True)
    p_ip.add_argument("--dir", default="")
    p_ip.add_argument("--file", action="append", type=Path, help="Import only the named PDF (repeatable)")
    p_ip.add_argument("--json", action="store_true", default=True)

    # add-local-paper
    p_lp = sub.add_parser("add-local-paper", help="Register non-DOI local paper with mandatory source file (PENDING_HUMAN_CONFIRMATION)")
    p_lp.add_argument("--workspace", required=True)
    p_lp.add_argument("--title", required=True)
    p_lp.add_argument("--source-file", required=True)
    p_lp.add_argument("--authors", default="")
    p_lp.add_argument("--year", type=int, default=None)
    p_lp.add_argument("--journal", default="")
    p_lp.add_argument("--priority", choices=["P1", "P2", "P3", "P4"], default="P2")
    p_lp.add_argument("--note", default="")
    p_lp.add_argument("--json", action="store_true", default=True)

    # override-paper
    p_ov = sub.add_parser("override-paper", help="Update priority or P1 resolution via CLI (actor=agent_relay, unsigned)")
    p_ov.add_argument("--workspace", required=True)
    p_ov.add_argument("--paper-id", required=True)
    p_ov.add_argument("--priority", choices=["P1", "P2", "P3", "P4"], default=None)
    p_ov.add_argument(
        "--p1-resolution",
        choices=["DOWNGRADED_TO_P2", "EXCLUDED", "ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION"],
        default=None,
    )
    p_ov.add_argument("--exclusion-code", default="OTHER")
    p_ov.add_argument("--note", default="")
    p_ov.add_argument("--json", action="store_true", default=True)

    # export-missing
    p_em = sub.add_parser("export-missing", help="Export Missing Full-Text & PRISMA report (.xlsx, .csv, .html)")
    p_em.add_argument("--workspace", required=True)
    p_em.add_argument("--json", action="store_true", default=True)

    report = sub.add_parser("write-word", help="Render local Markdown citations into editable Zotero fields")
    report.add_argument("--workspace", required=True)
    report.add_argument("--source", type=Path, required=True)
    report.add_argument("--zotero-data", type=Path)
    report.add_argument("--bibliography", type=Path)
    report.add_argument("--json", action="store_true", default=True)

    # export-bib
    p_eb = sub.add_parser("export-bib", help="Export BibTeX (.bib) and RIS (.ris) library")
    p_eb.add_argument("--workspace", required=True)
    p_eb.add_argument("--include-excluded", action="store_true")
    p_eb.add_argument("--json", action="store_true", default=True)

    # ui (Local Web UI 127.0.0.1)
    p_ui = sub.add_parser("ui", help="Launch Vietnamese Local Web UI on 127.0.0.1 (drag-and-drop PDFs & Ed25519 signing)")
    p_ui.add_argument("--workspace", default="")
    p_ui.add_argument("--workspaces-root", default="")
    p_ui.add_argument("--port", type=int, default=8790)
    p_ui.add_argument("--no-browser", action="store_true")
    p_ui.add_argument("--wait-for-lock", action="store_true", help="Exit cleanly and emit JSON once user Ed25519-locks a corpus")
    p_ui.add_argument("--json", action="store_true", default=True)

    # keygen (interactive terminal getpass only — never CLI flag)
    p_kg = sub.add_parser("keygen", help="Interactively generate encrypted Ed25519 researcher keypair")
    p_kg.add_argument("--overwrite", action="store_true")
    p_kg.add_argument("--json", action="store_true", default=True)

    # verify-signatures
    p_vs = sub.add_parser("verify-signatures", help="Verify Ed25519 manifest signatures (with off-machine expected-fingerprint)")
    p_vs.add_argument("--workspace", required=True)
    p_vs.add_argument("--expected-fingerprint", default="")
    p_vs.add_argument("--json", action="store_true", default=True)

    # evaluate-recall
    p_er = sub.add_parser("evaluate-recall", help="Evaluate post-search & post-screening recall against external gold file")
    p_er.add_argument("--workspace", required=True)
    p_er.add_argument("--gold", required=True)
    p_er.add_argument("--json", action="store_true", default=True)

    # workspace fork
    p_wf = sub.add_parser("workspace", help="Workspace maintenance commands")
    wf_sub = p_wf.add_subparsers(dest="ws_cmd", required=True)
    p_wl = wf_sub.add_parser("list", help="List recent and local MedLit workspaces")
    p_wl.add_argument("--root", action="append", type=Path, default=[])
    p_wl.add_argument("--json", action="store_true", default=True)
    for verb in ("plan", "create"):
        project = wf_sub.add_parser(verb, help="Preview or confirm a new research folder")
        project.add_argument("--title", required=True)
        project.add_argument("--question", default="")
        project.add_argument("--root", type=Path)
        project.add_argument("--json", action="store_true", default=True)
        if verb == "create":
            project.add_argument("--confirmed-path", required=True, type=Path)
    p_fork = wf_sub.add_parser("fork", help="Assign fresh workspace_uuid to a cloned workspace directory")
    p_fork.add_argument("--workspace", required=True)
    p_fork.add_argument("--json", action="store_true", default=True)

    # skill install / doctor
    p_sk = sub.add_parser("skill", help="Install or verify global MedLit skill")
    sk_sub = p_sk.add_subparsers(dest="sk_cmd", required=True)
    p_ski = sk_sub.add_parser("install")
    p_ski.add_argument("--targets", default="all")
    p_ski.add_argument("--json", action="store_true", default=True)
    p_skd = sk_sub.add_parser("doctor")
    p_skd.add_argument("--json", action="store_true", default=True)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.cmd == "config":
            cfg = UserConfig.load()
            changed = False
            if args.unpaywall_email is not None:
                cfg.unpaywall_email = args.unpaywall_email.strip()
                changed = True
            if args.openalex_key is not None:
                cfg.openalex_api_key = args.openalex_key.strip()
                changed = True
            if args.ncbi_key is not None:
                cfg.ncbi_api_key = args.ncbi_key.strip()
                changed = True
            if args.semantic_scholar_key is not None:
                cfg.semantic_scholar_api_key = args.semantic_scholar_key.strip()
                changed = True
            if args.zotero_dir is not None:
                cfg.zotero_data_dir = args.zotero_dir.strip()
                changed = True
            saved_path = cfg.save() if changed else None
            _emit(
                {
                    "ok": True,
                    "saved_to": str(saved_path) if saved_path else None,
                    "unpaywall_email": cfg.unpaywall_email,
                    "openalex_api_key_set": bool(cfg.openalex_api_key),
                    "ncbi_api_key_set": bool(cfg.ncbi_api_key),
                    "semantic_scholar_api_key_set": bool(cfg.semantic_scholar_api_key),
                    "zotero_data_dir": cfg.zotero_data_dir,
                }
            )
            return 0

        if args.cmd == "keygen":
            if not sys.stdin.isatty():
                raise RuntimeError(
                    "medlit keygen chỉ nhận passphrase từ terminal tương tác (hoặc hãy tạo khóa trực tiếp trên Local Web UI)."
                )
            p1 = getpass.getpass("Đặt passphrase dài (>= 12 ký tự) cho khóa Ed25519: ")
            p2 = getpass.getpass("Nhập lại passphrase: ")
            if p1 != p2:
                raise ValueError("Hai lần nhập passphrase không khớp.")
            info = generate_researcher_keypair(p1, overwrite=bool(args.overwrite))
            _emit({"ok": True, **info})
            return 0

        if args.cmd == "ui":
            import uvicorn
            from .web_server import create_app

            init_ws = Path(args.workspace).expanduser().resolve() if args.workspace.strip() else None
            ws_root = Path(args.workspaces_root).expanduser().resolve() if args.workspaces_root.strip() else None
            port = _pick_free_loopback_port(args.port)
            url = f"http://127.0.0.1:{port}/"
            locked_result: dict[str, Any] = {}
            server_holder: list[Any] = []

            def _on_lock(res: dict[str, Any]) -> None:
                locked_result["data"] = res
                if args.wait_for_lock and server_holder:
                    server_holder[0].should_exit = True

            app = create_app(
                initial_workspace=init_ws,
                workspaces_root=ws_root,
                on_corpus_locked=_on_lock if args.wait_for_lock else None,
            )
            config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
            server = uvicorn.Server(config)
            server_holder.append(server)

            if not args.no_browser:
                threading.Timer(0.9, lambda: webbrowser.open(url)).start()

            print(f"MedLit Local Web UI đang chạy tại: {url} (Nhấn Ctrl+C để dừng)", file=sys.stderr, flush=True)
            server.run()

            if args.wait_for_lock and init_ws is not None and locked_result.get("data"):
                ws_done = MedLitWorkspace.open_workspace(init_ws)
                try:
                    _emit(_build_workspace_envelope(ws_done, payload={"locked_corpus": locked_result["data"]}))
                finally:
                    ws_done.close()
            return 0

        if args.cmd == "skill":
            if args.sk_cmd == "install":
                t_list = [t.strip() for t in args.targets.split(",") if t.strip()]
                res = install_global_skill(selected_targets=t_list)
                _emit({"ok": True, **res})
                return 0
            if args.sk_cmd == "doctor":
                res = run_skill_doctor()
                _emit({"ok": True, **res})
                return 0

        if args.cmd == "workspace" and args.ws_cmd == "list":
            from .web_server import discover_workspaces

            roots = [Path.cwd(), Path.cwd() / "research", *(p.expanduser() for p in args.root)]
            _emit({"ok": True, "projects_root": str(get_projects_root()), "workspaces": discover_workspaces(roots)})
            return 0

        if args.cmd == "workspace" and args.ws_cmd in {"plan", "create"}:
            path = project_directory(args.title, args.root)
            if args.ws_cmd == "plan":
                _emit({"ok": True, "path": str(path), "exists": path.exists(),
                       "workspace": (path / "workspace.json").is_file(),
                       "question": f"Bạn muốn tạo dự án tại {path} không?"})
                return 0
            if args.confirmed_path.expanduser().resolve() != path:
                raise ValueError("Đường dẫn xác nhận khác với thư mục được đề xuất.")
            path.mkdir(parents=True, exist_ok=False)
            ws = MedLitWorkspace.init_workspace(path, slug=path.name, title=args.title,
                                                research_question=args.question or args.title)
            try:
                from .web_server import register_recent_workspace
                register_recent_workspace(path)
                _emit(_build_workspace_envelope(ws, payload={"path": str(path)}))
            finally:
                ws.close()
            return 0

        if args.cmd == "workspace" and args.ws_cmd == "fork":
            ws = MedLitWorkspace.fork_cloned_workspace(Path(args.workspace))
            try:
                _emit(_build_workspace_envelope(ws, payload={"forked": True}))
            finally:
                ws.close()
            return 0

        if args.cmd == "init":
            ws = MedLitWorkspace.init_workspace(
                Path(args.workspace),
                slug=args.slug,
                title=args.title,
                research_question=args.question or args.title,
            )
            try:
                _emit(_build_workspace_envelope(ws))
            finally:
                ws.close()
            return 0

        # All remaining commands open an existing workspace
        ws = MedLitWorkspace.open_workspace(Path(args.workspace))
        try:
            if args.cmd == "status":
                _emit(_build_workspace_envelope(ws))

            elif args.cmd == "review":
                _emit(_build_workspace_envelope(
                    ws, review=_review_payload(ws, args.limit),
                    proceed_with_available=args.proceed_with_available,
                ))

            elif args.cmd == "protocol":
                if args.prot_cmd == "save":
                    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
                    prot = ws.save_protocol(data)
                    _emit(_build_workspace_envelope(ws, payload={"protocol": prot.model_dump()}))
                else:
                    prot = ws.get_active_protocol()
                    _emit(
                        _build_workspace_envelope(
                            ws, payload={"protocol": prot.model_dump() if prot else None}
                        )
                    )

            elif args.cmd == "prompt-pack":
                prot = ws.get_active_protocol()
                pack = build_prompt_pack(
                    topic_title=ws.get_meta("title", ws.slug),
                    research_question=ws.get_meta("research_question", ws.slug),
                    protocol=prot,
                )
                md_file = write_prompt_pack_files(ws.workspace_dir / "outputs", pack)
                _emit(
                    _build_workspace_envelope(
                        ws, payload={"prompt_pack_file": str(md_file), "prompts": pack}
                    )
                )

            elif args.cmd == "import-report":
                if ws.get_discovery_state() != DiscoveryState.SEARCHING:
                    ws.transition_discovery_state(
                        DiscoveryState.SEARCHING, action_note="enter_searching_for_report_import"
                    )
                rep = import_research_report(
                    Path(args.file),
                    source_tool=args.tool,
                    resolve_redirects=bool(args.resolve_redirects),
                )
                with ws.conn:
                    ws.record_discovery_report_no_export(
                        report_id=rep.report_id,
                        source_tool=rep.source_tool,
                        filename=rep.filename,
                        fmt=rep.fmt,
                        sha256=rep.sha256,
                        extracted_ref_count=len(rep.candidates),
                        claims=rep.discovery_claims,
                    )
                merge_stats = merge_candidates_into_workspace(
                    ws,
                    rep.candidates,
                    default_verification_status=MetadataVerificationStatus.UNVERIFIED_GHOST,
                    query_or_report_id=rep.report_id,
                )
                _emit(
                    _build_workspace_envelope(
                        ws,
                        payload={
                            "report_id": rep.report_id,
                            "extracted_candidates": len(rep.candidates),
                            "discovery_claims_saved": len(rep.discovery_claims),
                            "merge_stats": merge_stats,
                        },
                    )
                )

            elif args.cmd == "import-bib":
                if ws.get_discovery_state() != DiscoveryState.SEARCHING:
                    ws.transition_discovery_state(
                        DiscoveryState.SEARCHING, action_note="enter_searching_for_bib_import"
                    )
                cands = import_bibliographic_file(Path(args.file))
                merge_stats = merge_candidates_into_workspace(
                    ws,
                    cands,
                    default_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
                    query_or_report_id=Path(args.file).name,
                )
                _emit(_build_workspace_envelope(ws, payload={"merge_stats": merge_stats}))

            elif args.cmd == "search":
                if ws.get_discovery_state() != DiscoveryState.SEARCHING:
                    ws.transition_discovery_state(
                        DiscoveryState.SEARCHING, action_note="start_academic_search"
                    )
                prot_active = ws.get_active_protocol()
                pm_query_str = args.pubmed_query.strip()
                mcp_query_str = args.mcp_query.strip()
                if args.from_protocol or (not pm_query_str and not mcp_query_str and prot_active):
                    if prot_active:
                        pm_query_str = pm_query_str or prot_active.search_strategies.get("pubmed", "").strip()
                        mcp_query_str = mcp_query_str or prot_active.search_strategies.get("paper_search_mcp", "").strip()

                all_cands = []
                run_counts: dict[str, int] = {}
                source_errors: dict[str, str] = {}
                if pm_query_str:
                    pm_cands = search_pubmed_eutilities_structured(
                        pm_query_str, max_results=args.max_results
                    )
                    run_counts["pubmed_eutils"] = len(pm_cands)
                    all_cands.extend(pm_cands)
                    with ws.conn:
                        ws.record_search_run_no_export(
                            run_id=f"run_pm_{ws.get_head_revision()[0] + 1}",
                            provider_id="pubmed_eutils",
                            source_name="pubmed",
                            query_text=pm_query_str,
                            filters={"max_results": args.max_results},
                            result_count=len(pm_cands),
                        )

                if mcp_query_str:
                    srcs = [s.strip() for s in args.sources.split(",") if s.strip()]
                    by_src = search_via_paper_search_mcp(
                        mcp_query_str,
                        sources=srcs,
                        max_results_per_source=args.mcp_per_source,
                        errors_out=source_errors,
                    )
                    for s_name, s_list in by_src.items():
                        run_counts[f"mcp_{s_name}"] = len(s_list)
                        all_cands.extend(s_list)
                        err_msg = source_errors.get(s_name, "")
                        with ws.conn:
                            ws.record_search_run_no_export(
                                run_id=f"run_{s_name}_{ws.get_head_revision()[0] + 1}",
                                provider_id=f"mcp_{s_name}",
                                source_name=s_name,
                                query_text=mcp_query_str,
                                filters={"max_results_per_source": args.mcp_per_source},
                                result_count=len(s_list),
                                status="error" if err_msg else "ok",
                                error_text=err_msg,
                            )

                merge_stats = merge_candidates_into_workspace(
                    ws,
                    all_cands,
                    default_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
                    query_or_report_id="search_batch",
                )
                verify_stats = (
                    verify_and_enrich_workspace_papers(ws) if args.verify_metadata else {}
                )
                _emit(
                    _build_workspace_envelope(
                        ws,
                        payload={
                            "source_counts": run_counts,
                            "source_errors": source_errors,
                            "merge_stats": merge_stats,
                            "verify_stats": verify_stats,
                        },
                    )
                )

            elif args.cmd == "verify-metadata":
                stats = verify_and_enrich_workspace_papers(ws, max_checks=args.max_checks)
                _emit(_build_workspace_envelope(ws, payload={"verify_stats": stats}))

            elif args.cmd == "list-for-screening":
                stg = ScreeningStage(args.stage)
                if args.estimate_tokens:
                    est = estimate_screening_tokens(ws, stage=stg)
                    _emit(_build_workspace_envelope(ws, payload={"token_estimate": est}))
                else:
                    papers = ws.list_papers()
                    if args.agent_safe:
                        from .ai_jobs import allowed

                        papers = [
                            p for p in papers
                            if allowed(p) and (
                                stg == ScreeningStage.TITLE_ABSTRACT and not args.include_screened
                                or (p.metadata_verification_status == MetadataVerificationStatus.VERIFIED_ACADEMIC
                                    and not {IntegrityFlag.RETRACTED, IntegrityFlag.EXPRESSION_OF_CONCERN}.intersection(p.integrity_flags))
                            )
                        ]
                    if args.include_screened:
                        papers = [p for p in papers if p.screening_decision == ScreeningDecision.INCLUDED]
                    if stg == ScreeningStage.TITLE_ABSTRACT:
                        subset = [
                            p for p in papers
                            if args.include_screened or p.screening_stage == ScreeningStage.UNSCREENED
                        ][: args.limit]
                    else:
                        if ws.get_meta("ai_fulltext_screening_consent", "") != "true":
                            raise StateTransitionError(
                                "Cannot list full-text content for AI screening before user grants consent-fulltext-screening."
                            )
                        subset = [
                            p
                            for p in papers
                            if p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
                            and p.screening_decision != ScreeningDecision.EXCLUDED
                            and (not args.agent_safe or args.include_screened or p.screening_stage != ScreeningStage.FULLTEXT)
                        ][: args.limit]
                    compact = [
                        {
                            "paper_id": p.paper_id,
                            "title": p.title,
                            "authors": p.authors[:5],
                            "year": p.year,
                            "journal": p.journal,
                            "doi": p.doi,
                            "pmid": p.pmid,
                            "publication_types": p.publication_types,
                            "integrity_flags": [f.value for f in p.integrity_flags],
                            "abstract": p.abstract[:2200],
                            "assets": (
                                _agent_source_paths(ws, p) if args.agent_safe
                                else [a.relative_path for a in ws.list_assets(p.paper_id)]
                            ) if stg == ScreeningStage.FULLTEXT else [],
                        }
                        for p in subset
                    ]
                    if args.output:
                        out_p = Path(args.output)
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        out_p.write_text(
                            json.dumps(compact, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
                        _emit(
                            _build_workspace_envelope(
                                ws,
                                payload={
                                    "count": len(compact),
                                    "written_to": str(out_p),
                                },
                            )
                        )
                    else:
                        _emit(
                            _build_workspace_envelope(
                                ws, payload={"count": len(compact), "candidates": compact}
                            )
                        )

            elif args.cmd == "screen-apply":
                decisions = json.loads(Path(args.decisions_file).read_text(encoding="utf-8"))
                prompt_txt = Path(args.prompt_file).read_text(encoding="utf-8")
                stats = apply_screening_batch(
                    ws,
                    stage=ScreeningStage(args.stage),
                    decisions=decisions,
                    actor_type=ActorType(args.actor_type),
                    actor_id=args.actor_id,
                    prompt_text=prompt_txt,
                    final_batch=not args.more_batches,
                )
                _emit(_build_workspace_envelope(ws, payload={"screening_stats": stats}))

            elif args.cmd == "download":
                stats = fetch_legal_fulltexts_for_workspace(
                    ws,
                    max_papers=args.max_papers,
                    deep_mcp_fallback=bool(args.deep_mcp_fallback),
                )
                exp = export_missing_and_prisma_bundle(ws)
                _emit(
                    _build_workspace_envelope(
                        ws, payload={"download_stats": stats, "missing_report": exp}
                    )
                )

            elif args.cmd == "consent-fulltext-screening":
                allow = args.allow == "true"
                record_fulltext_screening_consent(ws, allow_ai_read_fulltext=allow)
                _emit(
                    _build_workspace_envelope(
                        ws, payload={"ai_fulltext_screening_consent": allow}
                    )
                )

            elif args.cmd == "import-pdfs":
                if args.file and args.dir:
                    raise ValueError("Specify --file or --dir.")
                selected_files = [p.expanduser().resolve() for p in args.file] if args.file else None
                if selected_files and any(p.suffix.lower() != ".pdf" or not p.is_file() for p in selected_files):
                    raise ValueError("Each --file must be an existing PDF.")
                target_dir = Path(args.dir) if args.dir else (ws.workspace_dir / "inbox")
                if ws.get_discovery_state() == DiscoveryState.AWAITING_USER_REVIEW:
                    ws.transition_discovery_state(
                        DiscoveryState.DOWNLOADING, action_note="manual_pdf_import_start"
                    )
                res = import_pdfs_from_directory(ws, target_dir, files=selected_files)
                if ws.get_discovery_state() == DiscoveryState.DOWNLOADING:
                    consent = ws.get_meta("ai_fulltext_screening_consent", "")
                    next_st = (
                        DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT
                        if (res["attached"] and consent == "")
                        else DiscoveryState.AWAITING_USER_REVIEW
                    )
                    ws.transition_discovery_state(next_st, action_note="manual_pdf_import_done")
                exp = export_missing_and_prisma_bundle(ws)
                _emit(
                    _build_workspace_envelope(
                        ws, payload={"import_result": res, "missing_report": exp}
                    )
                )

            elif args.cmd == "add-local-paper":
                authors = [a.strip() for a in args.authors.split(";") if a.strip()]
                p = ws.register_local_non_doi_paper(
                    title=args.title,
                    authors=authors,
                    year=args.year,
                    journal=args.journal,
                    source_file=Path(args.source_file),
                    priority=PriorityTier(args.priority),
                    notes=args.note,
                )
                _emit(
                    _build_workspace_envelope(
                        ws,
                        payload={
                            "paper_id": p.paper_id,
                            "verification_status": p.metadata_verification_status.value,
                        },
                    )
                )

            elif args.cmd == "override-paper":
                paper = ws.get_paper(args.paper_id)
                if paper is None:
                    raise KeyError(f"Paper {args.paper_id} not found.")
                if args.priority:
                    paper.user_priority_override = PriorityTier(args.priority)
                if args.p1_resolution:
                    res_enum = P1MissingResolution(args.p1_resolution)
                    if res_enum == P1MissingResolution.ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION and not paper.abstract.strip():
                        raise StateTransitionError("Bài này chưa có tóm tắt. Cần bổ sung tài liệu trước khi chọn chỉ dùng tóm tắt.")
                    paper.p1_missing_resolution = res_enum
                    if res_enum == P1MissingResolution.DOWNGRADED_TO_P2:
                        paper.user_priority_override = PriorityTier.P2
                    elif res_enum == P1MissingResolution.EXCLUDED:
                        paper.screening_decision = ScreeningDecision.EXCLUDED
                        code_str = args.exclusion_code.upper()
                        paper.exclusion_reason_code = (
                            ExclusionReasonCode(code_str)
                            if code_str in ExclusionReasonCode.__members__
                            else ExclusionReasonCode.OTHER
                        )
                if args.note:
                    paper.notes = f"{paper.notes} [agent_relay: {args.note}]".strip()
                ws.save_paper(paper, action_note=f"override_{paper.paper_id}_agent_relay")
                _emit(
                    _build_workspace_envelope(
                        ws,
                        payload={
                            "updated_paper_id": paper.paper_id,
                            "effective_priority": paper.effective_priority.value,
                            "p1_missing_resolution": paper.p1_missing_resolution.value,
                            "actor_type": ActorType.AGENT_RELAY.value,
                        },
                    )
                )

            elif args.cmd == "export-missing":
                exp = export_missing_and_prisma_bundle(ws)
                _emit(_build_workspace_envelope(ws, payload={"missing_report": exp}))

            elif args.cmd == "write-word":
                from ..outputs.manuscript import render_word
                result = render_word(ws, args.source, zotero_data=args.zotero_data, bibliography=args.bibliography)
                _emit(_build_workspace_envelope(ws, payload=result))

            elif args.cmd == "export-bib":
                export_bibtex_and_ris(ws, project_library=True)
                bib = export_bibtex_and_ris(ws, include_excluded=bool(args.include_excluded))
                _emit(_build_workspace_envelope(ws, payload={"bibliography_export": bib}))

            elif args.cmd == "verify-signatures":
                ver = verify_all_workspace_signatures(
                    ws,
                    expected_fingerprint=args.expected_fingerprint.strip() or None,
                )
                _emit(_build_workspace_envelope(ws, payload={"signature_verification": ver}))

            elif args.cmd == "evaluate-recall":
                metrics = evaluate_external_gold_recall(ws, Path(args.gold))
                _emit(_build_workspace_envelope(ws, payload={"recall_evaluation": metrics}))

        finally:
            ws.close()
        return 0

    except (SyncConflictError, DuplicateWorkspaceUuidError) as conflict_exc:
        code = (
            "DUPLICATE_WORKSPACE_UUID"
            if isinstance(conflict_exc, DuplicateWorkspaceUuidError)
            else "SYNC_CONFLICT"
        )
        _emit(
            CliStateEnvelope(
                ok=False,
                state=EnvelopeState.CONFLICT,
                error_code=code,
                error_message=str(conflict_exc),
                retryable=False,
                next_action="RESOLVE_WORKSPACE_CONFLICT_WITH_USER",
            )
        )
        return 2
    except StateTransitionError as st_exc:
        _emit(
            CliStateEnvelope(
                ok=False,
                state=EnvelopeState.ERROR,
                error_code="STATE_TRANSITION_BLOCKED",
                error_message=str(st_exc),
                retryable=False,
            )
        )
        return 1
    except Exception as exc:
        _emit(
            CliStateEnvelope(
                ok=False,
                state=EnvelopeState.ERROR,
                error_code=type(exc).__name__,
                error_message=str(exc),
                retryable=True,
            )
        )
        return 1


def _pick_free_loopback_port(preferred: int = 8790) -> int:
    for candidate in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", candidate))
                return candidate
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


if __name__ == "__main__":
    raise SystemExit(main())
