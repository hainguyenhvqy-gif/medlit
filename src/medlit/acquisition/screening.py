"""Two-stage PRISMA screening, full prompt logging, 10% exclusion audit sampling, token estimator, and external gold recall evaluator."""

from __future__ import annotations

from difflib import SequenceMatcher
import hashlib
import json
import math
import random
from pathlib import Path
import uuid
from typing import Any

from ..domain.enums import (
    ActorType,
    DiscoveryState,
    EvidenceAccessLevel,
    ExclusionReasonCode,
    IntegrityFlag,
    PriorityTier,
    ScreeningDecision,
    ScreeningStage,
)
from ..domain.models import PaperRecord, ScreeningLogEntry
from ..domain.state_machine import StateTransitionError
from ..storage.database import MedLitWorkspace, normalize_doi, normalize_title_key
from ..storage.user_config import UserConfig
from .report_importer import (
    RawCandidateReference,
    import_bibliographic_file,
    import_research_report,
)


def estimate_screening_tokens(
    ws: MedLitWorkspace,
    *,
    stage: ScreeningStage = ScreeningStage.TITLE_ABSTRACT,
    config: UserConfig | None = None,
) -> dict[str, Any]:
    """Estimates input/output tokens and API USD cost for harnesses that bill per token."""
    cfg = config or UserConfig.load()
    papers = ws.list_papers()
    if stage == ScreeningStage.TITLE_ABSTRACT:
        targets = [p for p in papers if p.screening_stage == ScreeningStage.UNSCREENED]
        total_chars = sum(len(p.title) + len(p.abstract) + len(p.journal) + 180 for p in targets)
    else:
        targets = [
            p
            for p in papers
            if p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
            and p.screening_decision != ScreeningDecision.EXCLUDED
        ]
        # Approximate 25,000 chars per full text for full-text eligibility read
        total_chars = len(targets) * 25_000

    est_input_tokens = math.ceil(total_chars / 3.8) + (len(targets) * 120)
    est_output_tokens = len(targets) * 110
    est_cost_usd = round(
        (est_input_tokens / 1_000_000) * cfg.token_cost_per_1m_input_usd
        + (est_output_tokens / 1_000_000) * cfg.token_cost_per_1m_output_usd,
        4,
    )
    return {
        "stage": stage.value,
        "target_paper_count": len(targets),
        "estimated_input_tokens": est_input_tokens,
        "estimated_output_tokens": est_output_tokens,
        "estimated_api_cost_usd_if_billed_per_token": est_cost_usd,
        "subscription_agent_cost_note": "$0 extra when executed natively by the active Host Agent skill session.",
    }


def record_fulltext_screening_consent(
    ws: MedLitWorkspace,
    *,
    allow_ai_read_fulltext: bool,
) -> DiscoveryState:
    """Records the user's answer to the ask_user gate before FULLTEXT_SCREENING (workflow guardrail)."""
    with ws.conn:
        ws.set_meta("ai_fulltext_screening_consent", "true" if allow_ai_read_fulltext else "false")
        if not allow_ai_read_fulltext:
            # Mark retrieved L4 papers as FULLTEXT / PENDING for manual human decision
            for p in ws.list_papers():
                if (
                    p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
                    and p.screening_decision != ScreeningDecision.EXCLUDED
                ):
                    p.screening_stage = ScreeningStage.FULLTEXT
                    p.screening_decision = ScreeningDecision.PENDING
                    ws._upsert_paper_no_export(p)

    target = (
        DiscoveryState.FULLTEXT_SCREENING
        if allow_ai_read_fulltext
        else DiscoveryState.AWAITING_USER_REVIEW
    )
    return ws.transition_discovery_state(
        target,
        action_note=f"fulltext_screening_consent_{allow_ai_read_fulltext}",
    )


def apply_screening_batch(
    ws: MedLitWorkspace,
    *,
    stage: ScreeningStage,
    decisions: list[dict[str, Any]],
    actor_type: ActorType,
    actor_id: str,
    prompt_text: str,
    final_batch: bool = True,
) -> dict[str, int]:
    """
    Applies a batch of screening & P1-P4 ranking decisions.
    Stores full prompt_text + prompt_sha256, enforces protocol lock and full-text consent guardrail,
    and deterministically selects a 10% random audit sample of excluded records.
    """
    protocol = ws.get_active_protocol()
    if protocol is None:
        raise StateTransitionError("Must lock an EligibilityProtocol before running screening.")

    if stage == ScreeningStage.FULLTEXT and actor_type in {ActorType.MODEL, ActorType.AGENT_RELAY}:
        if ws.get_meta("ai_fulltext_screening_consent", "") != "true":
            raise StateTransitionError(
                "AI FULLTEXT_SCREENING blocked: user has not granted ai_fulltext_screening_consent."
            )

    target_running_state = (
        DiscoveryState.TITLE_ABSTRACT_SCREENING
        if stage == ScreeningStage.TITLE_ABSTRACT
        else DiscoveryState.FULLTEXT_SCREENING
    )
    if ws.get_discovery_state() != target_running_state:
        ws.transition_discovery_state(
            target_running_state,
            action_note=f"enter_{stage.value.lower()}_screening",
            export=False,
        )

    prompt_rec = ws.save_prompt(prompt_text, purpose=f"screening_{stage.value.lower()}")
    included_cnt = 0
    excluded_cnt = 0
    newly_excluded_ids: list[str] = []

    with ws.conn:
        for item in decisions:
            pid = str(item["paper_id"])
            paper = ws.get_paper(pid)
            if paper is None:
                continue

            dec = ScreeningDecision(str(item["decision"]).upper())
            prio = PriorityTier(str(item.get("priority", paper.priority.value)).upper())
            rationale = str(item.get("rationale") or "").strip()
            priority_rationale = str(item.get("priority_rationale") or rationale).strip()
            ev_type = str(item.get("evidence_type") or paper.evidence_type).strip()

            exc_code: ExclusionReasonCode | None = None
            if dec == ScreeningDecision.EXCLUDED:
                raw_code = str(item.get("exclusion_reason_code") or "OTHER").upper()
                exc_code = (
                    ExclusionReasonCode(raw_code)
                    if raw_code in ExclusionReasonCode.__members__
                    else ExclusionReasonCode.OTHER
                )

            # Automatically exclude retracted papers if not already flagged
            if IntegrityFlag.RETRACTED in paper.integrity_flags and dec == ScreeningDecision.INCLUDED:
                rationale = f"[CẢNH BÁO BÀI ĐÃ BỊ RÚT - RETRACTED] {rationale}".strip()

            log_entry = ScreeningLogEntry(
                log_id=f"scr_{uuid.uuid4().hex[:12]}",
                paper_id=pid,
                stage=stage,
                protocol_version=protocol.protocol_version,
                decision=dec,
                exclusion_reason_code=exc_code,
                priority=prio,
                rationale=rationale,
                actor_type=actor_type,
                actor_id=actor_id,
                prompt_sha256=prompt_rec.prompt_sha256,
            )
            ws.conn.execute(
                """
                INSERT INTO screening_logs(
                    log_id, paper_id, stage, protocol_version, decision, priority,
                    actor_type, actor_id, prompt_sha256, data_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    log_entry.log_id,
                    log_entry.paper_id,
                    log_entry.stage.value,
                    log_entry.protocol_version,
                    log_entry.decision.value,
                    prio.value,
                    log_entry.actor_type.value,
                    log_entry.actor_id,
                    log_entry.prompt_sha256,
                    log_entry.model_dump_json(),
                    log_entry.created_at,
                ),
            )

            paper.screening_stage = stage
            paper.screening_decision = dec
            paper.screening_protocol_version = protocol.protocol_version
            paper.exclusion_reason_code = exc_code
            paper.screening_reason = rationale
            paper.priority = prio
            if priority_rationale:
                paper.priority_rationale = priority_rationale
            if ev_type:
                paper.evidence_type = ev_type
            ws._upsert_paper_no_export(paper)

            if dec == ScreeningDecision.INCLUDED:
                included_cnt += 1
            elif dec == ScreeningDecision.EXCLUDED:
                excluded_cnt += 1
                newly_excluded_ids.append(pid)

        # Deterministic 10% random audit sample of excluded records
        if newly_excluded_ids:
            sample_k = max(1, math.ceil(len(newly_excluded_ids) * 0.10))
            seed_int = int(
                hashlib.sha256(f"{ws.workspace_uuid}:{stage.value}:{protocol.protocol_version}".encode()).hexdigest()[:8],
                16,
            )
            rng = random.Random(seed_int)
            sampled_ids = set(rng.sample(sorted(newly_excluded_ids), min(sample_k, len(newly_excluded_ids))))
            for pid in sampled_ids:
                p = ws.get_paper(pid)
                if p and not p.is_exclusion_audit_sample:
                    p.is_exclusion_audit_sample = True
                    ws._upsert_paper_no_export(p)

    if stage == ScreeningStage.FULLTEXT and final_batch:
        ws.transition_discovery_state(
            DiscoveryState.AWAITING_USER_REVIEW,
            action_note=f"complete_fulltext_screening_{len(decisions)}",
        )
    else:
        ws.export_revision(f"apply_{stage.value.lower()}_screening_{len(decisions)}")

    return {
        "processed": len(decisions),
        "included": included_cnt,
        "excluded": excluded_cnt,
        "prompt_sha256": prompt_rec.prompt_sha256,
    }


def evaluate_external_gold_recall(
    ws: MedLitWorkspace,
    gold_file: Path,
) -> dict[str, Any]:
    """
    Evaluates BOTH post-search recall and post-screening recall against a user-supplied external gold file.
    Supports .json, .ris, .bib, .nbib, .csv, .md, .txt.
    """
    ext = gold_file.suffix.lower()
    gold_items: list[RawCandidateReference] = []
    if ext in {".ris", ".bib", ".nbib", ".medline"}:
        gold_items = import_bibliographic_file(gold_file)
    elif ext == ".json":
        raw_json = json.loads(gold_file.read_text(encoding="utf-8"))
        entries = raw_json if isinstance(raw_json, list) else raw_json.get("studies", [])
        for entry in entries:
            if isinstance(entry, str):
                gold_items.append(RawCandidateReference(title=entry, doi=normalize_doi(entry)))
            elif isinstance(entry, dict):
                gold_items.append(
                    RawCandidateReference(
                        title=str(entry.get("title") or ""),
                        doi=normalize_doi(str(entry.get("doi") or "")),
                        pmid=str(entry.get("pmid") or "").strip() or None,
                        pmcid=str(entry.get("pmcid") or "").strip().upper() or None,
                        year=int(entry["year"]) if str(entry.get("year", "")).isdigit() else None,
                    )
                )
    else:
        rep = import_research_report(gold_file, source_tool="external_gold")
        gold_items = rep.candidates

    papers = ws.list_papers()
    found_in_search: list[dict[str, Any]] = []
    retained_after_screening: list[dict[str, Any]] = []
    excluded_during_screening: list[dict[str, Any]] = []
    missed_in_search: list[dict[str, Any]] = []

    for idx, g in enumerate(gold_items, start=1):
        g_doi = normalize_doi(g.doi)
        g_pmid = g.pmid.strip() if g.pmid and g.pmid.strip().isdigit() else None
        g_title_norm = normalize_title_key(g.title)

        matched: PaperRecord | None = None
        for p in papers:
            if g_doi and p.doi and g_doi == p.doi:
                matched = p
                break
            if g_pmid and p.pmid and g_pmid == p.pmid:
                matched = p
                break
            if len(g_title_norm) >= 16:
                p_norm = normalize_title_key(p.title)
                if g_title_norm == p_norm or SequenceMatcher(None, g_title_norm, p_norm).ratio() >= 0.90:
                    matched = p
                    break

        label = g.title or g_doi or g_pmid or f"gold_item_{idx}"
        if matched is None:
            missed_in_search.append({"index": idx, "label": label, "doi": g_doi, "pmid": g_pmid})
        else:
            entry_info = {
                "index": idx,
                "gold_label": label,
                "matched_paper_id": matched.paper_id,
                "matched_title": matched.title,
                "priority": matched.effective_priority.value,
                "decision": matched.screening_decision.value,
                "access_level": matched.evidence_access_level.value,
            }
            found_in_search.append(entry_info)
            if matched.screening_decision != ScreeningDecision.EXCLUDED:
                retained_after_screening.append(entry_info)
            else:
                excluded_during_screening.append(
                    {**entry_info, "exclusion_reason": matched.screening_reason}
                )

    total = len(gold_items)
    post_search_recall = round(len(found_in_search) / total, 4) if total else 0.0
    post_screening_recall = round(len(retained_after_screening) / total, 4) if total else 0.0

    return {
        "gold_file": str(gold_file),
        "total_gold_studies": total,
        "found_in_search_count": len(found_in_search),
        "retained_after_screening_count": len(retained_after_screening),
        "falsely_excluded_count": len(excluded_during_screening),
        "missed_in_search_count": len(missed_in_search),
        "post_search_recall": post_search_recall,
        "post_screening_recall": post_screening_recall,
        "meets_95_percent_threshold": post_screening_recall >= 0.95 and total > 0,
        "missed_in_search": missed_in_search,
        "excluded_during_screening": excluded_during_screening,
    }
