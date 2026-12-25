"""Two-level deterministic State Machine for MedLit (Spec v4.1)."""

from __future__ import annotations

from .enums import (
    CorpusVersionState,
    DiscoveryState,
    EvidenceAccessLevel,
    P1MissingResolution,
    PriorityTier,
    ScreeningDecision,
)
from .models import PaperRecord


class StateTransitionError(ValueError):
    """Raised when an invalid state transition or unfulfilled guardrail is attempted."""


ALLOWED_DISCOVERY_TRANSITIONS: dict[DiscoveryState, set[DiscoveryState]] = {
    DiscoveryState.DRAFT: {
        DiscoveryState.PROTOCOL_READY,
        DiscoveryState.FAILED_RETRYABLE,
    },
    DiscoveryState.PROTOCOL_READY: {
        DiscoveryState.PROTOCOL_READY,
        DiscoveryState.SEARCHING,
        DiscoveryState.TITLE_ABSTRACT_SCREENING,
        DiscoveryState.FAILED_RETRYABLE,
    },
    DiscoveryState.SEARCHING: {
        DiscoveryState.SEARCHING,
        DiscoveryState.TITLE_ABSTRACT_SCREENING,
        DiscoveryState.FAILED_RETRYABLE,
    },
    DiscoveryState.TITLE_ABSTRACT_SCREENING: {
        DiscoveryState.TITLE_ABSTRACT_SCREENING,
        DiscoveryState.DOWNLOADING,
        DiscoveryState.AWAITING_USER_REVIEW,
        DiscoveryState.FAILED_RETRYABLE,
    },
    DiscoveryState.DOWNLOADING: {
        DiscoveryState.DOWNLOADING,
        DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT,
        DiscoveryState.AWAITING_USER_REVIEW,
        DiscoveryState.FAILED_RETRYABLE,
    },
    DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT: {
        DiscoveryState.FULLTEXT_SCREENING,
        DiscoveryState.AWAITING_USER_REVIEW,
        DiscoveryState.DOWNLOADING,
        DiscoveryState.SEARCHING,
        DiscoveryState.PROTOCOL_READY,
    },
    DiscoveryState.FULLTEXT_SCREENING: {
        DiscoveryState.FULLTEXT_SCREENING,
        DiscoveryState.AWAITING_USER_REVIEW,
        DiscoveryState.FAILED_RETRYABLE,
    },
    DiscoveryState.AWAITING_USER_REVIEW: {
        DiscoveryState.AWAITING_USER_REVIEW,
        DiscoveryState.PROTOCOL_READY,
        DiscoveryState.SEARCHING,
        DiscoveryState.DOWNLOADING,
        DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT,
        DiscoveryState.READY_FOR_LOCK,
    },
    DiscoveryState.READY_FOR_LOCK: {
        DiscoveryState.READY_FOR_LOCK,
        DiscoveryState.AWAITING_USER_REVIEW,
        DiscoveryState.PROTOCOL_READY,
        DiscoveryState.SEARCHING,
        DiscoveryState.DOWNLOADING,
    },
    DiscoveryState.FAILED_RETRYABLE: set(),  # Resolved dynamically via failed_from_state
}

ALLOWED_CORPUS_TRANSITIONS: dict[CorpusVersionState, set[CorpusVersionState]] = {
    CorpusVersionState.CORPUS_LOCKED: {
        CorpusVersionState.ANALYZING,
    },
    CorpusVersionState.ANALYZING: {
        CorpusVersionState.ANALYZING,
        CorpusVersionState.VERIFYING,
        CorpusVersionState.CORPUS_FAILED_RETRYABLE,
    },
    CorpusVersionState.VERIFYING: {
        CorpusVersionState.VERIFYING,
        CorpusVersionState.COMPLETED,
        CorpusVersionState.CORPUS_FAILED_RETRYABLE,
    },
    CorpusVersionState.COMPLETED: set(),
    CorpusVersionState.CORPUS_FAILED_RETRYABLE: {
        CorpusVersionState.ANALYZING,
        CorpusVersionState.VERIFYING,
    },
}


def validate_discovery_transition(
    current: DiscoveryState,
    target: DiscoveryState,
    *,
    failed_from_state: DiscoveryState | None = None,
    ai_fulltext_screening_consent: bool | None = None,
    papers: list[PaperRecord] | None = None,
) -> DiscoveryState:
    if current == DiscoveryState.FAILED_RETRYABLE:
        if failed_from_state is None:
            raise StateTransitionError("Cannot resume FAILED_RETRYABLE without failed_from_state.")
        if target != failed_from_state and target not in ALLOWED_DISCOVERY_TRANSITIONS.get(
            failed_from_state, set()
        ):
            raise StateTransitionError(
                f"Resume from FAILED_RETRYABLE must return to {failed_from_state}, got {target}."
            )
    else:
        allowed = ALLOWED_DISCOVERY_TRANSITIONS.get(current, set())
        if target not in allowed:
            raise StateTransitionError(
                f"Illegal discovery state transition: {current} -> {target}."
            )

    if target == DiscoveryState.FULLTEXT_SCREENING and ai_fulltext_screening_consent is not True:
        raise StateTransitionError(
            "FULLTEXT_SCREENING requires explicit user consent (ai_fulltext_screening_consent=True)."
        )

    if target == DiscoveryState.READY_FOR_LOCK:
        if papers is None:
            raise StateTransitionError("Papers list required to verify P1 readiness before READY_FOR_LOCK.")
        unresolved = unresolved_p1_papers(papers)
        if unresolved:
            ids = ", ".join(p.paper_id for p in unresolved[:5])
            raise StateTransitionError(
                f"Cannot enter READY_FOR_LOCK while {len(unresolved)} retained P1 paper(s) lack validated full text ({ids})."
            )
    return target


def unresolved_p1_papers(papers: list[PaperRecord]) -> list[PaperRecord]:
    """Returns retained P1 papers lacking L4 full text that have not been explicitly resolved."""
    blocking: list[PaperRecord] = []
    for paper in papers:
        if paper.screening_decision == ScreeningDecision.EXCLUDED:
            continue
        if paper.effective_priority != PriorityTier.P1:
            continue
        if paper.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED:
            continue
        if paper.p1_missing_resolution in {
            P1MissingResolution.FULLTEXT_OBTAINED,
            P1MissingResolution.DOWNGRADED_TO_P2,
            P1MissingResolution.EXCLUDED,
            P1MissingResolution.ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION,
        }:
            continue
        blocking.append(paper)
    return blocking


def validate_corpus_transition(
    current: CorpusVersionState,
    target: CorpusVersionState,
    *,
    allow_ai_deep_analysis: bool = False,
) -> CorpusVersionState:
    allowed = ALLOWED_CORPUS_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise StateTransitionError(
            f"Illegal corpus version state transition: {current} -> {target}."
        )
    if target == CorpusVersionState.ANALYZING and not allow_ai_deep_analysis:
        raise StateTransitionError(
            "Cannot transition CorpusVersion to ANALYZING without signed allow_ai_deep_analysis=True."
        )
    return target
