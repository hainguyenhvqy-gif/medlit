"""FastAPI Local Web UI backend for MedLit (Milestone 1b — strictly loopback 127.0.0.1)."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from ..acquisition.corpus_manager import (
    compute_corpus_preview,
    list_corpus_versions,
    lock_and_sign_corpus,
    sign_local_paper_verification,
    verify_all_workspace_signatures,
)
from ..acquisition.deduplicator import merge_candidates_into_workspace
from ..acquisition.downloader import (
    _store_validated_pdf,
    _try_fetch_europepmc_jats_xml,
    _try_fetch_legal_oa_pdf,
    _try_resolve_pmcid_via_europepmc,
    fetch_legal_fulltexts_for_workspace,
)
from ..acquisition.pdf_validator import validate_pdf_bytes_for_paper
from ..acquisition.prompt_builder import build_prompt_pack, write_prompt_pack_files
from ..acquisition.report_importer import import_bibliographic_file, import_research_report
from ..acquisition.screening import (
    evaluate_external_gold_recall,
    record_fulltext_screening_consent,
)
from ..domain.enums import (
    AssetRole,
    DiscoveryState,
    DownloadStatus,
    EvidenceAccessLevel,
    ExclusionReasonCode,
    IntegrityFlag,
    MetadataVerificationStatus,
    P1MissingResolution,
    PriorityTier,
    ScreeningDecision,
    ScreeningStage,
)
from ..domain.models import UNSIGNED_BANNER, CorpusApprovalConsents, DocumentAsset, utc_now_iso
from ..domain.state_machine import StateTransitionError
from ..integrations.paper_search_adapter import (
    search_pubmed_eutilities_structured,
    search_via_paper_search_mcp,
    verify_and_enrich_workspace_papers,
)
from ..storage.user_config import get_projects_root
from ..outputs.bib_exporter import export_bibtex_and_ris
from ..outputs.missing_exporter import export_missing_and_prisma_bundle
from ..security.signing import (
    SigningError,
    generate_researcher_keypair,
    get_researcher_key_info,
)
from ..storage.database import (
    DuplicateWorkspaceUuidError,
    MedLitWorkspace,
    SyncConflictError,
)
from ..storage.user_config import UserConfig, get_medlit_home
from .skill_installer import repo_root, run_skill_doctor
from .ai_jobs import install_ai

STATIC_DIR = Path(__file__).resolve().parent / "web_static"


def _recent_workspaces_file() -> Path:
    return get_medlit_home() / "recent_workspaces.json"


def register_recent_workspace(ws_dir: Path) -> None:
    resolved = str(ws_dir.resolve())
    rec_file = _recent_workspaces_file()
    items: list[str] = []
    if rec_file.is_file():
        try:
            items = [str(p) for p in json.loads(rec_file.read_text(encoding="utf-8"))]
        except Exception:
            items = []
    items = [p for p in items if os.path.normcase(p) != os.path.normcase(resolved)]
    items.insert(0, resolved)
    items = items[:30]
    tmp = rec_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, rec_file)


def discover_workspaces(extra_roots: list[Path] | None = None) -> list[dict[str, Any]]:
    candidates: list[Path] = []
    seen: set[str] = set()

    def add_if_ws(p: Path) -> None:
        if not (p / "workspace.json").is_file():
            return
        norm = os.path.normcase(str(p.resolve()))
        if norm not in seen:
            seen.add(norm)
            candidates.append(p.resolve())

    rec_file = _recent_workspaces_file()
    if rec_file.is_file():
        try:
            for s in json.loads(rec_file.read_text(encoding="utf-8")):
                add_if_ws(Path(s))
        except Exception:
            pass

    roots = [get_projects_root(), *(extra_roots or [])]
    default_test_root = repo_root() / "test_workspaces"
    if default_test_root.is_dir():
        roots.append(default_test_root)

    for r in roots:
        if (r / "workspace.json").is_file():
            add_if_ws(r)
        elif r.is_dir():
            for child in sorted(r.iterdir()):
                if child.is_dir():
                    add_if_ws(child)

    out: list[dict[str, Any]] = []
    for p in candidates:
        try:
            meta = json.loads((p / "workspace.json").read_text(encoding="utf-8"))
            out.append(
                {
                    "path": str(p),
                    "slug": meta.get("slug", p.name),
                    "title": meta.get("title", p.name),
                    "workspace_uuid": meta.get("workspace_uuid", ""),
                    "created_at": meta.get("created_at", ""),
                }
            )
        except Exception:
            pass
    return out


class CreateWorkspaceRequest(BaseModel):
    parent_dir: str = ""
    slug: str = Field(min_length=2, max_length=80)
    title: str = Field(min_length=3, max_length=300)
    research_question: str = ""


class PaperPatchRequest(BaseModel):
    workspace: str
    manual_fulltext: bool = False
    priority: str | None = None
    screening_decision: str | None = None
    exclusion_reason_code: str | None = None
    p1_missing_resolution: str | None = None
    ai_cloud_permitted: bool | None = None
    notes: str | None = None


class ConsentRequest(BaseModel):
    workspace: str
    allow_ai_read_fulltext: bool
    revision_id: str | None = None
    workspace_uuid: str | None = None


class KeygenRequest(BaseModel):
    passphrase: str
    overwrite: bool = False


class LockCorpusRequest(BaseModel):
    workspace: str
    corpus_preview_hash: str
    approve_corpus_selection: bool = False
    allow_ai_deep_analysis: bool = False
    allow_notebooklm_upload: bool = False
    passphrase: str


class SignLocalPaperRequest(BaseModel):
    workspace: str
    paper_id: str
    passphrase: str
    verifier_note: str = ""


class VerifySignaturesRequest(BaseModel):
    workspace: str
    expected_fingerprint: str = ""


class ConfirmStagedPdfRequest(BaseModel):
    workspace: str
    staged_id: str
    action: str  # "attach_primary" | "attach_supplement" | "discard"
    paper_id: str = ""


class SearchJobRequest(BaseModel):
    workspace: str
    pubmed_query: str = ""
    mcp_query: str = ""
    sources: list[str] = Field(default_factory=lambda: ["pubmed", "europepmc", "openalex", "crossref", "semantic"])
    max_results: int = 200
    mcp_per_source: int = 30
    verify_metadata: bool = True


class DownloadJobRequest(BaseModel):
    workspace: str
    max_papers: int = 120
    deep_mcp_fallback: bool = False


class SettingsUpdateRequest(BaseModel):
    unpaywall_email: str = ""
    openalex_api_key: str = ""
    ncbi_api_key: str = ""
    semantic_scholar_api_key: str = ""
    zotero_data_dir: str = ""


def create_app(
    *,
    initial_workspace: Path | None = None,
    workspaces_root: Path | None = None,
    on_corpus_locked: Callable[[dict[str, Any]], None] | None = None,
) -> FastAPI:
    app = FastAPI(title="MedLit Local Workspace UI", docs_url=None, redoc_url=None)
    ui_session_token = secrets.token_urlsafe(32)
    app.state.ui_session_token = ui_session_token
    app.state.jobs: dict[str, dict[str, Any]] = {}
    app.state.staged_pdfs: dict[str, dict[str, Any]] = {}
    app.state.staged_dir = Path(tempfile.mkdtemp(prefix="medlit-ui-stage-"))

    extra_roots: list[Path] = []
    if initial_workspace:
        register_recent_workspace(initial_workspace)
        extra_roots.append(initial_workspace.resolve())
        extra_roots.append(initial_workspace.resolve().parent)
    if workspaces_root:
        extra_roots.append(workspaces_root.resolve())

    def require_ui_token(
        request: Request,
        x_medlit_ui_token: str | None = Header(default=None),
    ) -> None:
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if host and host not in {"127.0.0.1", "localhost", "testserver"}:
            raise HTTPException(status_code=403, detail="Host header không hợp lệ (chỉ cho phép loopback).")
        if x_medlit_ui_token != ui_session_token:
            raise HTTPException(
                status_code=403,
                detail="Thiếu hoặc sai phiên bảo vệ X-MedLit-UI-Token. Hãy tải lại trang trình duyệt.",
            )

    def _open_ws(ws_path_str: str, *, reading: bool = False) -> MedLitWorkspace:
        try:
            p = Path(ws_path_str).expanduser().resolve()
            ws = MedLitWorkspace.open_workspace(p)
            if not reading and app.state.active_ai(ws.workspace_uuid):
                ws.close()
                raise HTTPException(409, "Chuyên đề đang chạy AI. Hãy đợi hoàn thành hoặc bấm Dừng.")
            register_recent_workspace(p)
            return ws
        except DuplicateWorkspaceUuidError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SyncConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Static UI Shell
    # ------------------------------------------------------------------

    install_ai(app, require_ui_token, _open_ws, extra_roots, discover_workspaces)

    @app.get("/", response_class=HTMLResponse)
    @app.get("/advanced", response_class=HTMLResponse)
    def index_page(request: Request) -> HTMLResponse:
        html_path = STATIC_DIR / ("index.html" if request.url.path == "/advanced" else "research.html")
        raw = html_path.read_text(encoding="utf-8")
        init_ws = str(initial_workspace.resolve()) if initial_workspace else ""
        rendered = (
            raw.replace("{{MEDLIT_UI_TOKEN_JSON}}", json.dumps(ui_session_token))
            .replace("{{MEDLIT_INITIAL_WORKSPACE_JSON}}", json.dumps(init_ws).replace("<", "\\u003c"))
        )
        return HTMLResponse(
            content=rendered,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/static/{filename}")
    def serve_static(filename: str) -> FileResponse:
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Tên tệp không hợp lệ.")
        target = (STATIC_DIR / filename).resolve()
        if not target.is_file() or not target.is_relative_to(STATIC_DIR.resolve()):
            raise HTTPException(status_code=404, detail="Không tìm thấy tệp tĩnh.")
        return FileResponse(target, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------
    # Download only files named by a report from this workspace.
    @app.get("/api/report-word")
    def word_report(path: str, version: str):
        from .research import reports
        ws = _open_ws(path, reading=True)
        try:
            report = next((r for r in reports(ws) if r["version"] == version), None)
            name = (report or {}).get("word_file", "")
            base = ws.workspace_dir / "reports"
            target = (base / name).resolve()
            if target.parent != base or target.suffix != ".docx" or not target.is_file():
                raise HTTPException(404, "Chưa có bản Word cho phiên bản này.")
            return FileResponse(target, filename=target.name)
        finally:
            ws.close()

    # Workspaces & Full Snapshot API
    # ------------------------------------------------------------------

    @app.get("/api/workspaces")
    def api_list_workspaces() -> dict[str, Any]:
        return {
            "workspaces": discover_workspaces(extra_roots),
            "default_parent_dir": str(
                workspaces_root.resolve()
                if workspaces_root
                else get_projects_root()
            ),
        }

    @app.post("/api/workspaces/create", dependencies=[Depends(require_ui_token)])
    def api_create_workspace(body: CreateWorkspaceRequest) -> dict[str, Any]:
        import re

        slug = re.sub(r"[^a-z0-9-]+", "-", body.slug.strip().lower()).strip("-")
        if len(slug) < 2:
            raise HTTPException(status_code=400, detail="Slug chuyên đề chỉ nên gồm chữ thường, số và dấu gạch ngang.")
        parent = (
            Path(body.parent_dir).expanduser().resolve()
            if body.parent_dir.strip()
            else (workspaces_root.resolve() if workspaces_root else get_projects_root())
        )
        target_dir = parent / slug
        if target_dir.exists():
            raise HTTPException(409, "Thư mục chuyên đề đã tồn tại. Hãy chọn tên khác.")
        ws = MedLitWorkspace.init_workspace(
            target_dir,
            slug=slug,
            title=body.title.strip(),
            research_question=body.research_question.strip() or body.title.strip(),
        )
        try:
            register_recent_workspace(target_dir)
            extra_roots.append(target_dir)
            return {"ok": True, "path": str(target_dir), "slug": ws.slug, "workspace_uuid": ws.workspace_uuid}
        finally:
            ws.close()

    @app.get("/api/ai/research", dependencies=[Depends(require_ui_token)])
    def research_view(path: str, version: str = ""):
        from .research import reports, usable
        if Path(path).resolve() not in {Path(w["path"]).resolve() for w in discover_workspaces(extra_roots)}:
            raise HTTPException(404, "Không tìm thấy chuyên đề.")
        ws = _open_ws(path, reading=True)
        try:
            papers = ws.list_papers()
            selected = []
            for p in papers:
                if usable(p):
                    item = p.model_dump(include={"paper_id", "title", "doi", "pmid", "year", "journal",
                                                 "evidence_access_level", "download_status", "priority_rationale"})
                    item.update(priority=p.effective_priority.value, has_abstract=bool(p.abstract.strip()))
                    selected.append(item)
            versions, report = [], None
            for item in reports(ws):
                versions.append({"version": item["version"], "created": item["created"]})
                if report is None and (not version or version == item["version"]):
                    report = item
            return dict(workspace=str(ws.workspace_dir), workspace_uuid=ws.workspace_uuid,
                        revision_id=ws.get_head_revision()[1], state=ws.get_discovery_state().value,
                        question=ws.get_meta("research_question"), active=app.state.active_ai(ws.workspace_uuid),
                        warning=ws.get_meta("quick_search_warning", ""),
                        declined=ws.get_meta("ai_fulltext_screening_consent", "") == "false",
                        total=len(papers), papers=sorted(selected, key=lambda p: p["priority"]),
                        report=report, versions=versions,
                        staged=[v["preview"] for v in list(app.state.staged_pdfs.values())
                                if v.get("uid") == ws.workspace_uuid and v.get("quick") and "preview" in v])
        finally:
            ws.close()

    @app.get("/api/workspace/summary")
    def api_workspace_summary(path: str = Query(...)) -> dict[str, Any]:
        ws = _open_ws(path, reading=True)
        try:
            rev_num, rev_id = ws.get_head_revision()
            papers = ws.list_papers()
            all_assets = ws.list_assets()
            assets_by_paper: dict[str, list[dict[str, Any]]] = {}
            for a in all_assets:
                assets_by_paper.setdefault(a.paper_id, []).append(a.model_dump())

            protocol = ws.get_active_protocol()
            prompt_pack = build_prompt_pack(
                topic_title=ws.get_meta("title", ws.slug),
                research_question=ws.get_meta("research_question", ws.slug),
                protocol=protocol,
            )
            corpus_versions = list_corpus_versions(ws)
            preview = compute_corpus_preview(ws)
            prisma = ws.compute_prisma_counts()
            prov = ws.compute_provider_provenance_matrix()
            consent_raw = ws.get_meta("ai_fulltext_screening_consent", "")

            paper_rows = []
            for p in papers:
                p_assets = assets_by_paper.get(p.paper_id, [])
                jats_statuses = [
                    a["table_structure_status"]
                    for a in p_assets
                    if a["asset_role"] == AssetRole.JATS_FULLTEXT_XML.value
                ]
                paper_rows.append(
                    {
                        **p.model_dump(),
                        "effective_priority": p.effective_priority.value,
                        "assets": p_assets,
                        "has_primary_pdf": any(
                            a["asset_role"] == AssetRole.PRIMARY_FULLTEXT_PDF.value for a in p_assets
                        ),
                        "has_jats_xml": bool(jats_statuses),
                        "jats_table_status": jats_statuses[0] if jats_statuses else "NONE",
                    }
                )

            has_signed_corpus = any(
                cv.get("signature_status") == "SIGNED_ED25519" for cv in corpus_versions
            )

            return {
                "workspace_path": str(ws.workspace_dir),
                "workspace_uuid": ws.workspace_uuid,
                "slug": ws.slug,
                "title": ws.get_meta("title", ws.slug),
                "research_question": ws.get_meta("research_question", ""),
                "revision": rev_num,
                "revision_id": rev_id,
                "discovery_state": ws.get_discovery_state().value,
                "manual_review_supported": True,
                "direct_ai": True,
                "active_ai_job": app.state.active_ai(ws.workspace_uuid),
                "ai_fulltext_screening_consent": (
                    True if consent_raw == "true" else (False if consent_raw == "false" else None)
                ),
                "signature_banner": (
                    f"ĐÃ KÝ ED25519 ({len(corpus_versions)} phiên bản Corpus)"
                    if has_signed_corpus
                    else UNSIGNED_BANNER
                ),
                "protocol": protocol.model_dump() if protocol else None,
                "prompt_pack": prompt_pack,
                "prisma_counts": prisma.model_dump(),
                "provider_provenance": prov,
                "corpus_preview": preview,
                "corpus_versions": corpus_versions,
                "key_info": get_researcher_key_info(),
                "papers": paper_rows,
            }
        finally:
            ws.close()

    # ------------------------------------------------------------------
    # Protocol, Report/Bib Import & Background Search/Download Jobs
    # ------------------------------------------------------------------

    @app.post("/api/workspace/protocol", dependencies=[Depends(require_ui_token)])
    def api_save_protocol(payload: dict[str, Any]) -> dict[str, Any]:
        ws_path = str(payload.get("workspace") or "")
        prot_data = payload.get("protocol")
        if not ws_path or not isinstance(prot_data, dict):
            raise HTTPException(status_code=400, detail="Thiếu workspace hoặc dữ liệu protocol.")
        ws = _open_ws(ws_path)
        try:
            prot = ws.save_protocol(prot_data)
            pack = build_prompt_pack(
                topic_title=ws.get_meta("title", ws.slug),
                research_question=prot.research_question,
                protocol=prot,
            )
            write_prompt_pack_files(ws.workspace_dir / "outputs", pack)
            return {"ok": True, "protocol": prot.model_dump()}
        except (ValueError, StateTransitionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            ws.close()

    @app.post("/api/workspace/import-source-file", dependencies=[Depends(require_ui_token)])
    async def api_import_source_file(
        workspace: str = Form(...),
        source_tool: str = Form("chatgpt"),
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        ws = _open_ws(workspace)
        try:
            if ws.get_discovery_state() != DiscoveryState.SEARCHING:
                try:
                    ws.transition_discovery_state(
                        DiscoveryState.SEARCHING, action_note="ui_import_enter_searching"
                    )
                except StateTransitionError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

            fname = Path(file.filename or "uploaded.md").name
            ext = Path(fname).suffix.lower()
            raw_bytes = await file.read()
            tmp_file = ws.workspace_dir / "inbox" / f"imported_{uuid.uuid4().hex[:6]}_{fname}"
            tmp_file.write_bytes(raw_bytes)

            if ext in {".ris", ".bib", ".nbib", ".medline"}:
                cands = import_bibliographic_file(tmp_file)
                stats = merge_candidates_into_workspace(
                    ws,
                    cands,
                    default_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
                    query_or_report_id=fname,
                )
                return {"ok": True, "kind": "bibliographic", "filename": fname, "merge_stats": stats}

            rep = import_research_report(tmp_file, source_tool=source_tool)
            with ws.conn:
                ws.record_discovery_report_no_export(
                    report_id=rep.report_id,
                    source_tool=rep.source_tool,
                    filename=fname,
                    fmt=rep.fmt,
                    sha256=rep.sha256,
                    extracted_ref_count=len(rep.candidates),
                    claims=rep.discovery_claims,
                )
            stats = merge_candidates_into_workspace(
                ws,
                rep.candidates,
                default_verification_status=MetadataVerificationStatus.UNVERIFIED_GHOST,
                query_or_report_id=rep.report_id,
            )
            return {
                "ok": True,
                "kind": "ai_report",
                "filename": fname,
                "extracted_candidates": len(rep.candidates),
                "discovery_claims_saved": len(rep.discovery_claims),
                "merge_stats": stats,
            }
        finally:
            ws.close()

    @app.post("/api/workspace/search-job", dependencies=[Depends(require_ui_token)])
    def api_start_search_job(body: SearchJobRequest) -> dict[str, Any]:
        # Validate workspace opens cleanly before spawning thread
        ws_check = _open_ws(body.workspace)
        ws_dir = ws_check.workspace_dir
        ws_check.close()

        job_id = f"job_sr_{uuid.uuid4().hex[:10]}"
        app.state.jobs[job_id] = {
            "job_id": job_id,
            "kind": "search",
            "workspace": body.workspace,
            "status": "running",
            "message": "Đang khởi chạy tìm kiếm đa nguồn (PubMed + Paper Search MCP)...",
            "started_at": utc_now_iso(),
            "result": None,
            "error": None,
        }

        def _worker() -> None:
            ws = MedLitWorkspace.open_workspace(ws_dir)
            try:
                if ws.get_discovery_state() != DiscoveryState.SEARCHING:
                    ws.transition_discovery_state(DiscoveryState.SEARCHING, action_note="ui_start_search")
                prot = ws.get_active_protocol()
                pm_q = body.pubmed_query.strip() or (
                    prot.search_strategies.get("pubmed", "").strip() if prot else ""
                )
                mcp_q = body.mcp_query.strip() or (
                    prot.search_strategies.get("paper_search_mcp", "").strip() if prot else ""
                )

                all_cands = []
                counts: dict[str, int] = {}
                errors: dict[str, str] = {}
                if pm_q:
                    app.state.jobs[job_id]["message"] = "Đang truy vấn PubMed E-utilities..."
                    pm_cands = search_pubmed_eutilities_structured(pm_q, max_results=body.max_results)
                    counts["pubmed_eutils"] = len(pm_cands)
                    all_cands.extend(pm_cands)
                if mcp_q:
                    app.state.jobs[job_id]["message"] = "Đang truy vấn Paper Search MCP đa nguồn..."
                    by_src = search_via_paper_search_mcp(
                        mcp_q,
                        sources=body.sources,
                        max_results_per_source=body.mcp_per_source,
                        errors_out=errors,
                    )
                    for s_name, s_list in by_src.items():
                        counts[f"mcp_{s_name}"] = len(s_list)
                        all_cands.extend(s_list)

                app.state.jobs[job_id]["message"] = f"Đang loại trùng {len(all_cands)} bản ghi..."
                merge_stats = merge_candidates_into_workspace(
                    ws,
                    all_cands,
                    default_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
                    query_or_report_id="ui_search_batch",
                )
                verify_stats = {}
                if body.verify_metadata:
                    app.state.jobs[job_id]["message"] = "Đang kiểm tra Crossref updated-by & xác minh DOI..."
                    verify_stats = verify_and_enrich_workspace_papers(ws, max_checks=120)

                app.state.jobs[job_id]["status"] = "completed"
                app.state.jobs[job_id]["message"] = "Hoàn tất tìm kiếm, loại trùng và xác minh."
                app.state.jobs[job_id]["result"] = {
                    "source_counts": counts,
                    "source_errors": errors,
                    "merge_stats": merge_stats,
                    "verify_stats": verify_stats,
                }
            except Exception as exc:
                app.state.jobs[job_id]["status"] = "failed"
                app.state.jobs[job_id]["error"] = str(exc)
                app.state.jobs[job_id]["message"] = f"Lỗi: {exc}"
            finally:
                ws.close()

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "job_id": job_id}

    @app.post("/api/workspace/download-job", dependencies=[Depends(require_ui_token)])
    def api_start_download_job(body: DownloadJobRequest) -> dict[str, Any]:
        ws_check = _open_ws(body.workspace)
        ws_dir = ws_check.workspace_dir
        ws_check.close()

        job_id = f"job_dl_{uuid.uuid4().hex[:10]}"
        app.state.jobs[job_id] = {
            "job_id": job_id,
            "kind": "download",
            "workspace": body.workspace,
            "status": "running",
            "message": "Đang kiểm tra Zotero cục bộ và tải JATS XML + PDF Open Access hợp pháp...",
            "started_at": utc_now_iso(),
            "result": None,
            "error": None,
        }

        def _worker() -> None:
            ws = MedLitWorkspace.open_workspace(ws_dir)
            try:
                stats = fetch_legal_fulltexts_for_workspace(
                    ws,
                    max_papers=body.max_papers,
                    deep_mcp_fallback=body.deep_mcp_fallback,
                )
                exp = export_missing_and_prisma_bundle(ws)
                app.state.jobs[job_id]["status"] = "completed"
                app.state.jobs[job_id]["message"] = "Hoàn tất tải toàn văn hợp pháp và cập nhật báo cáo bài thiếu."
                app.state.jobs[job_id]["result"] = {"download_stats": stats, "missing_report": exp}
            except Exception as exc:
                app.state.jobs[job_id]["status"] = "failed"
                app.state.jobs[job_id]["error"] = str(exc)
                app.state.jobs[job_id]["message"] = f"Lỗi: {exc}"
            finally:
                ws.close()

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "job_id": job_id}

    @app.get("/api/jobs/{job_id}")
    def api_job_status(job_id: str) -> dict[str, Any]:
        job = app.state.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ.")
        return job

    # ------------------------------------------------------------------
    # Per-Paper Interactive Actions & Batch PDF Drag-and-Drop with Confirmation
    # ------------------------------------------------------------------

    @app.patch("/api/workspace/paper/{paper_id}", dependencies=[Depends(require_ui_token)])
    def api_patch_paper(paper_id: str, body: PaperPatchRequest) -> dict[str, Any]:
        ws = _open_ws(body.workspace)
        try:
            paper = ws.get_paper(paper_id)
            if paper is None:
                raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu.")

            if body.priority is not None:
                new_p = PriorityTier(body.priority)
                paper.user_priority_override = new_p
                if new_p != PriorityTier.P1 and paper.p1_missing_resolution == P1MissingResolution.UNRESOLVED:
                    paper.p1_missing_resolution = P1MissingResolution.DOWNGRADED_TO_P2

            if body.screening_decision is not None:
                dec = ScreeningDecision(body.screening_decision)
                if body.manual_fulltext:
                    # Late PDF imports can still carry their title/abstract decision.
                    # A human decision on this article must not grant AI consent.
                    if (
                        ws.get_discovery_state() not in {
                            DiscoveryState.AWAITING_USER_REVIEW, DiscoveryState.READY_FOR_LOCK
                        }
                        or paper.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
                        or paper.screening_stage == ScreeningStage.UNSCREENED
                        or paper.screening_decision == ScreeningDecision.EXCLUDED
                        or dec not in {ScreeningDecision.INCLUDED, ScreeningDecision.EXCLUDED}
                    ):
                        raise HTTPException(status_code=409, detail="Hãy cập nhật danh sách trước khi duyệt bài.")
                    paper.screening_stage = ScreeningStage.FULLTEXT
                paper.screening_decision = dec
                if dec == ScreeningDecision.EXCLUDED:
                    code_str = (body.exclusion_reason_code or "OTHER").upper()
                    paper.exclusion_reason_code = (
                        ExclusionReasonCode(code_str)
                        if code_str in ExclusionReasonCode.__members__
                        else ExclusionReasonCode.OTHER
                    )
                    paper.p1_missing_resolution = P1MissingResolution.EXCLUDED
                elif dec == ScreeningDecision.INCLUDED:
                    paper.exclusion_reason_code = None
                    if paper.p1_missing_resolution == P1MissingResolution.EXCLUDED:
                        paper.p1_missing_resolution = (
                            P1MissingResolution.FULLTEXT_OBTAINED
                            if paper.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
                            else P1MissingResolution.UNRESOLVED
                        )

            if body.p1_missing_resolution is not None:
                res_enum = P1MissingResolution(body.p1_missing_resolution)
                paper.p1_missing_resolution = res_enum
                if res_enum == P1MissingResolution.DOWNGRADED_TO_P2:
                    paper.user_priority_override = PriorityTier.P2

            if body.ai_cloud_permitted is not None:
                paper.ai_cloud_permitted = bool(body.ai_cloud_permitted)

            if body.notes is not None:
                paper.notes = body.notes

            ws.save_paper(paper, action_note=f"ui_patch_{paper_id}")
            return {"ok": True, "paper": paper.model_dump(), "effective_priority": paper.effective_priority.value}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            ws.close()

    @app.post("/api/workspace/paper/{paper_id}/retry-download", dependencies=[Depends(require_ui_token)])
    def api_retry_single_download(paper_id: str, workspace: str = Query(...)) -> dict[str, Any]:
        import httpx

        ws = _open_ws(workspace)
        try:
            paper = ws.get_paper(paper_id)
            if paper is None:
                raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu.")
            cfg = UserConfig.load()
            headers = {
                "User-Agent": f"MedLit/0.1 (+https://github.com; mailto:{cfg.unpaywall_email or 'medlit@localhost'})"
            }
            got_jats = False
            got_pdf = False
            with httpx.Client(timeout=15.0, follow_redirects=True, headers=headers) as client:
                epmc_pdfs = _try_resolve_pmcid_via_europepmc(client, paper) if (paper.pmid or paper.doi) else []
                if paper.pmcid:
                    got_jats = _try_fetch_europepmc_jats_xml(client, ws, paper)
                got_pdf = _try_fetch_legal_oa_pdf(
                    client, ws, paper, cfg, extra_pdf_urls=epmc_pdfs, deep_mcp_fallback=False
                )
            ws.export_revision(f"ui_retry_download_{paper_id}")
            reloaded = ws.get_paper(paper_id)
            return {
                "ok": True,
                "got_jats_xml": got_jats,
                "got_pdf": got_pdf,
                "access_level": reloaded.evidence_access_level.value if reloaded else "",
                "missing_reason": reloaded.missing_reason if reloaded else "",
            }
        finally:
            ws.close()

    @app.post("/api/workspace/upload-pdfs", dependencies=[Depends(require_ui_token)])
    async def api_upload_pdfs(
        workspace: str = Form(...),
        target_paper_id: str = Form(""),
        quick: bool = Form(False),
        files: list[UploadFile] = File(...),
    ) -> dict[str, Any]:
        import hashlib
        from ..acquisition.pdf_validator import _title_overlap_score
        from .research import REVIEW, usable, is_full
        ws = _open_ws(workspace)
        try:
            papers = ws.list_papers()
            if quick and ws.get_discovery_state() not in REVIEW:
                raise HTTPException(409, "Hãy hoàn tất tìm bài trước khi bổ sung PDF.")
            hashes = {a.sha256 for a in ws.list_assets()}
            attached: list[dict[str, Any]] = []
            needs_confirmation: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []

            for up in files:
                fname = Path(up.filename or "upload.pdf").name
                data = await up.read(40_000_001 if quick else -1)
                if quick and len(data) > 40_000_000:
                    rejected.append({"file": fname, "reason": "Tệp vượt 40 MB. Hãy dùng bản PDF nhẹ hơn."})
                    continue
                digest = hashlib.sha256(data).hexdigest()
                if quick and digest in hashes:
                    rejected.append({"file": fname, "reason": "Tệp đã có trong chuyên đề."})
                    continue
                try:
                    probe = validate_pdf_bytes_for_paper(data, target_paper=None)
                except Exception:
                    rejected.append({"file": fname, "reason": "Không đọc được PDF. Hãy kiểm tra mật khẩu và tệp."})
                    continue
                if not probe.is_valid_pdf_binary:
                    rejected.append({"file": fname, "reason": probe.rejection_reason})
                    continue

                matched_paper = None
                matched_rep = None

                if quick:
                    if not probe.is_fulltext_l4 or probe.page_count > 170 or probe.total_chars > 100000:
                        rejected.append({"file": fname, "reason": probe.rejection_reason or
                                         "PDF quá dài để AI đọc trọn vẹn. Hãy chọn riêng bài báo."})
                        continue
                    possible = [p for p in papers if usable(p) and not is_full(p)]
                    if not possible:
                        rejected.append({"file": fname, "reason": "Không còn bài thiếu PDF để ghép."})
                        continue
                    def score(p):
                        same = bool(probe.extracted_doi and p.doi == probe.extracted_doi)
                        return (same, _title_overlap_score(p.title, probe.extracted_first_page_snippet))
                    possible.sort(key=score, reverse=True)
                    first = possible[0]
                    rep = validate_pdf_bytes_for_paper(data, target_paper=first)
                    if (rep.is_fulltext_l4 and rep.doi_matched and rep.title_matched
                            and score(first)[0] and score(first)[1] >= 0.75
                            and sum(p.doi == first.doi for p in possible) == 1):
                        matched_paper, matched_rep = first, rep
                    else:
                        staged_id = _stage_pdf(app, fname, data)
                        preview = dict(staged_id=staged_id, file=fname, snippet=probe.extracted_first_page_snippet[:450],
                                       extracted_doi=probe.extracted_doi, reason=rep.rejection_reason or
                                       "Chưa khớp đồng thời DOI và tiêu đề. Hãy chọn đúng bài.",
                                       suggested=[p.paper_id for p in possible])
                        app.state.staged_pdfs[staged_id].update(uid=ws.workspace_uuid, quick=True, preview=preview)
                        needs_confirmation.append(preview)
                        continue
                elif target_paper_id.strip():
                    tp = ws.get_paper(target_paper_id.strip())
                    if tp is None:
                        rejected.append({"file": fname, "reason": f"Không tìm thấy bài đích {target_paper_id}."})
                        continue
                    rep = validate_pdf_bytes_for_paper(data, target_paper=tp)
                    if rep.is_fulltext_l4 and not rep.low_confidence_warning:
                        matched_paper, matched_rep = tp, rep
                    else:
                        staged_id = _stage_pdf(app, fname, data)
                        needs_confirmation.append(
                            {
                                "staged_id": staged_id,
                                "file": fname,
                                "extracted_doi": rep.extracted_doi or "",
                                "snippet": rep.extracted_first_page_snippet,
                                "page_count": rep.page_count,
                                "is_supplement_only": rep.is_supplement_only,
                                "is_scanned": rep.is_scanned_low_text,
                                "reason": rep.rejection_reason,
                                "suggested_candidates": [
                                    {
                                        "paper_id": tp.paper_id,
                                        "title": tp.title,
                                        "year": tp.year,
                                        "doi": tp.doi or "",
                                        "priority": tp.effective_priority.value,
                                        "confidence": rep.match_confidence,
                                    }
                                ],
                            }
                        )
                        continue
                else:
                    # Auto-match across workspace papers
                    if probe.extracted_doi:
                        for p in papers:
                            if p.doi and p.doi == probe.extracted_doi:
                                rep = validate_pdf_bytes_for_paper(data, target_paper=p)
                                if rep.is_fulltext_l4 and not rep.low_confidence_warning:
                                    matched_paper, matched_rep = p, rep
                                break

                    if matched_paper is None:
                        scored = []
                        for p in papers:
                            rep = validate_pdf_bytes_for_paper(data, target_paper=p)
                            scored.append((rep.match_confidence, p, rep))
                        scored.sort(key=lambda item: item[0], reverse=True)
                        if (
                            scored
                            and scored[0][0] >= 0.75
                            and scored[0][2].is_fulltext_l4
                            and not scored[0][2].low_confidence_warning
                            and (len(scored) < 2 or (scored[0][0] - scored[1][0]) >= 0.08)
                        ):
                            matched_paper, matched_rep = scored[0][1], scored[0][2]
                        else:
                            staged_id = _stage_pdf(app, fname, data)
                            top_cands = [
                                {
                                    "paper_id": p.paper_id,
                                    "title": p.title,
                                    "year": p.year,
                                    "doi": p.doi or "",
                                    "priority": p.effective_priority.value,
                                    "confidence": round(sc, 2),
                                }
                                for sc, p, _ in scored[:6]
                            ]
                            needs_confirmation.append(
                                {
                                    "staged_id": staged_id,
                                    "file": fname,
                                    "extracted_doi": probe.extracted_doi or "",
                                    "snippet": probe.extracted_first_page_snippet,
                                    "page_count": probe.page_count,
                                    "is_supplement_only": probe.is_supplement_only,
                                    "is_scanned": probe.is_scanned_low_text,
                                    "reason": (
                                        "Độ tin cậy tự động ghép thấp hoặc không khớp DOI — "
                                        "vui lòng chọn đúng bài tương ứng để xác nhận hoặc hủy."
                                    ),
                                    "suggested_candidates": top_cands,
                                }
                            )
                            continue

                assert matched_paper is not None and matched_rep is not None
                hashes.add(digest)
                _store_validated_pdf(
                    ws,
                    matched_paper,
                    data,
                    matched_rep,
                    status=DownloadStatus.IMPORTED_MANUALLY,
                    origin=f"ui_upload:{fname}",
                )
                attached.append(
                    {
                        "file": fname,
                        "paper_id": matched_paper.paper_id,
                        "title": matched_paper.title,
                        "confidence": matched_rep.match_confidence,
                    }
                )

            if attached:
                ws.export_revision(f"ui_upload_pdfs_{len(attached)}")
            return {
                "ok": True,
                "attached": attached,
                "needs_confirmation": needs_confirmation,
                "rejected": rejected,
            }
        finally:
            ws.close()

    @app.post("/api/workspace/confirm-staged-pdf", dependencies=[Depends(require_ui_token)])
    def api_confirm_staged_pdf(body: ConfirmStagedPdfRequest) -> dict[str, Any]:
        pending = app.state.staged_pdfs.get(body.staged_id)
        if pending and pending.get("quick"):
            from .research import usable, is_full, REVIEW
            current = _open_ws(body.workspace)
            try:
                if pending["uid"] != current.workspace_uuid:
                    raise HTTPException(409, "PDF thuộc chuyên đề khác.")
                if body.action != "discard":
                    candidate = current.get_paper(body.paper_id)
                    if (body.action != "attach_primary" or not candidate or not usable(candidate)
                            or is_full(candidate) or current.get_discovery_state() not in REVIEW):
                        raise HTTPException(409, "Hãy chọn một bài đang thiếu toàn văn.")
                    import hashlib
                    content = Path(pending["path"]).read_bytes()
                    if any(a.sha256 == hashlib.sha256(content).hexdigest() for a in current.list_assets()):
                        raise HTTPException(409, "PDF đã có trong chuyên đề. Hãy bỏ qua tệp trùng.")
                    check = validate_pdf_bytes_for_paper(content, target_paper=candidate)
                    if check.doi_conflict:
                        raise HTTPException(409, "DOI khác với bài đã chọn. Hãy chọn lại hoặc bỏ qua PDF.")
            finally:
                current.close()
        staged = app.state.staged_pdfs.pop(body.staged_id, None)
        if not staged:
            raise HTTPException(status_code=404, detail="Tệp chờ xác nhận đã hết hạn hoặc không tồn tại.")
        staged_path = Path(staged["path"])
        try:
            if body.action == "discard":
                return {"ok": True, "action": "discarded"}
            ws = _open_ws(body.workspace)
            try:
                paper = ws.get_paper(body.paper_id)
                if paper is None:
                    raise HTTPException(status_code=404, detail="Không tìm thấy bài đích.")
                data = staged_path.read_bytes()
                rep = validate_pdf_bytes_for_paper(data, target_paper=paper)
                digest, rel_path, size = ws.vault.store_bytes(data, suffix=".pdf")
                role = (
                    AssetRole.SUPPLEMENTARY_FILE
                    if body.action == "attach_supplement"
                    else AssetRole.PRIMARY_FULLTEXT_PDF
                )
                asset = DocumentAsset(
                    asset_id=f"ast_{uuid.uuid4().hex[:10]}",
                    paper_id=paper.paper_id,
                    asset_role=role,
                    relative_path=rel_path,
                    sha256=digest,
                    byte_size=size,
                    page_count=rep.page_count,
                    extracted_doi=rep.extracted_doi,
                    doi_matched=rep.doi_matched,
                    title_matched=rep.title_matched,
                    match_confidence=rep.match_confidence,
                    low_confidence_warning=rep.low_confidence_warning,
                    is_scanned_or_low_text=rep.is_scanned_low_text,
                    source_origin=f"ui_manual_confirmed:{staged['file']}",
                )
                with ws.conn:
                    ws.add_asset_no_export(asset)
                    if role == AssetRole.PRIMARY_FULLTEXT_PDF:
                        if rep.is_scanned_low_text:
                            paper.evidence_access_level = EvidenceAccessLevel.L3_PARTIAL_OR_SUPPLEMENT
                            paper.download_status = DownloadStatus.SCAN_NEEDS_OCR_REVIEW
                            paper.missing_reason = "PDF ảnh quét đã ghép thủ công — cần OCR/kiểm tra."
                        else:
                            paper.evidence_access_level = EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
                            paper.download_status = DownloadStatus.IMPORTED_MANUALLY
                            paper.missing_reason = ""
                            if paper.p1_missing_resolution == P1MissingResolution.UNRESOLVED:
                                paper.p1_missing_resolution = P1MissingResolution.FULLTEXT_OBTAINED
                    ws._upsert_paper_no_export(paper)
                ws.export_revision(f"ui_confirm_pdf_{paper.paper_id}")
                return {"ok": True, "action": body.action, "paper_id": paper.paper_id, "sha256": digest}
            finally:
                ws.close()
        finally:
            staged_path.unlink(missing_ok=True)

    @app.post("/api/workspace/add-local-paper", dependencies=[Depends(require_ui_token)])
    async def api_add_local_paper(
        workspace: str = Form(...),
        title: str = Form(...),
        authors: str = Form(""),
        year: str = Form(""),
        journal: str = Form(""),
        priority: str = Form("P2"),
        notes: str = Form(""),
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        ws = _open_ws(workspace)
        try:
            fname = Path(file.filename or "local_source.pdf").name
            data = await file.read()
            if not data:
                raise HTTPException(status_code=400, detail="Tài liệu không DOI bắt buộc phải đính kèm tệp nguồn có dữ liệu.")
            tmp_src = ws.workspace_dir / "inbox" / f"local_{uuid.uuid4().hex[:6]}_{fname}"
            tmp_src.write_bytes(data)
            try:
                yr_val = int(year.strip()) if year.strip().isdigit() else None
                au_list = [a.strip() for a in authors.split(";") if a.strip()]
                paper = ws.register_local_non_doi_paper(
                    title=title.strip(),
                    authors=au_list,
                    year=yr_val,
                    journal=journal.strip(),
                    source_file=tmp_src,
                    priority=PriorityTier(priority),
                    notes=notes.strip(),
                )
            finally:
                tmp_src.unlink(missing_ok=True)
            return {
                "ok": True,
                "paper_id": paper.paper_id,
                "verification_status": paper.metadata_verification_status.value,
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            ws.close()

    # ------------------------------------------------------------------
    # Full-Text Screening Consent & Ed25519 Cryptographic Signing
    # ------------------------------------------------------------------

    @app.post("/api/workspace/consent-fulltext", dependencies=[Depends(require_ui_token)])
    def api_consent_fulltext(body: ConsentRequest) -> dict[str, Any]:
        ws = _open_ws(body.workspace)
        try:
            if ((body.workspace_uuid and ws.workspace_uuid != body.workspace_uuid)
                or (body.revision_id and ws.get_head_revision()[1] != body.revision_id)):
                raise HTTPException(409, "Chuyên đề đã thay đổi. Hãy xem lại trước khi cấp quyền.")
            if ws.get_discovery_state() != DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT:
                raise HTTPException(status_code=409, detail="Bước cấp quyền đã thay đổi. Hãy cập nhật chuyên đề.")
            new_state = record_fulltext_screening_consent(
                ws, allow_ai_read_fulltext=body.allow_ai_read_fulltext
            )
            return {
                "ok": True,
                "discovery_state": new_state.value,
                "ai_fulltext_screening_consent": body.allow_ai_read_fulltext,
                "revision_id": ws.get_head_revision()[1],
            }
        except StateTransitionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            ws.close()

    @app.post("/api/security/keygen", dependencies=[Depends(require_ui_token)])
    def api_keygen(body: KeygenRequest) -> dict[str, Any]:
        try:
            info = generate_researcher_keypair(body.passphrase, overwrite=body.overwrite)
            return {"ok": True, **info}
        except SigningError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/workspace/sign-local-paper", dependencies=[Depends(require_ui_token)])
    def api_sign_local_paper(body: SignLocalPaperRequest) -> dict[str, Any]:
        ws = _open_ws(body.workspace)
        try:
            res = sign_local_paper_verification(
                ws,
                paper_id=body.paper_id,
                passphrase=body.passphrase,
                verifier_note=body.verifier_note,
            )
            return {"ok": True, **res}
        except (SigningError, StateTransitionError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            ws.close()

    @app.post("/api/workspace/lock-corpus", dependencies=[Depends(require_ui_token)])
    def api_lock_corpus(body: LockCorpusRequest) -> dict[str, Any]:
        ws = _open_ws(body.workspace)
        try:
            consents = CorpusApprovalConsents(
                approve_corpus_selection=body.approve_corpus_selection,
                allow_ai_deep_analysis=body.allow_ai_deep_analysis,
                allow_notebooklm_upload=body.allow_notebooklm_upload,
            )
            res = lock_and_sign_corpus(
                ws,
                expected_preview_hash=body.corpus_preview_hash,
                consents=consents,
                passphrase=body.passphrase,
            )
            if on_corpus_locked is not None:
                on_corpus_locked(res)
            return {"ok": True, **res}
        except (SigningError, StateTransitionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            ws.close()

    @app.post("/api/workspace/verify-signatures", dependencies=[Depends(require_ui_token)])
    def api_verify_signatures(body: VerifySignaturesRequest) -> dict[str, Any]:
        ws = _open_ws(body.workspace)
        try:
            res = verify_all_workspace_signatures(
                ws,
                expected_fingerprint=body.expected_fingerprint.strip() or None,
            )
            return {"ok": True, **res}
        finally:
            ws.close()

    # ------------------------------------------------------------------
    # Exports, Gold Recall Evaluation, Settings & Doctor
    # ------------------------------------------------------------------

    @app.get("/api/workspace/export/{fmt}")
    def api_export_file(fmt: str, workspace: str = Query(...)) -> FileResponse:
        ws = _open_ws(workspace)
        try:
            if fmt in {"xlsx", "csv", "html"}:
                bundle = export_missing_and_prisma_bundle(ws)
                target = Path(bundle[f"{fmt}_path"])
                return FileResponse(target, filename=target.name)
            if fmt in {"bib", "ris"}:
                bib_res = export_bibtex_and_ris(ws)
                target = Path(str(bib_res[f"{fmt}_path"]))
                return FileResponse(target, filename=target.name)
            if fmt == "prompt-pack":
                prot = ws.get_active_protocol()
                pack = build_prompt_pack(
                    topic_title=ws.get_meta("title", ws.slug),
                    research_question=ws.get_meta("research_question", ws.slug),
                    protocol=prot,
                )
                target = write_prompt_pack_files(ws.workspace_dir / "outputs", pack)
                return FileResponse(target, filename=target.name)
            raise HTTPException(status_code=400, detail=f"Định dạng xuất không hỗ trợ: {fmt}")
        finally:
            ws.close()

    @app.post("/api/workspace/evaluate-recall", dependencies=[Depends(require_ui_token)])
    async def api_evaluate_recall(
        workspace: str = Form(...),
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        ws = _open_ws(workspace)
        try:
            fname = Path(file.filename or "gold.json").name
            tmp_gold = app.state.staged_dir / f"gold_{uuid.uuid4().hex[:8]}_{fname}"
            tmp_gold.write_bytes(await file.read())
            try:
                metrics = evaluate_external_gold_recall(ws, tmp_gold)
                return {"ok": True, "recall_evaluation": metrics}
            finally:
                tmp_gold.unlink(missing_ok=True)
        finally:
            ws.close()

    @app.get("/api/settings")
    def api_get_settings() -> dict[str, Any]:
        cfg = UserConfig.load()
        return {
            "unpaywall_email": cfg.unpaywall_email,
            "openalex_api_key_set": bool(cfg.openalex_api_key),
            "ncbi_api_key_set": bool(cfg.ncbi_api_key),
            "semantic_scholar_api_key_set": bool(cfg.semantic_scholar_api_key),
            "zotero_data_dir": cfg.zotero_data_dir,
            "doctor": run_skill_doctor(),
        }

    @app.post("/api/settings", dependencies=[Depends(require_ui_token)])
    def api_save_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        cfg = UserConfig.load()
        cfg.unpaywall_email = body.unpaywall_email.strip()
        if body.openalex_api_key.strip():
            cfg.openalex_api_key = body.openalex_api_key.strip()
        if body.ncbi_api_key.strip():
            cfg.ncbi_api_key = body.ncbi_api_key.strip()
        if body.semantic_scholar_api_key.strip():
            cfg.semantic_scholar_api_key = body.semantic_scholar_api_key.strip()
        if body.zotero_data_dir.strip():
            cfg.zotero_data_dir = body.zotero_data_dir.strip()
        saved_path = cfg.save()
        return {"ok": True, "saved_to": str(saved_path), "doctor": run_skill_doctor()}

    return app


def _stage_pdf(app: FastAPI, filename: str, data: bytes) -> str:
    staged_id = f"stg_{uuid.uuid4().hex[:10]}"
    staged_path = app.state.staged_dir / f"{staged_id}.pdf"
    staged_path.write_bytes(data)
    app.state.staged_pdfs[staged_id] = {"file": filename, "path": str(staged_path)}
    return staged_id
