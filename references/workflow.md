# Chạy MedLit từ ứng dụng AI

Dùng đường dẫn lệnh đã cài trong [SKILL.md](../SKILL.md). Các ví dụ dùng `medlit` để chỉ lệnh đó. `<WS>` là đường dẫn chuyên đề, `<OUT>` là thư mục `outputs` của chuyên đề. Giữ nguyên câu hỏi, bộ nguồn và tiêu chí đang dùng khi tiếp tục. Kiểm tra `medlit status --workspace "<WS>" --json` trước khi ghi thêm.

## Xem thiếu gì và duyệt ngay trong chat

```text
medlit workspace list --json
medlit review --workspace "<WS>" --json
```

`workspace list` tìm chuyên đề gần đây và trong dự án hiện tại. Có thể thêm `--root "<thư mục>"` cho vị trí người dùng chỉ định. Sau khi lấy bài, dùng `review` ngay cả khi người dùng chưa hỏi tiến độ.

- `payload.counts` ghi số bài giữ lại, toàn văn và bài thiếu. Trong số bài thiếu, `kept_as_abstract` là số đã có quyết định chỉ dùng tóm tắt. `pending_pdf` là số còn cần bổ sung, gồm `pending_with_abstract` và `pending_without_abstract`. `payload.pending_by_priority` đếm riêng P1–P4.
- Khi `next_action` là `REVIEW_MISSING_PDFS`, chạy lệnh `review` ở trên, bỏ `--limit` để lấy đủ. Chỉ dùng `--limit` để xem nhanh. Nếu `missing_truncated` đúng thì còn bài chưa hiển thị.
- Dùng `payload.missing` làm danh sách trong chat. Giữ liên hệ giữa `number`, `paper_id`, tên bài và `revision_id` của lượt đã hiển thị. Dẫn `link` hoặc `pmc_link` nếu có. Nếu thiếu cả hai, ghi tên chính xác để tìm. Nêu rõ khi `has_abstract` sai, `metadata_status` báo lệch thông tin hoặc `integrity_flags` có đính chính. Cung cấp `payload.exports` và `payload.inbox` cùng danh sách.
- Khi `next_action` là `AWAIT_USER_PDF_DECISION`, dừng để người dùng gửi PDF, quyết định theo số hoặc chủ động tiếp tục. Nếu họ muốn tiếp tục với các tài liệu đã có, chạy `medlit review --workspace "<WS>" --proceed-with-available --json`. Tùy chọn này chỉ xác định bước kế tiếp, giữ nguyên quyết định từng bài và quyền đọc.

Khi người dùng chỉ rõ bài, xác nhận tên và lấy đúng `paper_id` của dòng tương ứng. Chỉ dùng tóm tắt nếu `has_abstract` đúng. Nếu không có tóm tắt, nêu rõ cần PDF để dùng bài đó.

```text
medlit import-pdfs --workspace "<WS>" --file "<đường dẫn PDF>" --json
medlit override-paper --workspace "<WS>" --paper-id "<paper_id>" --p1-resolution ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION --note "<quyết định của người dùng>" --json
medlit override-paper --workspace "<WS>" --paper-id "<paper_id>" --p1-resolution EXCLUDED --exclusion-code OTHER --note "<lý do người dùng nêu>" --json
```

Có thể lặp `--file` cho nhiều tệp. Nếu ứng dụng chat chỉ gửi nội dung tệp mà không cung cấp đường dẫn PDF có thể đọc, chỉ người dùng đến thư mục `inbox` từ kết quả `review`. Với tệp không khớp, nêu lý do cụ thể và đề nghị bản đúng bài. Khi người dùng chưa muốn xử lý một bài, giữ nguyên trạng thái và tiếp tục các mục khác theo yêu cầu.

## Tìm bài và lập danh sách PDF cần bổ sung

1. Tra `workspace list` để tiếp tục một chuyên đề đã có. Nếu cần tạo mới, lấy đường dẫn đề xuất bằng lệnh đầu, hỏi người dùng có tạo tại đó không và chờ họ đồng ý. Khi họ đồng ý, chạy lệnh thứ hai với đúng đường dẫn vừa duyệt. Có thể thêm cùng một `--root` vào cả hai lệnh nếu người dùng chọn một ổ khác. Khi tên trùng, đề nghị mở lại hoặc hỏi tên mới.

   ```text
   medlit workspace plan --title "<tiêu đề>" --json
   medlit workspace create --title "<tiêu đề>" --question "<câu hỏi>" --confirmed-path "<đường dẫn đã duyệt>" --json
   ```

2. Đọc [tiêu chí sàng lọc](screening_rubric.md). Lưu một tệp JSON UTF-8 với các trường trong ví dụ dưới đây. Điều chỉnh tiêu chí và truy vấn theo câu hỏi. Chọn CHARMS-PF cho yếu tố tiên lượng, TRIPOD+AI cho mô hình dự báo, PIRD cho độ chính xác chẩn đoán và PICO cho can thiệp. Với câu hỏi phương pháp, ưu tiên hướng dẫn và tiêu chuẩn có thể áp dụng. Nếu cần, đọc tiêu chí hiện có bằng `medlit protocol show --workspace "<WS>" --json`.

   ```json
   {
     "research_question": "Một nghiên cứu radiomics PET/CT cần thực hiện những bước nào?",
     "framework_type": "TRIPOD+AI",
     "inclusion_criteria": ["Hướng dẫn phương pháp hoặc chuẩn báo cáo áp dụng cho radiomics PET/CT"],
     "exclusion_criteria": ["Bài ứng dụng không mô tả phương pháp liên quan"],
     "search_strategies": {
       "pubmed": "(PET[tiab] OR nuclear medicine[tiab]) AND radiomic*[tiab]",
       "paper_search_mcp": "PET CT radiomics methodology guidelines"
     }
   }
   ```

   ```text
   medlit protocol save --workspace "<WS>" --file "<OUT>/protocol.json" --json
   medlit search --workspace "<WS>" --from-protocol --max-results 24 --mcp-per-source 6 --sources europepmc,crossref --verify-metadata --json
   ```

   Số lượng trên phù hợp một lượt thử. Nếu người dùng yêu cầu tổng quan hệ thống, chọn nguồn và giới hạn theo giao thức của nghiên cứu. Đọc thống kê từng nguồn, báo nơi lỗi hoặc truy vấn hạn chế. Chỉ nhập báo cáo hay danh mục người dùng cung cấp qua `import-report --file ... --tool ...` hoặc `import-bib --file ...`. `prompt-pack` là tùy chọn cho người muốn chạy Deep Research từ bên ngoài.

3. Lấy từng lô tóm tắt và ghi quyết định theo rubric, giữ các bài chưa rõ ở vòng tóm tắt. Lưu toàn bộ nội dung hướng dẫn và tiêu chí đã dùng trong tệp prompt riêng. Khi biết tên mô hình, ghi vào `--actor-id`. Nếu phiên chat không cung cấp tên mô hình, ghi tên ứng dụng đang chạy.

   ```text
   medlit list-for-screening --workspace "<WS>" --stage TITLE_ABSTRACT --agent-safe --limit 15 --output "<OUT>/ta_candidates.json" --json
   medlit screen-apply --workspace "<WS>" --stage TITLE_ABSTRACT --decisions-file "<OUT>/ta_decisions.json" --prompt-file "<OUT>/ta_prompt.txt" --actor-type model --actor-id "<tên AI>" --json
   medlit download --workspace "<WS>" --max-papers 40 --json
   medlit export-missing --workspace "<WS>" --json
   medlit review --workspace "<WS>" --json
   ```

   Tăng giới hạn tải khi phạm vi yêu cầu nhiều hơn. `list-for-screening` trả các bài chưa được đánh giá ở vòng tóm tắt, nên lặp lại theo lô đến hết phạm vi. Với từng lô, lưu quyết định và prompt riêng. Trình bày danh sách theo mục đầu. Nếu chỉ được yêu cầu tìm và báo bài thiếu, dừng tại đây.

## Nhận PDF và xin phép đọc

- Chỉ đưa PDF của chuyên đề vào `inbox/` hoặc chỉ định thư mục riêng chứa các tệp người dùng chọn. Chạy `medlit import-pdfs --workspace "<WS>" --dir "<thư mục PDF>" --json`. Nếu nghi ghép nhầm, mở `medlit ui --workspace "<WS>"` để người dùng xác nhận trong giao diện. Với tệp ảnh quét, yêu cầu bản có chữ hoặc OCR hợp lệ trước khi dùng làm nguồn.
- Khi đến `ASK_USER_FOR_FULLTEXT_SCREENING_CONSENT`, dùng `payload.counts.fulltext_shareable` từ `review` để nêu số bài được phép chia sẻ. Nếu số này bằng 0, chuyển cho người dùng xem nguồn. Kiểm tra `payload.fulltext_consent` và phạm vi AI, tài liệu đã được đồng ý. Chỉ ghi `medlit consent-fulltext-screening --workspace "<WS>" --allow true --json` nếu người dùng đồng ý rõ ràng. Chỉ ghi `--allow false` khi họ từ chối đọc toàn văn. Nếu họ yêu cầu bổ sung bài, tạm dừng hoặc chưa trả lời, giữ nguyên quyền hiện có.
- Dùng `list-for-screening --workspace "<WS>" --stage FULLTEXT --agent-safe --limit 15 --output "<OUT>/ft_candidates.json" --json` để lấy đường dẫn PDF/XML trong vault. Sàng lọc theo rubric, chỉ đọc các tệp được liệt kê. Với bài không có tệp có thể đọc, ghi chờ người dùng xem. Lưu prompt và quyết định như vòng tóm tắt, đổi stage thành `FULLTEXT`. Thêm `--more-batches` vào `screen-apply` nếu còn lô sau. Chỉ chuyển sang báo cáo sau khi người dùng xem bộ nguồn và yêu cầu viết.

## Viết bản nháp trong phiên chat

Sau khi người dùng duyệt bộ nguồn, lấy tóm tắt của các bài đã giữ bằng `list-for-screening --stage TITLE_ABSTRACT --agent-safe --include-screened`. Nếu được đồng ý đọc toàn văn, lấy các nguồn hợp lệ bằng `--stage FULLTEXT --agent-safe --include-screened`. Thêm `--workspace` và `--output` như các ví dụ trên. Chọn các bài trả lời trực tiếp nhất. Đối chiếu số liệu, đơn vị và ngữ cảnh với nguồn. Gắn mã bài theo [quy trình trích dẫn](citations.md), mức bằng chứng và vị trí nếu có. Ghi các bài chính còn thiếu ở cuối bản nháp. Lưu Markdown UTF-8 trong `reports/`, xuất Word và giữ lại các phiên bản cũ.

Nếu người dùng dùng các nút AI của giao diện web MedLit, phần AI ở đó chạy bằng Codex. Để dùng Antigravity hoặc DeepSeek trong phiên chat, gọi CLI theo các lệnh trên.
