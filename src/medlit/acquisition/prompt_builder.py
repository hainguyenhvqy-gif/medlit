"""Generates standardized Deep Research Prompt Packs for ChatGPT & Gemini subscriptions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..domain.models import EligibilityProtocol


def build_prompt_pack(
    *,
    topic_title: str,
    research_question: str,
    protocol: EligibilityProtocol | None = None,
) -> dict[str, Any]:
    pop = protocol.population if protocol and protocol.population else "Quần thể bệnh nhân mục tiêu"
    idx = (
        protocol.index_test_or_exposure
        if protocol and protocol.index_test_or_exposure
        else "Chỉ số / Can thiệp / Phơi nhiễm chính"
    )
    outcomes = (
        ", ".join(protocol.outcomes)
        if protocol and protocol.outcomes
        else "Kết cục lâm sàng / Tiên lượng / Độ chính xác"
    )
    inc = (
        "; ".join(protocol.inclusion_criteria)
        if protocol and protocol.inclusion_criteria
        else "Nghiên cứu gốc trên người, tổng quan hệ thống và hướng dẫn lâm sàng chính thức"
    )
    exc = (
        "; ".join(protocol.exclusion_criteria)
        if protocol and protocol.exclusion_criteria
        else "Nghiên cứu động vật/in vitro, báo cáo ca đơn lẻ, tóm tắt hội nghị thiếu số liệu"
    )

    citation_rule = (
        "YÊU CẦU BẮT BUỘC VỀ TRÍCH DẪN (ĐỂ HỆ THỐNG MEDLIT HẬU KIỂM TỰ ĐỘNG):\n"
        "1. Không bịa DOI, PMID hoặc tên bài báo. Nếu không chắc DOI/PMID, ghi 'UNKNOWN' nhưng giữ nguyên URL trực tiếp.\n"
        "2. Phân biệt rõ nghiên cứu đoàn hệ/RCT gốc với bài tổng quan (review/meta-analysis). Không dẫn số liệu qua bài review nếu tìm được bài gốc.\n"
        "3. Ở cuối báo cáo, BẮT BUỘC xuất một bảng Markdown mang tiêu đề `## BẢNG NGUỒN TÀI LIỆU CHUẨN` với đúng các cột:\n"
        "   `| STT | Title | First Author | Year | Journal | Study Type | DOI | PMID | Direct URL |`\n"
    )

    chatgpt_prompt = (
        f"Bạn là chuyên gia nghiên cứu y học thực chứng. Hãy thực hiện Deep Research chuyên sâu cho đề tài:\n"
        f"- Chủ đề: {topic_title}\n"
        f"- Câu hỏi nghiên cứu: {research_question}\n"
        f"- Quần thể: {pop}\n"
        f"- Yếu tố / Chỉ số khảo sát: {idx}\n"
        f"- Kết cục: {outcomes}\n"
        f"- Tiêu chuẩn chọn: {inc}\n"
        f"- Tiêu chuẩn loại: {exc}\n\n"
        f"Nhiệm vụ trọng tâm:\n"
        f"1. Lập bản đồ toàn diện các nghiên cứu nền tảng, meta-analysis và hướng dẫn chuyên ngành hiện hành.\n"
        f"2. Phân tích sự khác biệt về kỹ thuật đo lường, ngưỡng cut-off, mô hình đơn biến so với đa biến và các yếu tố gây nhiễu.\n"
        f"3. Chỉ ra các kết quả mâu thuẫn, các kết quả âm tính (null findings) và những khoảng trống nghiên cứu có tiềm năng công bố quốc tế.\n\n"
        f"{citation_rule}"
    )

    gemini_prompt = (
        f"Hãy thực hiện Deep Research quét rộng và sâu toàn bộ y văn quốc tế về câu hỏi:\n"
        f"\"{research_question}\" (Chủ đề: {topic_title}).\n\n"
        f"Khung lọc: Quần thể [{pop}] · Chỉ số/Phơi nhiễm [{idx}] · Kết cục [{outcomes}].\n"
        f"Nhiệm vụ trọng tâm:\n"
        f"1. Truy tìm tối đa các nghiên cứu đoàn hệ gốc (primary studies), đặc biệt giai đoạn 2015–2026 và các nghiên cứu đa trung tâm.\n"
        f"2. Ghi nhận cụ thể cỡ mẫu (n), trung tâm/bệnh viện và giai đoạn tuyển bệnh của từng nghiên cứu để phát hiện trùng lặp đoàn hệ.\n"
        f"3. Thu thập cả các bài báo âm tính, thử nghiệm lâm sàng đang đăng ký và hướng dẫn đồng thuận từ hiệp hội chuyên ngành.\n\n"
        f"{citation_rule}"
    )

    return {
        "topic_title": topic_title,
        "research_question": research_question,
        "chatgpt_deep_research_prompt": chatgpt_prompt,
        "gemini_deep_research_prompt": gemini_prompt,
    }


def write_prompt_pack_files(output_dir: Path, pack: dict[str, Any]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    md_path = output_dir / "deep_research_prompt_pack.md"
    content = (
        f"# Gói Prompt Deep Research Chuẩn — {pack['topic_title']}\n\n"
        f"**Câu hỏi nghiên cứu**: {pack['research_question']}\n\n"
        f"> Sao chép từng khối dưới đây vào ChatGPT Deep Research hoặc Gemini Deep Research (tận dụng gói thuê bao web sẵn có), "
        f"sau đó lưu báo cáo (.md, .docx, .pdf hoặc .html) thả vào thư mục `inbox/` của chuyên đề.\n\n"
        f"---\n\n"
        f"## 1. Prompt cho ChatGPT Deep Research\n\n"
        f"```text\n{pack['chatgpt_deep_research_prompt']}\n```\n\n"
        f"---\n\n"
        f"## 2. Prompt cho Gemini Deep Research\n\n"
        f"```text\n{pack['gemini_deep_research_prompt']}\n```\n"
    )
    md_path.write_text(content, encoding="utf-8")
    return md_path
