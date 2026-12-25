"""Browser checks for the local guided workflow. All data is synthetic and temporary.

Install the optional Playwright Python package and Chromium to run this module.
"""

from pathlib import Path
import socket
import threading
import time

import pytest
import uvicorn

from medlit.domain.enums import (
    DiscoveryState, EvidenceAccessLevel, PriorityTier, ScreeningDecision, ScreeningStage,
)
from medlit.domain.models import PaperRecord
from medlit.interfaces import ai_jobs, web_server
from medlit.storage.database import MedLitWorkspace


@pytest.fixture
def guided_page(tmp_path, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    for name in ("MEDLIT_HOME", "MEDLIT_LOCAL_DB_ROOT"):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("MEDLIT_MACHINE_ID", "test_guided")
    monkeypatch.setattr(web_server, "repo_root", lambda: tmp_path)
    def fake_invoke(prompt, schema, stop):
        import json
        if schema is ai_jobs.Strategy:
            return schema(keywords="library study", pubmed="library[tiab]",
                          inclusion=["Đúng chủ đề"], exclusion=["Khác chủ đề"]), "test"
        assert schema is ai_jobs.Batch
        records = json.loads(prompt.splitlines()[-1])
        if "TITLE_ABSTRACT" in prompt.split("Vòng: ")[-1].splitlines()[0]:
            assert not any("full_text" in r or "assets" in r for r in records)
        return schema(decisions=[dict(paper_id=p["paper_id"], decision="INCLUDED", priority="P1",
                                    rationale="Synthetic example", exclusion_reason_code="") for p in records]), "test"

    monkeypatch.setattr(ai_jobs, "invoke", fake_invoke)
    root = tmp_path / "work"
    root.mkdir()
    # Refuse to drive the UI if discovery can select a pre-existing project.
    assert web_server.discover_workspaces([root]) == []
    app = web_server.create_app(workspaces_root=root)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.02)
            assert server.started
            with pw.sync_playwright() as driver:
                browser = driver.chromium.launch()
                page = browser.new_page()
                page.set_default_timeout(4500)
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.on("response", lambda response: errors.append(str(response.status))
                        if response.status >= 400 else None)
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
                # Keep clipboard checks independent of the operating system.
                page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
                    value: {writeText: async text => {window.copied = text}}
                })""")
                yield page, root, url + "/advanced"
                browser.close()
                assert not errors
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def test_question_to_uploaded_pdf_and_report(guided_page, monkeypatch):
    from test_research import install_fakes, pdf, QUESTION, QUOTE
    page, _, advanced = guided_page
    install_fakes(monkeypatch)
    page.goto(advanced.removesuffix("/advanced"))
    page.set_default_timeout(8000)
    page.get_by_label("Câu hỏi nghiên cứu").fill(QUESTION)
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.get_by_role("button", name="Bắt đầu nghiên cứu").click()
    assert not list(guided_page[1].iterdir())
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Bắt đầu nghiên cứu").click()
    page.locator("#drop").wait_for()
    page.reload()
    page.locator("#drop").wait_for()
    assert page.locator("#write").is_disabled()
    page.locator("#files").set_input_files({"name": "test.pdf", "mimeType": "application/pdf", "buffer": pdf()})
    page.get_by_text("Đã ghép test.pdf", exact=False).wait_for()
    page.locator("#consent").check()
    page.locator("#write").click()
    page.get_by_text(QUOTE, exact=True).wait_for()
    page.reload()
    page.get_by_text("Trang PDF 2", exact=True).wait_for()
    assert page.locator("#cite-1").is_visible()
    assert page.get_by_text("Invalid reference.", exact=True).count()==0
    with page.expect_download() as report:
        page.locator("#save").click()
    assert QUOTE in report.value.path().read_text(encoding="utf-8-sig")
    page.set_viewport_size({"width": 390, "height": 840})
    assert page.locator("body").bounding_box()["width"] <= 390
    page.locator("#advanced").click()
    page.get_by_role("link", name="Nghiên cứu nhanh").click()
    page.get_by_text(QUOTE, exact=True).wait_for()


def seed(root: Path, slug: str):
    ws = MedLitWorkspace.init_workspace(root / slug, slug=slug, title=f"Demo {slug}")
    try:
        ws.save_protocol({"research_question": "Which studies meet the criteria?"})
        ws.transition_discovery_state(DiscoveryState.TITLE_ABSTRACT_SCREENING)
        for i in range(3):
            ws.save_paper(PaperRecord(
                paper_id=f"paper_{i}", title=f"Example paper {i}",
                screening_stage=ScreeningStage.TITLE_ABSTRACT,
                screening_decision=ScreeningDecision.INCLUDED,
                screening_protocol_version=1, priority=PriorityTier.P1,
                evidence_access_level=EvidenceAccessLevel.L4_FULLTEXT_VALIDATED if i == 0
                    else EvidenceAccessLevel.L0_MENTIONED_ONLY,
            ))
        ws.transition_discovery_state(DiscoveryState.DOWNLOADING)
        ws.transition_discovery_state(DiscoveryState.AWAITING_FULLTEXT_SCREENING_CONSENT)
    finally:
        ws.close()


def test_new_topic_and_import(guided_page):
    page, root, url = guided_page
    page.goto(url)
    page.click("#empty button")
    page.fill("#new-title", "Đề tài thử")
    page.click("#btn-create-ws")
    page.wait_for_selector("#prot-question")
    assert page.input_value("#prot-question") == "Đề tài thử"
    page.click("#btn-run-search")
    assert "từ khóa" in page.inner_text("#toast")
    page.set_input_files("#report-file-input", {
        "name": "example.ris", "mimeType": "text/plain",
        "buffer": b"TY  - JOUR\nTI  - Example study for first run\nDO  - 10.1000/example-001\nER  - \n"
    })
    page.wait_for_selector('#next-actions [data-go="abstract"]')
    assert "1 bài" in page.inner_text("#next-title")
    page.click('#next-actions [data-go="abstract"]')
    page.wait_for_selector('#next-actions [data-go="download"]')
    assert "Đã lưu 1/1" in page.inner_text("#ai-message")
    assert page.evaluate("window.copied") is None
    page.click("#ai-actions button:first-child")
    assert page.input_value("#more-filter") == "ai_recent"
    assert page.locator(".paper").count() == 1
    assert (root / "de-tai-thu" / "workspace.json").is_file()


def test_guided_review_and_p1(guided_page):
    page, root, url = guided_page
    seed(root, "manual")
    page.goto(url)
    page.click('#next-actions [data-go="review"]')
    assert page.locator("#consent-choices").is_visible()
    page.click("#btn-consent-no")
    page.click('#review-actions [data-go="pending_ft"]')
    page.click(".act-keep")
    page.wait_for_selector(".empty-list")
    page.click('[data-tab="tab-home"]')
    page.click('#next-actions [data-go="blocking"]')
    assert page.locator(".paper").count() == 2
    page.locator(".paper summary").first.click()
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator(".act-accept-abs").first.click()
    page.wait_for_function("document.querySelectorAll('.paper').length === 1")
    page.click(".paper summary")
    page.select_option(".act-priority", label="P2")
    page.wait_for_selector(".empty-list")
    page.click('[data-tab="tab-home"]')
    page.click('#next-actions [data-go="sign"]')
    assert page.locator("#btn-lock-corpus").is_disabled()
    page.click('[data-tab="tab-library"]')
    page.select_option("#more-filter", value="p1_missing")
    assert page.locator(".paper").count() == 1
    page.select_option("#more-filter", value="p2_missing")
    page.click(".paper summary")
    page.select_option(".act-priority", label="P1")
    page.wait_for_selector(".empty-list")
    page.click('[data-filter="blocking"]')
    assert page.locator(".paper").count() == 1


def test_consent_and_switch(guided_page):
    page, root, url = guided_page
    seed(root, "one")
    seed(root, "two")
    page.goto(url)
    for width in (320, 390, 768, 1280):
        page.set_viewport_size({"width": width, "height": 900})
        for name in ("library", "search", "settings", "export", "lock", "home"):
            page.click(f'[data-tab="tab-{name}"]')
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (name, width)
    page.click('#next-actions [data-go="review"]')
    page.click("#btn-consent-yes")
    page.wait_for_selector('#review-actions [data-go="fulltext"]')
    assert page.evaluate("window.copied") is None
    assert page.is_visible('#review-actions [data-go="fulltext"]')
    page.click("#sign-options summary")
    page.check("#chk-allow-ai")
    page.fill("#lock-passphrase", "example-only")
    page.select_option("#workspace-select", index=1)
    page.click('#next-actions [data-go="review"]')
    assert not page.is_checked("#chk-allow-ai")
    assert not page.input_value("#lock-passphrase")
    assert page.is_visible("#consent-choices")
    assert not page.locator("#sign-options").evaluate("el => el.open")
    page.click('[data-tab="tab-search"]')
    page.fill("#prot-mcp-query", "new strategy")
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.click("#btn-save-protocol")
    page.click('[data-tab="tab-home"]')
    page.click('#next-actions [data-go="review"]')
    assert page.is_visible("#consent-choices")


def test_later_attachment_can_be_reviewed_without_ai(guided_page):
    page, root, url = guided_page
    seed(root, "late")
    page.goto(url)
    page.click('#next-actions [data-go="review"]')
    page.click("#btn-consent-no")
    page.click('#review-actions [data-go="pending_ft"]')
    page.click(".act-keep")
    page.wait_for_selector(".empty-list")
    ws = MedLitWorkspace.open_workspace(root / "late")
    try:
        paper = ws.get_paper("paper_1")
        paper.evidence_access_level = EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        ws.save_paper(paper)
    finally:
        ws.close()
    page.reload()
    page.click('#next-actions [data-go="pending_ft"]')
    assert page.locator(".act-keep").count() == 1
    page.click(".act-keep")
    page.wait_for_selector(".empty-list")
    ws = MedLitWorkspace.open_workspace(root / "late")
    try:
        assert ws.get_paper("paper_1").screening_stage == ScreeningStage.FULLTEXT
        assert ws.get_meta("ai_fulltext_screening_consent") == "false"
    finally:
        ws.close()


def test_one_click_and_resume_after_reload(guided_page, monkeypatch):
    page, root, url = guided_page
    seed(root, "one-click")
    invoked = threading.Event()
    called = []

    def hold(prompt, schema, stop):
        called.append(schema)
        invoked.set()
        if stop.wait(timeout=8):
            raise ai_jobs.Stopped()
        raise AssertionError("Cancellation was not received")

    monkeypatch.setattr(ai_jobs, "read_text", lambda ws, p: "Synthetic full text")
    monkeypatch.setattr(ai_jobs, "invoke", hold)
    page.goto(url)
    assert not invoked.is_set()
    page.click('#next-actions [data-go="consent-run"]')
    # Pump Playwright while the consent request and job submission are routed.
    page.wait_for_function("document.getElementById('ai-message').textContent.includes('Đang xét')")
    assert invoked.is_set()
    page.reload()
    page.click("#ai-cancel")
    page.wait_for_selector("#ai-close")
    assert "Đã dừng" in page.inner_text("#ai-message")
    assert called == [ai_jobs.Batch]
    assert page.is_visible('#next-actions [data-go="fulltext"]')
    assert page.evaluate("window.copied") is None


def test_plan_remains_a_draft(guided_page):
    page, root, url = guided_page
    seed(root, "draft")
    page.goto(url)
    page.click('[data-tab="tab-search"]')
    page.click("#ai-plan")
    page.wait_for_selector("#ai-actions button")
    assert page.input_value("#prot-mcp-query") == ""
    page.click("#ai-actions button")
    assert page.input_value("#prot-mcp-query") == "library study"
    assert page.input_value("#include-rules") == "Đúng chủ đề"
    page.reload()
    page.click('[data-tab="tab-search"]')
    assert page.input_value("#prot-mcp-query") == ""
