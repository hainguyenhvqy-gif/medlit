"""Automated tests for MedLit Milestone 1b: Ed25519 signing, off-machine fingerprint verification, and FastAPI Local Web UI."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pymupdf as fitz
import pytest

from medlit.acquisition.corpus_manager import verify_all_workspace_signatures
from medlit.acquisition.deduplicator import merge_candidates_into_workspace
from medlit.acquisition.report_importer import RawCandidateReference
from medlit.acquisition.screening import apply_screening_batch
from medlit.domain.enums import (
    ActorType,
    DiscoveryState,
    EvidenceAccessLevel,
    MetadataVerificationStatus,
    ScreeningStage,
    SignatureStatus,
)
from medlit.interfaces.cli import main as cli_main
from medlit.interfaces.web_server import create_app
from medlit.security.signing import (
    SigningError,
    generate_researcher_keypair,
    private_key_path,
    sign_canonical_payload,
    verify_signed_payload,
)
from medlit.storage.database import MedLitWorkspace


@pytest.fixture()
def m1b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "medlit_home"
    db_root = tmp_path / "local_db_root"
    monkeypatch.setenv("MEDLIT_HOME", str(home))
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(db_root))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "machine_m1b")
    return {"tmp": tmp_path, "home": home, "db_root": db_root}


def _make_pdf(title: str, doi: str, pages: int = 3) -> bytes:
    doc = fitz.open()
    try:
        for i in range(pages):
            pg = doc.new_page()
            txt = (
                f"{title}\nDOI: {doi}\nPage {i + 1}\n\n"
                + ("Pre-treatment 18F-FDG PET/CT MTV and TLG prognostic survival analysis in ESCC. " * 10)
            )
            rc = pg.insert_textbox(fitz.Rect(40, 40, 550, 780), txt, fontsize=10)
            assert rc >= 0
        return doc.tobytes()
    finally:
        doc.close()


# ----------------------------------------------------------------------
# 1. Ed25519 Cryptographic Signing, Tamper Detection & Rogue Keypair Detection
# ----------------------------------------------------------------------


def test_ed25519_passphrase_policy_tamper_and_rogue_fingerprint_detection(
    m1b_env: dict[str, Path],
) -> None:
    # Short 6-digit PIN MUST be rejected
    with pytest.raises(SigningError, match="12"):
        generate_researcher_keypair("123456")

    good_pass = "YHocThucChung#2026!LongPass"
    info = generate_researcher_keypair(good_pass)
    fp_trusted = info["fingerprint"]
    assert len(fp_trusted) == 64

    # Private key on disk must be encrypted PEM and never contain the passphrase
    raw_priv_disk = private_key_path().read_text(encoding="utf-8")
    assert "BEGIN ENCRYPTED PRIVATE KEY" in raw_priv_disk
    assert good_pass not in raw_priv_disk

    # Wrong passphrase fails decryption
    payload = {"manifest_version": 1, "items": ["pap_1"], "allow_ai_deep_analysis": True}
    with pytest.raises(SigningError):
        sign_canonical_payload(payload, "WrongPassphrase12345")

    sig_hex, pub_pem, fp = sign_canonical_payload(payload, good_pass)
    assert fp == fp_trusted

    # Valid signature + matching expected off-machine fingerprint -> VERIFIED_TRUSTED_ED25519
    ver_ok = verify_signed_payload(
        payload,
        signature_hex=sig_hex,
        public_key_pem=pub_pem,
        claimed_fingerprint=fp,
        expected_fingerprint=fp_trusted,
    )
    assert ver_ok["status"] == "VERIFIED_TRUSTED_ED25519"
    assert ver_ok["valid_signature"] is True
    assert ver_ok["fingerprint_matches_expected"] is True

    # Tampering 1 field (flipping allow_notebooklm_upload) -> INVALID_SIGNATURE
    tampered = {**payload, "allow_notebooklm_upload": True}
    ver_bad = verify_signed_payload(
        tampered,
        signature_hex=sig_hex,
        public_key_pem=pub_pem,
        claimed_fingerprint=fp,
        expected_fingerprint=fp_trusted,
    )
    assert ver_bad["status"] == "INVALID_SIGNATURE"
    assert ver_bad["valid_signature"] is False

    # Rogue agent generates its OWN Ed25519 keypair and self-signs -> caught by expected_fingerprint!
    rogue_info = generate_researcher_keypair("RogueAgentKeyphrase#9999", overwrite=True)
    rogue_sig, rogue_pub, rogue_fp = sign_canonical_payload(payload, "RogueAgentKeyphrase#9999")
    assert rogue_fp != fp_trusted
    ver_rogue = verify_signed_payload(
        payload,
        signature_hex=rogue_sig,
        public_key_pem=rogue_pub,
        claimed_fingerprint=rogue_fp,
        expected_fingerprint=fp_trusted,
    )
    assert ver_rogue["status"] == "UNTRUSTED_KEY_FINGERPRINT"
    assert ver_rogue["fingerprint_matches_expected"] is False


# ----------------------------------------------------------------------
# 2. Full FastAPI Local Web UI End-to-End Flow (CSRF, Batch PDF, Local Paper, Corpus Lock v1 -> v2, Bib/RIS, Gold Recall)
# ----------------------------------------------------------------------


def test_web_ui_interactive_flows_and_ed25519_corpus_locking(m1b_env: dict[str, Path]) -> None:
    tmp = m1b_env["tmp"]
    ws_dir = tmp / "workspaces" / "escc-ui-test"
    ws = MedLitWorkspace.init_workspace(ws_dir, slug="escc-ui-test", title="ESCC UI Test")
    ws.save_protocol({"research_question": "Does baseline MTV predict OS in ESCC?"})
    merge_candidates_into_workspace(
        ws,
        [
            RawCandidateReference(
                title="Prognostic impact of pretreatment MTV in ESCC cohort A",
                authors=["Nguyen A", "Tran B"],
                year=2025,
                journal="Eur J Nucl Med",
                doi="10.1007/s00259-025-00001-1",
                pmid="40000001",
            ),
            RawCandidateReference(
                title="Paywalled multicenter TLG study in esophageal squamous carcinoma",
                authors=["Suzuki K"],
                year=2024,
                journal="J Nucl Med",
                doi="10.2967/jnumed.124.00002",
                pmid="40000002",
            ),
        ],
        default_verification_status=MetadataVerificationStatus.VERIFIED_ACADEMIC,
    )
    papers = ws.list_papers()
    p_one = next(p for p in papers if p.doi == "10.1007/s00259-025-00001-1")
    p_two = next(p for p in papers if p.doi == "10.2967/jnumed.124.00002")

    apply_screening_batch(
        ws,
        stage=ScreeningStage.TITLE_ABSTRACT,
        decisions=[
            {"paper_id": p_one.paper_id, "decision": "INCLUDED", "priority": "P1", "rationale": "Core ESCC MTV study."},
            {"paper_id": p_two.paper_id, "decision": "INCLUDED", "priority": "P1", "rationale": "Core ESCC TLG study."},
        ],
        actor_type=ActorType.MODEL,
        actor_id="test-screener",
        prompt_text="Full test rubric text for M1b UI test.",
    )
    ws.transition_discovery_state(DiscoveryState.DOWNLOADING)
    ws.transition_discovery_state(DiscoveryState.AWAITING_USER_REVIEW)
    ws.close()

    locked_events: list[dict] = []
    app = create_app(
        initial_workspace=ws_dir,
        workspaces_root=tmp / "workspaces",
        on_corpus_locked=lambda res: locked_events.append(res),
    )
    client = TestClient(app)
    token = app.state.ui_session_token
    hdrs = {"X-MedLit-UI-Token": token}

    # 1. HTML loads cleanly with injected token and static assets
    r_idx = client.get("/")
    assert r_idx.status_code == 200
    assert f'window.__MEDLIT_TOKEN__ = "{token}";' in r_idx.text
    assert 'window.__MEDLIT_INITIAL_WORKSPACE__ = "' in r_idx.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200

    # 2. Mutating endpoint WITHOUT X-MedLit-UI-Token MUST be blocked (403)
    r_unauth = client.post("/api/security/keygen", json={"passphrase": "LongPassphrase#2026!"})
    assert r_unauth.status_code == 403

    # 3. Generate Researcher Ed25519 keypair via Web UI
    passphrase = "DoctorResearchKey#2026!"
    r_kg = client.post("/api/security/keygen", headers=hdrs, json={"passphrase": passphrase})
    assert r_kg.status_code == 200
    trusted_fp = r_kg.json()["fingerprint"]

    # 4. Batch PDF drag-and-drop: 1 matching PDF + 1 WRONG-DOI PDF -> wrong one staged for manual confirmation!
    good_pdf = _make_pdf(p_one.title, "10.1007/s00259-025-00001-1")
    wrong_pdf = _make_pdf("Completely unrelated dermatology case", "10.9999/wrong.paper")
    r_up = client.post(
        "/api/workspace/upload-pdfs",
        headers=hdrs,
        data={"workspace": str(ws_dir), "target_paper_id": ""},
        files=[
            ("files", ("cohort_a.pdf", good_pdf, "application/pdf")),
            ("files", ("wrong_drop.pdf", wrong_pdf, "application/pdf")),
        ],
    )
    assert r_up.status_code == 200
    up_json = r_up.json()
    assert len(up_json["attached"]) == 1
    assert up_json["attached"][0]["paper_id"] == p_one.paper_id
    assert len(up_json["needs_confirmation"]) == 1

    # Discard the mismatched staged PDF
    staged_id = up_json["needs_confirmation"][0]["staged_id"]
    r_disc = client.post(
        "/api/workspace/confirm-staged-pdf",
        headers=hdrs,
        json={"workspace": str(ws_dir), "staged_id": staged_id, "action": "discard"},
    )
    assert r_disc.status_code == 200

    # 5. Add a local Vietnamese non-DOI paper -> starts PENDING_HUMAN_CONFIRMATION -> sign with Ed25519 -> MANUALLY_VERIFIED_LOCAL
    vn_pdf = _make_pdf("Nghiên cứu giá trị MTV PET/CT ung thư thực quản tại BV 108", "no-doi")
    r_loc = client.post(
        "/api/workspace/add-local-paper",
        headers=hdrs,
        data={
            "workspace": str(ws_dir),
            "title": "Nghiên cứu giá trị MTV PET/CT ung thư thực quản tại BV 108",
            "authors": "Nguyễn Hải; Trần An",
            "year": "2025",
            "journal": "Tạp chí Y học Việt Nam",
            "priority": "P2",
        },
        files={"file": ("bv108_2025.pdf", vn_pdf, "application/pdf")},
    )
    assert r_loc.status_code == 200
    assert r_loc.json()["verification_status"] == MetadataVerificationStatus.PENDING_HUMAN_CONFIRMATION.value
    local_pid = r_loc.json()["paper_id"]

    r_sloc = client.post(
        "/api/workspace/sign-local-paper",
        headers=hdrs,
        json={
            "workspace": str(ws_dir),
            "paper_id": local_pid,
            "passphrase": passphrase,
            "verifier_note": "Đã đối chiếu bản PDF in chính thức.",
        },
    )
    assert r_sloc.status_code == 200

    # 6. Locking Corpus MUST BE BLOCKED while p_two (P1) is still missing full text!
    summary1 = client.get("/api/workspace/summary", params={"path": str(ws_dir)}).json()
    assert summary1["corpus_preview"]["can_lock"] is False
    assert summary1["corpus_preview"]["blocking_p1_count"] == 1

    r_lock_blocked = client.post(
        "/api/workspace/lock-corpus",
        headers=hdrs,
        json={
            "workspace": str(ws_dir),
            "corpus_preview_hash": summary1["corpus_preview"]["corpus_preview_hash"],
            "approve_corpus_selection": True,
            "allow_ai_deep_analysis": True,
            "allow_notebooklm_upload": False,
            "passphrase": passphrase,
        },
    )
    assert r_lock_blocked.status_code == 400
    assert "P1" in r_lock_blocked.json()["detail"]

    # 7. Resolve p_two explicitly as ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION -> stale preview_hash MUST fail!
    r_res = client.patch(
        f"/api/workspace/paper/{p_two.paper_id}",
        headers=hdrs,
        json={"workspace": str(ws_dir), "p1_missing_resolution": "ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION"},
    )
    assert r_res.status_code == 200

    r_stale = client.post(
        "/api/workspace/lock-corpus",
        headers=hdrs,
        json={
            "workspace": str(ws_dir),
            "corpus_preview_hash": summary1["corpus_preview"]["corpus_preview_hash"],  # STALE!
            "approve_corpus_selection": True,
            "allow_ai_deep_analysis": True,
            "allow_notebooklm_upload": False,
            "passphrase": passphrase,
        },
    )
    assert r_stale.status_code == 400
    assert "preview_hash" in r_stale.json()["detail"]

    # 8. Refresh summary and lock Corpus v1 with valid Ed25519 signature!
    summary2 = client.get("/api/workspace/summary", params={"path": str(ws_dir)}).json()
    assert summary2["corpus_preview"]["can_lock"] is True
    r_lock_ok = client.post(
        "/api/workspace/lock-corpus",
        headers=hdrs,
        json={
            "workspace": str(ws_dir),
            "corpus_preview_hash": summary2["corpus_preview"]["corpus_preview_hash"],
            "approve_corpus_selection": True,
            "allow_ai_deep_analysis": True,
            "allow_notebooklm_upload": False,
            "passphrase": passphrase,
        },
    )
    assert r_lock_ok.status_code == 200
    locked = r_lock_ok.json()
    assert locked["manifest"]["manifest_version"] == 1
    assert locked["manifest"]["signature_status"] == SignatureStatus.SIGNED_ED25519.value
    assert locked["manifest"]["consents"]["allow_ai_deep_analysis"] is True
    assert locked["manifest"]["consents"]["allow_notebooklm_upload"] is False
    assert "machine_m1b" in locked["manifest_rel_path"]
    assert len(locked_events) == 1

    # 9. Verify all signatures independently (both via Web UI and CLI verify-signatures) with trusted fingerprint
    r_ver = client.post(
        "/api/workspace/verify-signatures",
        headers=hdrs,
        json={"workspace": str(ws_dir), "expected_fingerprint": trusted_fp},
    )
    assert r_ver.status_code == 200
    v_data = r_ver.json()
    assert v_data["manifest_files_checked"] == 2  # Corpus v1 + local paper attestation
    assert v_data["all_signatures_cryptographically_valid"] is True
    assert v_data["all_fingerprints_match_expected"] is True
    assert cli_main(["verify-signatures", "--workspace", str(ws_dir), "--expected-fingerprint", trusted_fp, "--json"]) == 0

    # 10. Exports (.xlsx, .csv, .html, .bib, .ris, prompt-pack) & Gold Recall UI endpoint all succeed
    for fmt in ("xlsx", "csv", "html", "bib", "ris", "prompt-pack"):
        r_exp = client.get(f"/api/workspace/export/{fmt}", params={"workspace": str(ws_dir)})
        assert r_exp.status_code == 200
        assert len(r_exp.content) > 50

    gold_bytes = json.dumps([{"doi": "10.1007/s00259-025-00001-1"}, {"doi": "10.2967/jnumed.124.00002"}]).encode("utf-8")
    r_gold = client.post(
        "/api/workspace/evaluate-recall",
        headers=hdrs,
        data={"workspace": str(ws_dir)},
        files={"file": ("gold.json", gold_bytes, "application/json")},
    )
    assert r_gold.status_code == 200
    assert r_gold.json()["recall_evaluation"]["post_screening_recall"] == 1.0

    # 11. Workspace can still reopen discovery into SEARCHING for v2 without mutating immutable Corpus v1!
    ws_check = MedLitWorkspace.open_workspace(ws_dir)
    try:
        ws_check.transition_discovery_state(DiscoveryState.SEARCHING, action_note="start_v2_search")
        ver_after = verify_all_workspace_signatures(ws_check, expected_fingerprint=trusted_fp)
        assert ver_after["all_fingerprints_match_expected"] is True
    finally:
        ws_check.close()
