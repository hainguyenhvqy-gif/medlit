"""Question-first discovery and a source-linked reading draft.

A draft is a separate, explicitly requested output. It never signs a corpus,
enables cloud access for a paper, or changes a human screening decision.
"""
from __future__ import annotations

from pathlib import Path
import json
import re
import time
import uuid
from typing import Literal

from . import ai_jobs as ai
from .ai_jobs import AIError, Decision, IntegrityFlag, Level, Stage, State, Verification
from ..acquisition.deduplicator import merge_candidates_into_workspace
from ..acquisition.downloader import fetch_legal_fulltexts_for_workspace
from ..acquisition.screening import record_fulltext_screening_consent
from ..domain.models import utc_now_iso
from ..integrations.paper_search_adapter import (
    search_pubmed_eutilities_structured, search_via_paper_search_mcp,
    verify_and_enrich_workspace_papers,
)
from ..outputs.manuscript import render_word, source_from_report
from ..outputs.missing_exporter import export_missing_and_prisma_bundle

DISCOVERY = {State.DRAFT, State.PROTOCOL_READY, State.SEARCHING,
             State.TITLE_ABSTRACT_SCREENING, State.DOWNLOADING}
REVIEW = {State.AWAITING_FULLTEXT_SCREENING_CONSENT, State.AWAITING_USER_REVIEW,
          State.FULLTEXT_SCREENING}


class Plan(ai.Strategy):
    framework: Literal["CHARMS-PF", "PICO", "PIRD", "TRIPOD+AI"]


class Finding(ai.Strict):
    paper_id: str
    note: str
    excerpt: str


class Notes(ai.Strict):
    findings: list[Finding]


class FullReview(Notes):
    decisions: list[ai.Result]


class Point(ai.Strict):
    text: str
    sources: list[int]


class Section(ai.Strict):
    heading: str
    points: list[Point]


class Draft(ai.Strict):
    sections: list[Section]


def usable(p):
    return (p.screening_decision == Decision.INCLUDED and ai.allowed(p)
            and p.metadata_verification_status == Verification.VERIFIED_ACADEMIC
            and not {IntegrityFlag.RETRACTED, IntegrityFlag.EXPRESSION_OF_CONCERN}.intersection(p.integrity_flags))


def is_full(p):
    return p.evidence_access_level == Level.L4_FULLTEXT_VALIDATED


def validate(ws, req):
    state = ws.get_discovery_state()
    if req.task == "discover":
        if state not in DISCOVERY:
            raise AIError("Chuyên đề đã tìm bài xong. Hãy xem nguồn và bổ sung PDF.")
        if not 3 <= len(ws.get_meta("research_question", "").strip()) <= 3500:
            raise AIError("Câu hỏi cần từ 3 đến 3.500 ký tự.")
        return
    if state not in REVIEW or not ws.get_active_protocol():
        raise AIError("Hãy hoàn tất tìm bài trước khi viết báo cáo.")
    if not req.approve_draft:
        raise AIError("Hãy xem danh sách nguồn và xác nhận tạo bản nháp.")
    if req.approve_fulltext and ws.get_meta("ai_fulltext_screening_consent", "") == "false":
        raise AIError("Chuyên đề đang được tự duyệt. Có thể viết nháp từ tóm tắt.")
    if not any(usable(p) for p in ws.list_papers()):
        raise AIError("Chưa có bài phù hợp được xác minh và cho phép gửi AI. Hãy kiểm tra Thư viện.")


def check_stop(stop):
    if stop.is_set():
        raise ai.Stopped


def discover(ws, req, job, stop):
    def progress(label):
        def update(done, total):
            check_stop(stop)
            job.update(message=label, done=done, total=total)
        return update

    protocol = ws.get_active_protocol()
    if not protocol:
        job.update(message="Đang chuyển câu hỏi thành từ khóa tìm kiếm")
        question = ws.get_meta("research_question")
        instruction = (
            "Lập chiến lược tìm y văn phù hợp câu hỏi. Chọn framework phù hợp nhất. "
            "keywords là 3 đến 6 từ khóa tiếng Anh quan trọng, không có toán tử. "
            "pubmed là truy vấn Boolean tiếng Anh dùng MeSH và tiab, OR các từ đồng nghĩa, "
            "không quá hẹp. Nếu hỏi phương pháp, ưu tiên hướng dẫn, đồng thuận và chuẩn báo cáo. "
            "inclusion, exclusion mỗi danh sách 1 đến 5 tiêu chí ngắn bằng tiếng Việt. "
            "Không lập danh sách nghiên cứu chuẩn.\n")
        plan, model = ai.invoke(ai.RULES + instruction + json.dumps({"question": question}, ensure_ascii=False),
                                Plan, stop)
        check_stop(stop)
        ai.check_current(ws, req, req.revision_id)
        if not (0 < len(plan.keywords) <= 500 and 0 < len(plan.pubmed) <= 5000
                and plan.inclusion and plan.exclusion):
            raise AIError("AI chưa tạo được từ khóa phù hợp. Hãy thử lại.")
        protocol = ws.save_protocol(dict(
            research_question=question, framework_type=plan.framework, actor_id=model,
            inclusion_criteria=plan.inclusion, exclusion_criteria=plan.exclusion,
            search_strategies={"pubmed": plan.pubmed, "paper_search_mcp": plan.keywords}))
    if not ws.list_papers() and ws.get_discovery_state() in {State.SEARCHING, State.PROTOCOL_READY}:
        q = protocol.search_strategies
        ws.transition_discovery_state(State.SEARCHING, action_note="quick_search")
        job.update(message="Đang tìm bài phù hợp trên PubMed")
        candidates, warnings = [], []
        try:
            if q.get("pubmed"):
                candidates.extend(search_pubmed_eutilities_structured(q["pubmed"], max_results=24, relevance=True))
        except Exception:
            warnings.append("PubMed")
        check_stop(stop)
        job.update(message="Đang tìm thêm trên Europe PMC và Crossref")
        errors = {}
        if q.get("paper_search_mcp"):
            try:
                extra = search_via_paper_search_mcp(q["paper_search_mcp"], sources=["europepmc", "crossref"],
                                                    max_results_per_source=6, errors_out=errors)
                for rows in extra.values():
                    candidates.extend(rows)
            except Exception:
                warnings.append("Europe PMC / Crossref")
        warnings.extend(errors)
        check_stop(stop)
        if not candidates:
            raise AIError("Chưa tìm được bài. Thử lại khi có mạng hoặc đặt câu hỏi rộng hơn.")
        job.update(message="Đang gộp các bài trùng lặp")
        merge_candidates_into_workspace(ws, candidates, default_verification_status=Verification.VERIFIED_ACADEMIC,
                                        query_or_report_id="quick_search")
        with ws.conn:
            ws.set_meta("quick_search_warning", ", ".join(warnings))
    check_stop(stop)
    if ws.get_discovery_state() in {State.PROTOCOL_READY, State.SEARCHING}:
        verify_and_enrich_workspace_papers(ws, max_checks=len(ws.list_papers()),
            progress=progress("Đang đối chiếu thông tin và kiểm tra bài bị rút"))
    if ws.get_discovery_state() != State.DOWNLOADING:
        if ai.eligible(ws, Stage.TITLE_ABSTRACT):
            job.update(message="Codex đang đọc tiêu đề và tóm tắt")
            ai.run_request(ws, req.model_copy(update={"revision_id": ws.get_head_revision()[1], "task": "abstract"}),
                           job, stop)
        if not any(usable(p) for p in ws.list_papers()):
            raise AIError("Chưa có bài phù hợp đã xác minh. Hãy xem Thư viện hoặc thử câu hỏi khác.")
    check_stop(stop)
    job.update(message="Đang tìm toàn văn trong Zotero và các nguồn mở", done=0, total=0)
    fetch_legal_fulltexts_for_workspace(ws, max_papers=len(ws.list_papers()),
        progress=progress("Đang tìm bản toàn văn hợp pháp"), skip_pdf_if_xml=True)
    export_missing_and_prisma_bundle(ws)
    job.update(message="Đã tìm xong. Bạn có thể bổ sung PDF hoặc dùng các nguồn hiện có.", done=0, total=0)


def _compact(s):
    return " ".join(s.split())


def _numbers(text):
    return {s.replace(",", ".") for s in re.findall(r"\d+(?:[.,]\d+)?%?", text)}


def anchor(finding, paper, source):
    """Derive the locator from the source. Never trust an AI-provided page or DOI."""
    digest, label, parts = source
    quote = _compact(finding.excerpt)
    if not 16 <= len(quote) <= 400 or not 5 <= len(finding.note) <= 1300:
        return None
    if not _numbers(finding.note) <= _numbers(quote):
        return None
    for i, part in enumerate(parts, 1):
        if quote in part:
            return dict(paper_id=paper.paper_id, sha256=digest, title=paper.title, year=paper.year,
                        doi=paper.doi, pmid=paper.pmid, journal=paper.journal,
                        kind=label, locator=f"{label} {i}" if digest else label,
                        excerpt=quote, note=finding.note)
    return None


NOTE_PROMPT = """Với từng bài phù hợp, rút 1–3 phát hiện trực tiếp trả lời câu hỏi, ưu tiên phương pháp,
kết quả và giới hạn. Mỗi finding có paper_id đúng như đầu vào, note tiếng Việt độc lập,
excerpt là một cụm 30–220 ký tự LIÊN TIẾP nguyên văn trong một đoạn nguồn, không sửa dấu câu,
không thêm dấu ba chấm, không dịch. Không lấy số từ bảng, không ghi số không có trong excerpt.
Không có căn cứ thì bỏ qua. Không tư vấn cá nhân. Chỉ dùng phần văn bản cung cấp.
"""


def _collect(ws, req, job, stop, papers):
    # Per-action approval is required even if an earlier workflow granted screening rights.
    read_full = req.approve_fulltext and any(is_full(p) for p in papers)
    if read_full:
        if ws.get_discovery_state() == State.AWAITING_USER_REVIEW:
            ws.transition_discovery_state(State.AWAITING_FULLTEXT_SCREENING_CONSENT,
                                          action_note="quick_review_sources")
        if ws.get_discovery_state() == State.AWAITING_FULLTEXT_SCREENING_CONSENT:
            record_fulltext_screening_consent(ws, allow_ai_read_fulltext=True)
        if ws.get_meta("ai_fulltext_screening_consent", "") != "true":
            raise AIError("Chưa có quyền đọc toàn văn.")
    revision = ws.get_head_revision()[1]
    notes = []
    # Processes one small group at a time, keeping human-reviewed decisions intact.
    groups = {k: [] for k in ("screen", "text", "abstract")}
    for p in papers:
        if read_full and is_full(p):
            groups["screen" if p.screening_stage == Stage.TITLE_ABSTRACT else "text"].append(p)
        else:
            groups["abstract"].append(p)
    job.update(done=0, total=len(papers))
    for kind, group in groups.items():
        step = 10 if kind == "abstract" else 2
        for offset in range(0, len(group), step):
            check_stop(stop)
            ai.check_current(ws, req, revision)
            job.update(message="Đang đối chiếu tóm tắt" if kind == "abstract" else "Đang đọc và đối chiếu toàn văn")
            sent, sources, payload = {}, {}, []
            batch = group[offset:offset + step]
            for p in batch:
                if kind == "abstract":
                    if not p.abstract.strip() or len(p.abstract) > 16000:
                        continue
                    src = ("", "Chỉ từ tóm tắt", [_compact(p.abstract)])
                else:
                    src = ai.read_source(ws, p)
                    if not src:
                        continue
                sent[p.paper_id] = p
                sources[p.paper_id] = src
                payload.append(dict(paper_id=p.paper_id, title=p.title, parts=src[2]))
            if sent:
                instruction = (ai.screen_prompt(ws, Stage.FULLTEXT, list(sent)) if kind == "screen"
                               else ai.RULES + json.dumps({"question": ws.get_meta("research_question")},
                                                         ensure_ascii=False) + "\n")
                instruction += NOTE_PROMPT
                ai.check_current(ws, req, revision)
                check_stop(stop)
                result, model = ai.invoke(instruction + json.dumps(payload, ensure_ascii=False),
                                          FullReview if kind == "screen" else Notes, stop)
                check_stop(stop)
                ai.check_current(ws, req, revision)
                if kind == "screen":
                    rows = ai.validate_batch(result, list(sent.values()), Stage.FULLTEXT)
                    ai.apply_screening_batch(ws, stage=Stage.FULLTEXT, decisions=rows, actor_type=ai.ActorType.MODEL,
                                             actor_id=model, prompt_text=instruction, final_batch=False)
                    revision = ws.get_head_revision()[1]
                    sent = {k: v for k, v in sent.items() if usable(ws.get_paper(k))}
                for f in result.findings:
                    if f.paper_id in sent:
                        citation = anchor(f, sent[f.paper_id], sources[f.paper_id])
                        if citation and citation not in notes:
                            notes.append(citation)
            job["done"] += len(batch)
    return notes, revision


def report_dir(ws):
    folder = (ws.workspace_dir / "outputs" / "quick_reports").resolve()
    if not folder.is_relative_to(ws.workspace_dir.resolve()):
        raise AIError("Thư mục báo cáo không hợp lệ.")
    return folder


def reports(ws):
    folder = report_dir(ws)
    files = sorted((p for p in folder.glob("draft_*.json") if p.is_file() and not p.is_symlink()),
                   reverse=True)
    for file in files:
        try:
            item = json.loads(file.read_text(encoding="utf-8"))
            if item["workspace_uuid"] == ws.workspace_uuid:
                yield item
        except (KeyError, TypeError, ValueError, OSError):
            continue


def write_report(ws, req, job, stop):
    papers = sorted((p for p in ws.list_papers() if usable(p)), key=lambda p: p.effective_priority.value)
    notes, revision = _collect(ws, req, job, stop, papers)
    check_stop(stop)
    if not notes:
        raise AIError("Không đối chiếu được trích đoạn nào. Kiểm tra PDF có lớp chữ hoặc bổ sung bài khác.")
    job.update(message="Đang tổng hợp và kiểm tra trích dẫn", done=0, total=0)
    prompt = ai.RULES + """Viết bản nháp báo cáo y văn tiếng Việt trả lời thẳng câu hỏi bằng các ghi chú đã đối chiếu.
Tạo 3–6 sections, mỗi mục gồm heading ngắn và các points. Bắt đầu bằng câu trả lời ngắn,
sau đó giải thích cụ thể, chỉ rõ giới hạn và bất đồng. Nếu hỏi cách làm, trình bày theo từng bước.
Mỗi point chứa text bằng văn xuôi, sources là danh sách số id ghi chú thực sự hỗ trợ nhận định.
Không chèn số trích dẫn, đường dẫn, ký hiệu Markdown vào text. Chỉ dùng số có trong trích đoạn được dẫn.
Không suy diễn nguyên nhân, không khuyến cáo điều trị. Không bổ sung kiến thức nền ngoài nguồn.
"""
    data = dict(question=ws.get_meta("research_question"), notes=[
        dict(id=i, note=n["note"], excerpt=n["excerpt"], kind=n["kind"]) for i, n in enumerate(notes, 1)])
    ai.check_current(ws, req, revision)
    answer, model = ai.invoke(prompt + json.dumps(data, ensure_ascii=False), Draft, stop)
    check_stop(stop)
    ai.check_current(ws, req, revision)
    cited, sections, dropped = {}, [], 0
    for section in answer.sections:
        points = []
        for point in section.points:
            ids = list(dict.fromkeys(point.sources))
            if (not point.text or not ids or any(not 1 <= i <= len(notes) for i in ids)
                    or not _numbers(point.text) <= _numbers(" ".join(notes[i-1]["excerpt"] for i in ids))):
                dropped += 1
                continue
            points.append({"text": point.text, "sources": [cited.setdefault(i, len(cited)+1) for i in ids]})
        if points:
            sections.append({"heading": section.heading, "points": points})
    if not sections:
        raise AIError("Không có nhận định nào có nguồn khớp. Hãy kiểm tra tài liệu và thử lại.")
    citations = [notes[i-1] for i in cited]
    check_stop(stop)
    if ws.get_discovery_state() == State.FULLTEXT_SCREENING:
        ws.transition_discovery_state(State.AWAITING_USER_REVIEW, action_note="quick_reading_draft_review")
    export_missing_and_prisma_bundle(ws)
    folder = report_dir(ws)
    folder.mkdir(parents=True, exist_ok=True)
    now = utc_now_iso()
    version = str(time.time_ns()) + "_" + uuid.uuid4().hex[:8]
    current = [p for p in ws.list_papers() if usable(p)]
    sources = {n["paper_id"] for n in citations}
    result = dict(version=version, created=now, model=model, workspace_uuid=ws.workspace_uuid,
                  question=ws.get_meta("research_question"), revision=ws.get_head_revision()[1],
                  fulltext_approved=req.approve_fulltext, sections=sections, citations=citations,
                  dropped=dropped, total=len(current), uncited=[p.title for p in current if p.paper_id not in sources],
                  missing=sum(not is_full(p) for p in current),
                  warning=ws.get_meta("quick_search_warning", ""))
    source = ws.workspace_dir / "reports" / ("draft_" + version + ".md")
    source.write_text(source_from_report(result), encoding="utf-8")
    document = render_word(ws, source)
    result["word_file"] = Path(document["docx"]).name
    dest = folder / ("draft_" + version + ".json")
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(dest)
    job.update(message="Bản nháp đã sẵn sàng để bạn kiểm tra.", result={"version": version})


def run(ws, req, job, stop):
    check_stop(stop)
    ai.check_current(ws, req, req.revision_id)
    validate(ws, req)
    if req.task == "discover":
        discover(ws, req, job, stop)
    else:
        write_report(ws, req, job, stop)
