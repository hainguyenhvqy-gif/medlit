"""Versioned Pydantic data contracts for MedLit (Spec v4.1, schema_version 1.0)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from .enums import (
    ActorType,
    AssetRole,
    ClaimVerificationStep,
    CorpusVersionState,
    DiscoveryState,
    DownloadStatus,
    EnvelopeState,
    EvidenceAccessLevel,
    ExclusionReasonCode,
    GapVerdict,
    IntegrityFlag,
    MetadataVerificationStatus,
    P1MissingResolution,
    PriorityTier,
    ScreeningDecision,
    ScreeningStage,
    SignatureStatus,
    TableStructureStatus,
)

SCHEMA_VERSION = "1.0"
UNSIGNED_BANNER = "UNSIGNED / CHƯA KÝ XÁC NHẬN NGƯỜI NGHIÊN CỨU (actor=agent_relay)"


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ProviderCapabilities(BaseModel):
    provider_id: str
    supports_native_execution: bool
    supports_web_research: bool
    supports_file_upload: bool
    supports_source_restriction: bool
    supports_research_status: bool
    supports_source_export: bool
    supports_report_export: bool
    supports_resume: bool
    authentication_method: Literal[
        "none", "cli_session", "browser_profile", "api_key", "manual_export"
    ]
    billing_method: Literal[
        "free_public_api", "included_in_subscription", "separate_api_billing"
    ]


class EligibilityProtocol(BaseModel):
    protocol_version: int = Field(ge=1)
    research_question: str = Field(min_length=3)
    synthesis_goal: str = ""
    framework_type: str = "CHARMS-PF"
    population: str = ""
    index_test_or_exposure: str = ""
    comparator: str = ""
    outcomes: list[str] = Field(default_factory=list)
    eligible_study_designs: list[str] = Field(default_factory=list)
    mesh_terms: list[str] = Field(default_factory=list)
    synonyms: list[str] = Field(default_factory=list)
    inclusion_criteria: list[str] = Field(default_factory=list)
    exclusion_criteria: list[str] = Field(default_factory=list)
    search_strategies: dict[str, str] = Field(default_factory=dict)
    year_from: int | None = None
    year_to: int | None = None
    languages: list[str] = Field(default_factory=lambda: ["en", "vi"])
    actor_type: ActorType = ActorType.AGENT_RELAY
    actor_id: str = "agent_relay"
    created_at: str = Field(default_factory=utc_now_iso)


class PromptRecord(BaseModel):
    prompt_sha256: str
    prompt_text: str = Field(min_length=1)
    purpose: str = "screening"
    created_at: str = Field(default_factory=utc_now_iso)

    @model_validator(mode="before")
    @classmethod
    def ensure_hash(cls, data: Any) -> Any:
        if isinstance(data, dict):
            text = str(data.get("prompt_text") or "")
            if not text.strip():
                raise ValueError("prompt_text must be stored in full and cannot be empty.")
            expected = sha256_text(text)
            supplied = data.get("prompt_sha256")
            if supplied and supplied != expected:
                raise ValueError("prompt_sha256 does not match prompt_text.")
            data["prompt_sha256"] = expected
        return data


class DocumentAsset(BaseModel):
    asset_id: str
    paper_id: str
    asset_role: AssetRole
    relative_path: str
    sha256: str
    mime_type: str = "application/pdf"
    byte_size: int = Field(ge=0)
    page_count: int | None = None
    extracted_doi: str | None = None
    extracted_title: str | None = None
    doi_matched: bool = False
    title_matched: bool = False
    match_confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    low_confidence_warning: bool = False
    is_scanned_or_low_text: bool = False
    table_structure_status: TableStructureStatus = TableStructureStatus.NONE
    source_origin: str = ""
    created_at: str = Field(default_factory=utc_now_iso)


class PaperProvenance(BaseModel):
    provenance_id: str
    paper_id: str
    provider_id: str
    source_name: str
    query_or_report_id: str = ""
    raw_reference: str = ""
    raw_url: str = ""
    discovered_at: str = Field(default_factory=utc_now_iso)


class ScreeningLogEntry(BaseModel):
    log_id: str
    paper_id: str
    stage: ScreeningStage
    protocol_version: int = Field(ge=1)
    decision: ScreeningDecision
    exclusion_reason_code: ExclusionReasonCode | None = None
    priority: PriorityTier | None = None
    rationale: str = ""
    actor_type: ActorType
    actor_id: str
    prompt_sha256: str | None = None
    is_audit_sample: bool = False
    created_at: str = Field(default_factory=utc_now_iso)

    @model_validator(mode="after")
    def validate_screening_rules(self) -> ScreeningLogEntry:
        if self.actor_type == ActorType.MODEL and not self.prompt_sha256:
            raise ValueError("Model screening decisions must record prompt_sha256 (with full prompt_text in PROMPTS).")
        if self.decision == ScreeningDecision.EXCLUDED and self.exclusion_reason_code is None:
            raise ValueError("Excluded screening decisions must record an exclusion_reason_code.")
        return self


class PaperRecord(BaseModel):
    paper_id: str
    title: str
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    journal: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    article_number: str = ""
    abstract: str = ""
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    pii: str | None = None
    openalex_id: str | None = None
    publication_types: list[str] = Field(default_factory=list)
    evidence_type: str = ""
    publisher_url: str = ""
    pubmed_url: str = ""
    pmc_url: str = ""
    open_access_url: str = ""

    # 5 orthogonal axes
    metadata_verification_status: MetadataVerificationStatus = (
        MetadataVerificationStatus.UNVERIFIED_GHOST
    )
    screening_stage: ScreeningStage = ScreeningStage.UNSCREENED
    screening_decision: ScreeningDecision = ScreeningDecision.PENDING
    screening_protocol_version: int | None = None
    exclusion_reason_code: ExclusionReasonCode | None = None
    screening_reason: str = ""
    priority: PriorityTier = PriorityTier.P3
    priority_rationale: str = ""
    user_priority_override: PriorityTier | None = None
    p1_missing_resolution: P1MissingResolution = P1MissingResolution.UNRESOLVED

    evidence_access_level: EvidenceAccessLevel = EvidenceAccessLevel.L0_MENTIONED_ONLY
    download_status: DownloadStatus = DownloadStatus.NOT_ATTEMPTED
    missing_reason: str = ""

    integrity_flags: list[IntegrityFlag] = Field(
        default_factory=lambda: [IntegrityFlag.CLEAN]
    )
    retraction_or_update_details: list[dict[str, Any]] = Field(default_factory=list)
    related_work_links: list[dict[str, str]] = Field(default_factory=list)
    cohort_cluster_id: str | None = None
    cohort_signature_hint: str = ""

    methodological_assessment: dict[str, Any] | None = None
    ai_cloud_permitted: bool = True
    is_exclusion_audit_sample: bool = False
    notes: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    @property
    def effective_priority(self) -> PriorityTier:
        return self.user_priority_override or self.priority

    @model_validator(mode="after")
    def validate_methodological_and_local_rules(self) -> PaperRecord:
        if (
            self.methodological_assessment is not None
            and self.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        ):
            raise ValueError(
                "Methodological quality assessment is prohibited when full text (< L4) is unavailable."
            )
        return self


class DiscoveryClaim(BaseModel):
    claim_id: str
    report_id: str
    claim_text: str
    category: str = "finding"
    cited_raw_refs: list[str] = Field(default_factory=list)
    resolved_paper_ids: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)


class PrismaCounts(BaseModel):
    records_identified: int = 0
    records_from_databases: int = 0
    records_from_ai_reports: int = 0
    records_from_bibliographic_imports: int = 0
    duplicates_removed: int = 0
    records_screened_title_abstract: int = 0
    records_excluded_title_abstract: int = 0
    reports_sought_for_retrieval: int = 0
    reports_not_retrieved: int = 0
    reports_assessed_fulltext: int = 0
    reports_awaiting_fulltext_screening: int = 0
    reports_excluded_fulltext: int = 0
    fulltext_exclusion_reasons: dict[str, int] = Field(default_factory=dict)
    reports_included_total: int = 0
    studies_included_independent_cohorts: int = 0
    exclusion_audit_sample_count: int = 0


class CorpusApprovalConsents(BaseModel):
    approve_corpus_selection: bool = False
    allow_ai_deep_analysis: bool = False
    allow_notebooklm_upload: bool = False


class CorpusManifestItem(BaseModel):
    paper_id: str
    effective_priority: PriorityTier
    inclusion_mode: Literal["FULLTEXT_L4", "ABSTRACT_ONLY_WITH_DISCLOSED_LIMITATION"]
    asset_sha256s: list[str] = Field(default_factory=list)
    ai_cloud_permitted: bool = True


class CorpusManifest(BaseModel):
    schema_version: str = SCHEMA_VERSION
    manifest_version: int = Field(ge=1)
    workspace_uuid: str
    machine_id: str
    protocol_version: int = Field(ge=1)
    status: CorpusVersionState = CorpusVersionState.CORPUS_LOCKED
    items: list[CorpusManifestItem] = Field(default_factory=list)
    missing_papers_snapshot: list[dict[str, Any]] = Field(default_factory=list)
    prisma_counts: PrismaCounts
    consents: CorpusApprovalConsents = Field(default_factory=CorpusApprovalConsents)
    actor_type: ActorType = ActorType.AGENT_RELAY
    signature_status: SignatureStatus = SignatureStatus.UNSIGNED_AGENT_RELAY
    ed25519_public_key_pem: str | None = None
    ed25519_key_fingerprint: str | None = None
    ed25519_signature_hex: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)

    @model_validator(mode="after")
    def enforce_unsigned_consent_lock(self) -> CorpusManifest:
        is_signed = (
            self.signature_status == SignatureStatus.SIGNED_ED25519
            and self.actor_type == ActorType.HUMAN_SIGNED
            and bool(self.ed25519_signature_hex)
            and bool(self.ed25519_public_key_pem)
        )
        if not is_signed:
            if self.consents.allow_ai_deep_analysis or self.consents.allow_notebooklm_upload:
                raise ValueError(
                    "Unsigned manifests must keep allow_ai_deep_analysis=False and allow_notebooklm_upload=False."
                )
        return self


class VerificationTrailItem(BaseModel):
    step: ClaimVerificationStep
    actor_type: ActorType
    actor_id: str
    source_asset_sha256: str = ""
    locator: str = ""
    prompt_sha256: str | None = None
    note: str = ""
    timestamp: str = Field(default_factory=utc_now_iso)

    @model_validator(mode="after")
    def block_non_human_verified(self) -> VerificationTrailItem:
        if (
            self.step == ClaimVerificationStep.HUMAN_VERIFIED
            and self.actor_type != ActorType.HUMAN_SIGNED
        ):
            raise ValueError("HUMAN_VERIFIED requires actor_type == HUMAN_SIGNED.")
        return self


class ClaimCitationAnchor(BaseModel):
    paper_id: str
    asset_sha256: str
    page_number: int | None = Field(default=None, ge=1)
    xml_element_id: str = ""
    section: str = ""
    table_or_figure: str = ""
    verbatim_quote: str = Field(min_length=1)


class EvidenceClaim(BaseModel):
    schema_version: str = SCHEMA_VERSION
    claim_id: str
    corpus_version: int = Field(ge=1)
    claim_text: str
    claim_kind: Literal["quantitative", "recommendation", "general"] = "general"
    supporting_paper_ids: list[str] = Field(default_factory=list)
    contradicting_paper_ids: list[str] = Field(default_factory=list)
    citations: list[ClaimCitationAnchor] = Field(default_factory=list)
    quantities: list[dict[str, Any]] = Field(default_factory=list)
    verification_trail: list[VerificationTrailItem] = Field(default_factory=list)

    def to_deeppresenter_v2_claim(self, source_id_map: dict[str, str]) -> dict[str, Any]:
        """Maps an EvidenceClaim to DeepPresenter Hybrid V2 slidespec.json claim format."""
        if not self.citations:
            raise ValueError(f"Claim {self.claim_id} has no citation anchors.")
        anchor = self.citations[0]
        dp_source_id = source_id_map.get(anchor.paper_id, anchor.paper_id)
        pages = [anchor.page_number] if anchor.page_number else [1]
        source_obj: dict[str, Any] = {"source_id": dp_source_id, "pages": pages}
        locator = " · ".join(
            part for part in [anchor.section, anchor.table_or_figure] if part
        )
        if locator:
            source_obj["locator"] = locator
        return {
            "text": self.claim_text,
            "source": source_obj,
            "quote": anchor.verbatim_quote,
        }

    def to_medical_academic_studio_claim(
        self, paper_lookup: dict[str, PaperRecord]
    ) -> dict[str, Any]:
        """Maps an EvidenceClaim to Medical Academic Studio core/model.mjs claim format."""
        has_human = any(
            v.step == ClaimVerificationStep.HUMAN_VERIFIED for v in self.verification_trail
        )
        has_conflict = any(
            v.step == ClaimVerificationStep.CONFLICTING for v in self.verification_trail
        )
        status = "conflicting" if has_conflict else ("verified" if has_human else "supported")
        refs = []
        for anchor in self.citations:
            paper = paper_lookup.get(anchor.paper_id)
            locator = (
                f"Trang {anchor.page_number}"
                if anchor.page_number
                else (anchor.xml_element_id or anchor.section or "Toàn văn")
            )
            refs.append(
                {
                    "sourceId": anchor.paper_id,
                    "revision": anchor.asset_sha256,
                    "locator": locator,
                    "quote": anchor.verbatim_quote,
                    "source": {
                        "title": paper.title if paper else "",
                        "authors": ", ".join(paper.authors) if paper else "",
                        "journal": paper.journal if paper else "",
                        "year": paper.year if paper else None,
                        "doi": paper.doi if paper else None,
                        "pmid": paper.pmid if paper else None,
                    },
                }
            )
        return {
            "id": self.claim_id,
            "text": self.claim_text,
            "kind": self.claim_kind,
            "status": status,
            "refs": refs,
        }


class EvidenceGapItem(BaseModel):
    discovery_claim_id: str
    initial_claim_text: str
    verdict: GapVerdict
    post_fulltext_finding: str
    decisive_paper_ids: list[str] = Field(default_factory=list)


class CliStateEnvelope(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: bool = True
    workspace_slug: str = ""
    workspace_uuid: str = ""
    revision: int = 0
    revision_id: str = ""
    machine_id: str = ""
    discovery_state: DiscoveryState = DiscoveryState.DRAFT
    corpus_versions: list[dict[str, Any]] = Field(default_factory=list)
    state: EnvelopeState = EnvelopeState.OK
    signature_banner: str = UNSIGNED_BANNER
    prisma_counts: PrismaCounts = Field(default_factory=PrismaCounts)
    missing_priority_counts: dict[str, int] = Field(default_factory=dict)
    provider_provenance: dict[str, Any] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)
    ui_url: str | None = None
    ask_user: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    next_action: str = ""
    next_argv: list[str] = Field(default_factory=list)
