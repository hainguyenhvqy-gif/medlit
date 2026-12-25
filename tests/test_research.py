"""Offline regression checks for the question -> documents -> draft workflow."""
import json
import time

import pymupdf
import pytest
from fastapi.testclient import TestClient

from medlit.acquisition.report_importer import RawCandidateReference
from medlit.interfaces import ai_jobs as ai, research as r, web_server as web
from medlit.domain.enums import DiscoveryState as State

TITLE = "Library notices and the timely return of books in a randomized trial"
DOI = "10.5555/medlit-demo"
ABS = "Reminders were associated with earlier book returns in a library study."
QUOTE = "Books were returned on time by 65% of the participants."
QUESTION = "Do library notifications change when patrons return books?"


def pdf(doi=DOI, title=TITLE, short=False):
    with pymupdf.open() as doc:
        for page in range(1 if short else 2):
            obj = doc.new_page()
            text = ([title, doi] if not page else ["Results", QUOTE])
            text += ["Library staff sent reminders once a week for the duration of the trial."] * (3 if short else 14)
            obj.insert_text((20, 42), "\n".join(text), fontsize=10)
        return doc.tobytes()


def install_fakes(monkeypatch):
    calls = []
    def invoke(prompt, schema, stop):
        calls.append((prompt, schema))
        if schema is r.Plan:
            return schema(keywords="library returns", pubmed="library[tiab]", framework="PICO",
                          inclusion=["Reminders"], exclusion=["No results"]), "test"
        if schema is r.Draft:
            return schema(sections=[dict(heading="Results", points=[
                dict(text="The return rate was 65%." if QUOTE in prompt else "Earlier returns.", sources=[1]),
                dict(text="Invalid reference.", sources=[5000]), dict(text="Invalid 98%.", sources=[1])])]), "test"
        rows = json.loads(prompt.splitlines()[-1])
        decisions = [dict(paper_id=row["paper_id"], decision="INCLUDED", priority="P1",
                          rationale="Matches", exclusion_reason_code="") for row in rows]
        if schema is ai.Batch:
            assert QUOTE not in prompt and "parts" not in rows[0]
            return schema(decisions=decisions), "test"
        findings = [dict(paper_id=row["paper_id"], note="Library findings", excerpt=QUOTE if QUOTE in prompt else ABS)
                    for row in rows]
        findings.append(dict(paper_id=rows[0]["paper_id"], note="False quote", excerpt="A fabricated quote not in the document."))
        if schema is r.FullReview:
            return schema(decisions=decisions, findings=findings), "test"
        return schema(findings=findings), "test"

    def search(q, **kwargs):
        assert kwargs["relevance"]
        return [RawCandidateReference(title=TITLE, doi=DOI, abstract=ABS, provider_id="pubmed", source_name="pubmed")]*2

    def download(ws, **kwargs):
        ws.transition_discovery_state(State.DOWNLOADING)
        ws.transition_discovery_state(State.AWAITING_USER_REVIEW)

    monkeypatch.setattr(ai,"invoke",invoke)
    monkeypatch.setattr(r,"search_pubmed_eutilities_structured", search)
    monkeypatch.setattr(r,"search_via_paper_search_mcp", lambda *a, **k: {})
    monkeypatch.setattr(r,"verify_and_enrich_workspace_papers", lambda *a, **k: {})
    monkeypatch.setattr(r,"fetch_legal_fulltexts_for_workspace",download)
    return calls


@pytest.fixture
def quick(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDLIT_HOME",str(tmp_path / "home"))
    monkeypatch.setenv("MEDLIT_LOCAL_DB_ROOT",str(tmp_path / "db"))
    monkeypatch.setenv("MEDLIT_MACHINE_ID","research_test")
    monkeypatch.setattr(web,"repo_root",lambda:tmp_path)
    calls = install_fakes(monkeypatch)
    app = web.create_app(workspaces_root=tmp_path / "study")
    with TestClient(app, headers={"X-MedLit-UI-Token":app.state.ui_session_token}) as client:
        assert "Bắt đầu nghiên cứu" in client.get("/").text
        assert "Thư viện" in client.get("/advanced").text
        def new(slug):
            return client.post("/api/workspaces/create",json=dict(slug=slug, title=QUESTION)).json()["path"]
        path = new("tests")
        def snapshot():
            return client.get("/api/ai/research",params=dict(path=path)).json()
        def run(task="draft", code=200, **opts):
            s = snapshot()
            data = {key:s[key] for key in ("workspace","workspace_uuid","revision_id")}
            resp = client.post("/api/ai/start",json=dict(data,task=task,**opts))
            assert resp.status_code == code,resp.text
            if code!=200:
                return
            for _ in range(200):
                job = client.get("/api/ai/jobs/"+resp.json()["job_id"]).json()
                if job["status"]!="running":
                    assert job["status"]=="completed",job
                    return
                time.sleep(.03)
            pytest.fail("Timeout")
        def upload(blob):
            return client.post("/api/workspace/upload-pdfs",data=dict(workspace=path,quick="true"),
                               files={"files":("sample.pdf",blob,"application/pdf")}).json()
        run(task="discover")
        assert snapshot()["total"]==1
        yield client, path, new, calls, snapshot, run, upload


def test_quick_pdf_citations_and_versions(quick):
    client, path, new, calls, snapshot, run, upload = quick
    assert [schema for _,schema in calls]==[r.Plan, ai.Batch]
    run(code=409)
    run(approve_draft=True)
    first = snapshot()["report"]
    assert first["citations"][0]["kind"]=="Chỉ từ tóm tắt"
    doc = pdf()
    assert upload(doc)["attached"]
    assert upload(doc)["rejected"]
    assert snapshot()["report"]["revision"] != snapshot()["revision_id"]
    run(code=409,approve_fulltext=True)
    assert all(QUOTE not in prompt for prompt,_ in calls)
    run(approve_draft=True,approve_fulltext=True)
    data = snapshot()
    assert len(data["versions"])==2
    report = data["report"]
    assert report["dropped"]==2
    assert len(report["citations"])==1
    cite = report["citations"][0]
    assert cite["locator"]=="Trang PDF 2" and cite["excerpt"]==QUOTE and len(cite["sha256"])==64
    assert len(report["sections"][0]["points"])==1
    old = client.get("/api/ai/research",params=dict(path=path,version=first["version"])).json()
    assert old["report"]==first
    assert data["state"]=="AWAITING_USER_REVIEW"


def test_quick_invalid_pdf_and_ambiguous_match(quick):
    client,path,new,calls,snapshot,run,upload = quick
    for data in (b"invalid",pdf(short=True),pdf(title="Supplementary material "+TITLE)):
        assert upload(data)["rejected"]
    item = upload(pdf(doi="10.5555/another"))["needs_confirmation"][0]
    run(code=409,approve_draft=True,approve_fulltext=True)
    cmd = dict(workspace=path,staged_id=item["staged_id"],action="attach_primary",
               paper_id=snapshot()["papers"][0]["paper_id"])
    url="/api/workspace/confirm-staged-pdf"
    assert client.post(url,json=dict(cmd,workspace=new("another"))).status_code==409
    assert client.post(url,json=cmd).status_code==409
    assert client.post(url,json=dict(cmd,action="discard")).status_code==200
    assert not snapshot()["staged"]
    item = upload(pdf(doi=""))["needs_confirmation"][0]
    assert client.post(url,json=dict(cmd,staged_id=item["staged_id"])).status_code==200
    assert snapshot()["papers"][0]["download_status"]=="IMPORTED_MANUALLY"


def test_quick_permissions_and_stale(quick):
    client,path,_,calls,snapshot,run,upload = quick
    before=snapshot()
    assert upload(pdf())["attached"]
    data={key:before[key] for key in ("workspace","workspace_uuid","revision_id")}
    assert client.post("/api/ai/start",json=dict(data,task="draft",approve_draft=True,
                                               approve_fulltext=True)).status_code==409
    run(approve_draft=True,approve_fulltext=False)
    assert all(QUOTE not in prompt for prompt,_ in calls)
    pid=before["papers"][0]["paper_id"]
    resp=client.patch("/api/workspace/paper/"+pid,json=dict(workspace=path,ai_cloud_permitted=False))
    assert resp.status_code==200
    run(code=409,approve_draft=True,approve_fulltext=True)
    assert not snapshot()["papers"]
