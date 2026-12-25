"""Checks for the AI bridge. Never contact an AI provider in the test suite."""
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from medlit.domain.enums import (
    AssetRole, DiscoveryState as State, EvidenceAccessLevel as Level, ScreeningDecision as Decision,
    ScreeningStage as Stage,
)
from medlit.domain.models import DocumentAsset, PaperRecord
from medlit.interfaces import ai_jobs as ai, web_server as web
from medlit.storage.database import MedLitWorkspace


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDLIT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT", str(tmp_path / "db"))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "test")
    monkeypatch.setattr(web, "repo_root", lambda: tmp_path)
    def unexpected(*args):
        raise AssertionError("Unexpected call to AI")
    monkeypatch.setattr(ai, "invoke", unexpected)
    folder = tmp_path / "work" / "sample"
    ws = MedLitWorkspace.init_workspace(folder, slug="sample", title="Synthetic library research")
    ws.save_protocol({"research_question": "Do book reminders help?"})
    ws.transition_discovery_state(State.TITLE_ABSTRACT_SCREENING)
    for i in range(4):
        p = PaperRecord(
            paper_id=f"test_{i}", title=f"Fake library study {i}", ai_cloud_permitted=(i != 3),
            screening_stage=Stage.TITLE_ABSTRACT, screening_protocol_version=1,
            screening_decision=Decision.INCLUDED, evidence_access_level=Level.L4_FULLTEXT_VALIDATED
        )
        data = ("<article><body><p>" + (f"Synthetic example content for test {i}. " * 30) + "</p></body></article>").encode()
        # The production Europe PMC downloader writes .jats.xml. Also cover legacy .xml.
        digest, name, n = ws.vault.store_bytes(data, suffix=".jats.xml" if i == 0 else ".xml")
        ws.save_paper(p)
        with ws.conn:
            ws.add_asset_no_export(DocumentAsset(
                asset_id=f"a_{i}", paper_id=p.paper_id, relative_path=name,
                asset_role=AssetRole.JATS_FULLTEXT_XML, byte_size=n, sha256=digest,
            ))
    ws.transition_discovery_state(State.DOWNLOADING)
    ws.transition_discovery_state(State.AWAITING_FULLTEXT_SCREENING_CONSENT)
    uid = ws.workspace_uuid
    ws.close()
    app = web.create_app(workspaces_root=folder.parent)
    with TestClient(app, headers={"X-MedLit-UI-Token": app.state.ui_session_token}) as client:
        def body(**changes):
            summary = client.get("/api/workspace/summary", params={"path": str(folder)}).json()
            return {"workspace": str(folder), "workspace_uuid": uid, "revision_id": summary["revision_id"],
                    "task": "fulltext", **changes}
        yield client, folder, body


def consent(client, folder, value=True):
    return client.post("/api/workspace/consent-fulltext",
                       json={"workspace": str(folder), "allow_ai_read_fulltext": value})


def wait(client, job):
    for _ in range(200):
        snapshot = client.get("/api/ai/jobs/" + job).json()
        if snapshot["status"] != "running":
            return snapshot
        time.sleep(0.03)
    pytest.fail("AI job timed out")


def decision(rows):
    return ai.Batch(decisions=[
        ai.Result(paper_id=row["paper_id"], decision="INCLUDED", priority="P1",
                  rationale="Synthetic study matches", exclusion_reason_code="")
        for row in rows
    ]), "fake-model"


def test_gate_and_input_scope(project, monkeypatch):
    client, folder, body = project
    calls = []
    monkeypatch.setattr(ai, "read_text", lambda *args: calls.append("read"))
    assert client.post("/api/ai/start", json=body()).status_code == 409
    assert client.post("/api/ai/start", json=body(task="abstract")).status_code == 409
    assert client.post("/api/ai/start", json=body(task="shell")).status_code == 422
    assert client.post("/api/ai/start", headers={"X-MedLit-UI-Token": ""}, json=body()).status_code == 403
    assert client.post("/api/ai/start", json=body(task="plan", revision_id="stale")).status_code == 409
    assert consent(client, folder, False).status_code == 200
    assert consent(client, folder).status_code == 409
    assert client.post("/api/ai/start", json=body()).status_code == 409
    assert calls == []


def test_stop_and_resume_fulltext(project, monkeypatch):
    client, folder, body = project
    assert consent(client, folder).status_code == 200
    second = threading.Event()
    sent = []
    def stub(prompt, schema, stop):
        records = json.loads(prompt.splitlines()[-1])
        assert "test_3" not in prompt and "example content for test 3" not in prompt
        assert all("full_text" in p for p in records)
        sent.append([p["paper_id"] for p in records])
        if len(sent) == 2:
            second.set()
            assert stop.wait(timeout=6)
            raise ai.Stopped
        return decision(records)
    monkeypatch.setattr(ai, "invoke", stub)
    first = client.post("/api/ai/start", json=body()).json()["job_id"]
    assert second.wait(timeout=6)
    req = body()
    assert client.post("/api/ai/start", json=req).status_code == 409
    assert client.post("/api/ai/jobs/"+first+"/stop").status_code == 200
    stopped = wait(client, first)
    assert stopped["status"] == "cancelled" and stopped["done"] >= 1
    second_id = client.post("/api/ai/start", json=body()).json()["job_id"]
    result = wait(client, second_id)
    assert result["status"] == "completed", result
    assert result["skipped"] == 1
    assert not set(sent[0]).intersection(sent[-1])
    ws = MedLitWorkspace.open_workspace(folder)
    try:
        assert ws.get_discovery_state() == State.AWAITING_USER_REVIEW
        assert ws.get_paper("test_3").screening_stage == Stage.TITLE_ABSTRACT
        assert ws.get_paper("test_0").screening_stage == Stage.FULLTEXT
        assert ws.get_paper("test_0").screening_reason == "Synthetic study matches"
        assert len(ws.list_papers()) == 4
    finally:
        ws.close()


def test_wrong_id_and_repeated_batch(project, monkeypatch):
    client, folder, body = project
    assert consent(client, folder).status_code == 200
    monkeypatch.setattr(ai, "invoke", lambda *args: decision([{"paper_id": "made_up"}]))
    req = body()
    key = client.post("/api/ai/start", json=req).json()["job_id"]
    outcome = wait(client, key)
    assert outcome["status"] == "failed" and outcome["done"] == 0
    assert body()["revision_id"] == req["revision_id"]


def test_plan_does_not_read_files_or_mutate(project, monkeypatch):
    client, folder, body = project
    seen = []
    def draft(prompt, schema, stop):
        seen.append(prompt)
        return ai.Strategy(keywords="books", pubmed="books[tiab]",
                           inclusion=["Library study"], exclusion=["Other"]), "demo"
    monkeypatch.setattr(ai, "invoke", draft)
    req = body(task="plan", question="Are book reminders useful?")
    key = client.post("/api/ai/start", json=req).json()["job_id"]
    job = wait(client, key)
    assert job["status"] == "completed", job
    assert job["result"]["keywords"] == "books"
    assert "Are book reminders useful?" in seen[0]
    assert "Fake library study" not in seen[0] and str(folder) not in seen[0]
    assert body()["revision_id"] == req["revision_id"]
