"""CorpusManifest versioning, preview hashing, Ed25519 locking, and local non-DOI human verification."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

from ..domain.enums import (
    ActorType,
    CorpusVersionState,
    DiscoveryState,
    EvidenceAccessLevel,
    IntegrityFlag,
    MetadataVerificationStatus,
    P1MissingResolution,
    PriorityTier,
    ScreeningDecision,
    SignatureStatus,
)
from ..domain.models import (
    SCHEMA_VERSION,
    CorpusApprovalConsents,
    CorpusManifest,
    CorpusManifestItem,
    PaperRecord,
    utc_now_iso,
)
from ..domain.state_machine import StateTransitionError, unresolved_p1_papers
from ..security.signing import (
    canonical_json_bytes,
    sign_canonical_payload,
    verify_signed_payload,
)
from ..storage.database import MedLitWorkspace
from ..storage.user_config import get_machine_id


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp-{uuid.uuid4().hex}.json"
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def compute_corpus_preview(ws: MedLitWorkspace) -> dict[str, Any]:
    """Computes live Corpus preview, blocking unresolved P1s, and deterministic corpus_preview_hash."""
    papers = ws.list_papers()
    protocol = ws.get_active_protocol()
    protocol_version = protocol.protocol_version if protocol else 0
    prisma = ws.compute_prisma_counts()

    blocking_p1 = unresolved_p1_papers(papers)
    selected_items: list[CorpusManifestItem] = []
    missing_snapshot: list[dict[str, Any]] = []
    excluded_summary: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    pending_local: list[dict[str, Any]] = []

    for p in papers:
        if any(f != IntegrityFlag.CLEAN for f in p.integrity_flags) or p.metadata_verification_status in {
            MetadataVerificationStatus.METADATA_DRIFT,
            MetadataVerificationStatus.UNVERIFIED_GHOST,
            MetadataVerificationStatus.AMBIGUOUS,
        }:
            warnings.append(
                {
                    "paper_id": p.paper_id,
                    "title": p.title,
                    "priority": p.effective_priority.value,
                    "verification": p.metadata_verification_status.value,
                    "integrity_flags": [f.value for f in p.integrity_flags],
                }
            )
        if p.metadata_verification_status == MetadataVerificationStatus.PENDING_HUMAN_CONFIRMATION:
            pending_local.append({"paper_id": p.paper_id, "title": p.title})

        if p.screening_decision == ScreeningDecision.EXCLUDED:
            excluded_summary.append(
                {
                    "paper_id": p.paper_id,
                    "title": p.title,
                    "reason_code": p.exclusion_reason_code.value if p.exclusion_reason_code else "OTHER",
                    "reason": p.screening_reason,
                }
            )
            continue

        assets = ws.list_assets(p.paper_id)
        asset_hashes = sorted({a.sha256 for a in assets})

        if p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED:
            selected_items.append(
                CorpusManifestItem(
                    paper_id=p.paper_id,
                    effective_priority=p.effective_priority,
                    inclusion_mode="FULLTEXT_L4",
                    asset_sha256s=asset_hashes,
                    ai_cloud_permitted=p.ai_cloud_permitted,
                )
            )
        elif p.p1_missing_resolution == P1MissingResolution.ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION:
            selected_items.append(
                CorpusManifestItem(
                    paper_id=p.paper_id,
                    effective_priority=p.effective_priority,
                    inclusion_mode="ABSTRACT_ONLY_WITH_DISCLOSED_LIMITATION",
                    asset_sha256s=asset_hashes,
                    ai_cloud_permitted=p.ai_cloud_permitted,
                )
            )
            missing_snapshot.append(
                {
                    "paper_id": p.paper_id,
                    "title": p.title,
                    "priority": p.effective_priority.value,
                    "resolution": p.p1_missing_resolution.value,
                    "missing_reason": p.missing_reason,
                }
            )
        else:
            missing_snapshot.append(
                {
                    "paper_id": p.paper_id,
                    "title": p.title,
                    "priority": p.effective_priority.value,
                    "resolution": p.p1_missing_resolution.value,
                    "missing_reason": p.missing_reason,
                }
            )

    selected_items.sort(key=lambda it: (it.effective_priority.value, it.paper_id))
    missing_snapshot.sort(key=lambda it: (it["priority"], it["paper_id"]))

    preview_canonical_obj = {
        "workspace_uuid": ws.workspace_uuid,
        "protocol_version": protocol_version,
        "items": [it.model_dump() for it in selected_items],
        "missing_papers_snapshot": missing_snapshot,
    }
    preview_hash = hashlib.sha256(canonical_json_bytes(preview_canonical_obj)).hexdigest()

    can_lock = (
        protocol_version >= 1
        and len(blocking_p1) == 0
        and len(selected_items) > 0
    )

    return {
        "workspace_uuid": ws.workspace_uuid,
        "protocol_version": protocol_version,
        "corpus_preview_hash": preview_hash,
        "can_lock": can_lock,
        "blocking_p1_count": len(blocking_p1),
        "blocking_p1_papers": [
            {"paper_id": p.paper_id, "title": p.title, "year": p.year, "doi": p.doi}
            for p in blocking_p1
        ],
        "selected_total": len(selected_items),
        "selected_fulltext_l4": sum(1 for it in selected_items if it.inclusion_mode == "FULLTEXT_L4"),
        "selected_abstract_only_p1": sum(
            1
            for it in selected_items
            if it.inclusion_mode == "ABSTRACT_ONLY_WITH_DISCLOSED_LIMITATION"
        ),
        "selected_ai_permitted_count": sum(1 for it in selected_items if it.ai_cloud_permitted),
        "missing_total": len(missing_snapshot),
        "excluded_total": len(excluded_summary),
        "warning_count": len(warnings),
        "pending_local_count": len(pending_local),
        "items": [it.model_dump() for it in selected_items],
        "missing_papers_snapshot": missing_snapshot,
        "warnings": warnings,
        "pending_local_papers": pending_local,
        "prisma_counts": prisma.model_dump(),
    }


def _manifest_signable_payload(manifest_dict: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in manifest_dict.items()
        if k not in {"ed25519_signature_hex", "ed25519_public_key_pem", "ed25519_key_fingerprint"}
    }


def lock_and_sign_corpus(
    ws: MedLitWorkspace,
    *,
    expected_preview_hash: str,
    consents: CorpusApprovalConsents,
    passphrase: str,
) -> dict[str, Any]:
    """
    Creates an immutable, Ed25519-signed CorpusManifest vN (human_signed).
    Invoked ONLY by the Local Web UI signing flow (never exposed as a CLI/MCP shortcut).
    """
    if not consents.approve_corpus_selection:
        raise StateTransitionError("Bạn phải tích chọn xác nhận duyệt bộ tài liệu trước khi khóa.")

    preview = compute_corpus_preview(ws)
    if preview["corpus_preview_hash"] != expected_preview_hash:
        raise StateTransitionError(
            "Bộ tài liệu đã thay đổi sau khi tải màn hình duyệt (preview_hash không khớp). "
            "Hãy làm mới và xem lại danh sách trước khi ký khóa."
        )
    if preview["protocol_version"] < 1:
        raise StateTransitionError("Chưa có EligibilityProtocol hoạt động.")
    if preview["blocking_p1_count"] > 0:
        raise StateTransitionError(
            f"Không thể khóa bộ nguồn khi còn {preview['blocking_p1_count']} bài P1 thiếu toàn văn chưa được xử lý."
        )
    if preview["selected_total"] == 0:
        raise StateTransitionError("Không có tài liệu hợp lệ nào trong bộ nguồn để khóa.")

    row = ws.conn.execute(
        "SELECT COALESCE(MAX(manifest_version), 0) AS max_v FROM corpus_versions"
    ).fetchone()
    next_ver = int(row["max_v"]) + 1
    machine_id = get_machine_id()
    short_id = uuid.uuid4().hex[:8]
    now = utc_now_iso()

    unsigned_body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "manifest_version": next_ver,
        "workspace_uuid": ws.workspace_uuid,
        "machine_id": machine_id,
        "protocol_version": preview["protocol_version"],
        "status": CorpusVersionState.CORPUS_LOCKED.value,
        "items": preview["items"],
        "missing_papers_snapshot": preview["missing_papers_snapshot"],
        "prisma_counts": preview["prisma_counts"],
        "consents": consents.model_dump(),
        "actor_type": ActorType.HUMAN_SIGNED.value,
        "signature_status": SignatureStatus.SIGNED_ED25519.value,
        "created_at": now,
    }
    sig_hex, pub_pem, fp = sign_canonical_payload(unsigned_body, passphrase)

    signed_dict = {
        **unsigned_body,
        "ed25519_public_key_pem": pub_pem,
        "ed25519_key_fingerprint": fp,
        "ed25519_signature_hex": sig_hex,
    }
    manifest = CorpusManifest.model_validate(signed_dict)

    filename = f"corpus-v{next_ver:02d}-{short_id}-{machine_id}.json"
    rel_path = f"manifests/{filename}"
    abs_path = ws.workspace_dir / "manifests" / filename
    _atomic_write_json(abs_path, manifest.model_dump())

    with ws.conn:
        ws.conn.execute(
            """
            INSERT INTO corpus_versions(manifest_version, status, signature_status, manifest_rel_path, data_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                manifest.manifest_version,
                manifest.status.value,
                manifest.signature_status.value,
                rel_path,
                manifest.model_dump_json(),
                manifest.created_at,
            ),
        )

    # Transition discovery state to READY_FOR_LOCK if coming from AWAITING_USER_REVIEW, then export revision
    if ws.get_discovery_state() == DiscoveryState.AWAITING_USER_REVIEW:
        ws.transition_discovery_state(
            DiscoveryState.READY_FOR_LOCK,
            action_note=f"lock_corpus_v{next_ver}_signed_ed25519",
        )
    else:
        ws.export_revision(f"lock_corpus_v{next_ver}_signed_ed25519")

    return {
        "manifest": manifest.model_dump(),
        "manifest_path": str(abs_path),
        "manifest_rel_path": rel_path,
        "key_fingerprint": fp,
    }


def sign_local_paper_verification(
    ws: MedLitWorkspace,
    *,
    paper_id: str,
    passphrase: str,
    verifier_note: str = "",
) -> dict[str, Any]:
    """Ed25519-signs confirmation of a non-DOI local paper (must already have an intact vault source file)."""
    paper = ws.get_paper(paper_id)
    if paper is None:
        raise KeyError(f"Không tìm thấy tài liệu {paper_id}.")
    if paper.metadata_verification_status not in {
        MetadataVerificationStatus.PENDING_HUMAN_CONFIRMATION,
        MetadataVerificationStatus.MANUALLY_VERIFIED_LOCAL,
    }:
        raise StateTransitionError(
            "Chỉ áp dụng ký xác minh địa phương cho tài liệu PENDING_HUMAN_CONFIRMATION."
        )
    assets = ws.list_assets(paper_id)
    if not assets:
        raise StateTransitionError(
            "Tài liệu không có DOI bắt buộc phải có tệp nguồn thực tế trong vault/ trước khi ký xác minh."
        )
    for asset in assets:
        if not ws.vault.verify_integrity(asset.relative_path, asset.sha256):
            raise StateTransitionError(
                f"Tệp nguồn {asset.relative_path} bị thiếu hoặc sai mã băm SHA-256."
            )

    machine_id = get_machine_id()
    short_id = uuid.uuid4().hex[:8]
    now = utc_now_iso()
    unsigned_att = {
        "schema_version": SCHEMA_VERSION,
        "attestation_type": "MANUALLY_VERIFIED_LOCAL",
        "workspace_uuid": ws.workspace_uuid,
        "machine_id": machine_id,
        "paper_id": paper.paper_id,
        "title": paper.title,
        "authors": paper.authors,
        "year": paper.year,
        "journal": paper.journal,
        "asset_sha256s": sorted({a.sha256 for a in assets}),
        "verifier_note": verifier_note,
        "actor_type": ActorType.HUMAN_SIGNED.value,
        "created_at": now,
    }
    sig_hex, pub_pem, fp = sign_canonical_payload(unsigned_att, passphrase)
    signed_att = {
        **unsigned_att,
        "ed25519_public_key_pem": pub_pem,
        "ed25519_key_fingerprint": fp,
        "ed25519_signature_hex": sig_hex,
    }
    att_file = ws.workspace_dir / "manifests" / f"local-verify-{paper.paper_id}-{short_id}-{machine_id}.json"
    _atomic_write_json(att_file, signed_att)

    paper.metadata_verification_status = MetadataVerificationStatus.MANUALLY_VERIFIED_LOCAL
    if verifier_note:
        paper.notes = f"{paper.notes} [Ký xác nhận địa phương: {verifier_note}]".strip()
    ws.save_paper(paper, action_note=f"sign_local_paper_{paper.paper_id}")
    return {"attestation_path": str(att_file), "key_fingerprint": fp, "paper_id": paper.paper_id}


def list_corpus_versions(ws: MedLitWorkspace) -> list[dict[str, Any]]:
    rows = ws.conn.execute(
        "SELECT manifest_version, status, signature_status, manifest_rel_path, data_json, created_at "
        "FROM corpus_versions ORDER BY manifest_version DESC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        data = json.loads(r["data_json"])
        out.append(
            {
                "manifest_version": int(r["manifest_version"]),
                "status": str(r["status"]),
                "signature_status": str(r["signature_status"]),
                "manifest_rel_path": str(r["manifest_rel_path"]),
                "created_at": str(r["created_at"]),
                "item_count": len(data.get("items") or []),
                "missing_count": len(data.get("missing_papers_snapshot") or []),
                "consents": data.get("consents") or {},
                "key_fingerprint": data.get("ed25519_key_fingerprint") or "",
            }
        )
    return out


def verify_all_workspace_signatures(
    ws: MedLitWorkspace,
    *,
    expected_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Independently verifies every signed CorpusManifest and local attestation file in workspace/manifests/."""
    manifests_dir = ws.workspace_dir / "manifests"
    results: list[dict[str, Any]] = []
    if manifests_dir.is_dir():
        for file in sorted(manifests_dir.glob("*.json")):
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except Exception as exc:
                results.append(
                    {"file": file.name, "valid_signature": False, "status": "CORRUPT_JSON", "reason": str(exc)}
                )
                continue
            signable = _manifest_signable_payload(data)
            ver = verify_signed_payload(
                signable,
                signature_hex=data.get("ed25519_signature_hex"),
                public_key_pem=data.get("ed25519_public_key_pem"),
                claimed_fingerprint=data.get("ed25519_key_fingerprint"),
                expected_fingerprint=expected_fingerprint,
            )
            results.append(
                {
                    "file": file.name,
                    "kind": data.get("attestation_type") or f"CORPUS_MANIFEST_v{data.get('manifest_version', '?')}",
                    **ver,
                }
            )

    all_valid_crypto = all(r.get("valid_signature") for r in results) if results else True
    all_trusted_fp = (
        all(r.get("fingerprint_matches_expected") for r in results)
        if (results and expected_fingerprint)
        else False
    )
    return {
        "workspace_slug": ws.slug,
        "manifest_files_checked": len(results),
        "expected_fingerprint_supplied": bool(expected_fingerprint),
        "all_signatures_cryptographically_valid": all_valid_crypto,
        "all_fingerprints_match_expected": all_trusted_fp,
        "results": results,
    }
