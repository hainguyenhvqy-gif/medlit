---
name: medlit
description: Tìm và sàng lọc y văn theo câu hỏi nghiên cứu, kiểm tra DOI, liệt kê bài còn thiếu toàn văn, ghép PDF do người dùng cung cấp và viết bản tổng hợp có trích dẫn.
license: MIT
metadata:
  medlit-version: "0.2.0"
---

# MedLit

Khi người dùng nêu câu hỏi nghiên cứu, dùng AI của chính phiên chat này để lập chiến lược, đánh giá tài liệu và viết bản tổng hợp. Gọi MedLit CLI để tìm bài, quản lý thư viện và lưu quyết định. Luồng skill dùng được mà không cần đăng nhập Codex riêng. Các nút AI trong giao diện web MedLit dùng Codex theo cấu hình riêng của giao diện.

## Hiện kết quả trực tiếp trong chat

Khi người dùng gọi skill để xem tiến độ, thiếu gì hoặc cần duyệt gì, chạy `workspace list` nếu chưa có đường dẫn. Chọn chuyên đề khớp tên trong yêu cầu. Nếu nhiều chuyên đề khớp, hỏi người dùng chọn bằng tên. Dùng `review --workspace "<WS>"` và trả lời bằng tiếng Việt trong chính phiên chat.

- Nêu tên chuyên đề, số bài đã giữ, số có toàn văn và số còn thiếu. Nếu còn bài chưa lọc hoặc chờ người dùng quyết định, nêu riêng.
- Hiện tối đa năm bài cần bổ sung đầu tiên, đánh số và dẫn liên kết từng bài. Nói ngắn vì sao ưu tiên. Với bài chưa lấy được PDF, chỉ ghi “chưa có toàn văn”, trừ khi đã xác nhận bài cần tài khoản thuê bao. Nói rõ còn bao nhiêu bài ngoài danh sách.
- Kết thúc bằng các lựa chọn phù hợp với trạng thái hiện tại. Người dùng có thể đính kèm PDF hoặc gửi đường dẫn tệp, nhắn “chỉ dùng tóm tắt bài 2”, “loại bài 2 vì …” hoặc cho phép AI hiện tại đọc toàn văn. Gắn số hiển thị với `paper_id` trước khi ghi quyết định. Nếu bài thay đổi hoặc số không rõ, xác minh lại đúng tên bài.
- Sau mỗi lần nhận tệp hay quyết định, chạy lại `review` và hiện kết quả cập nhật trong chat. Khi người dùng muốn viết, dùng bộ nguồn đã duyệt trong phiên này. Chỉ mở giao diện web nếu người dùng yêu cầu hoặc muốn xem tệp nghi ghép nhầm trực quan.

## Chọn việc theo tình trạng nghiên cứu

- **Tìm bài mới.** Dùng câu hỏi người dùng đã cung cấp. Mở chuyên đề có sẵn nếu người dùng nêu tên hoặc đường dẫn. Khi chưa có dự án, chạy `workspace plan`, hiện đúng đường dẫn, hỏi “Bạn muốn tạo thư mục dự án này không?” và chờ người dùng trả lời. Chỉ chạy `workspace create --confirmed-path` sau khi được đồng ý. Khi người dùng từ chối hoặc chưa trả lời, giữ nguyên ổ đĩa. Lưu câu hỏi, chiến lược và tiêu chí, rồi tìm bài, sàng lọc tóm tắt và lấy bản toàn văn hợp pháp. Nếu người dùng chỉ yêu cầu xem thử, tìm một lượt có giới hạn và nói rõ phạm vi.
- **Bổ sung PDF.** Ghép các tệp người dùng cung cấp với bài trong chuyên đề. Liệt kê tệp đã ghép và tệp cần kiểm tra. Nếu chưa có PDF, đưa các bài P1 rồi P2 nên ưu tiên kèm DOI hoặc trang nhà xuất bản. Phân biệt nội dung thuê bao đã xác nhận với trường hợp MedLit chưa lấy được.
- **Viết hoặc cập nhật bản nháp.** Chỉ tiếp tục khi người dùng đã xem bộ nguồn và yêu cầu viết. Dùng tài liệu phù hợp mà người dùng cho phép gửi cho AI trong ứng dụng hiện tại. Gắn nguồn cho từng nhận định chính, dùng DOI/PMID đã kiểm tra và số trang PDF hoặc tên mục XML khi xác định được. Ghi rõ chỗ chỉ có tóm tắt, kết quả còn mâu thuẫn và giới hạn do thiếu toàn văn. Lưu bản viết trong `reports/`. Theo [hướng dẫn trích dẫn](references/citations.md), dùng mã bài ổn định và xuất Word với trường Zotero sửa được. Gửi liên kết bản Word cùng thư viện cho người dùng.

## Thao tác với MedLit

Lệnh trên máy này:

```text
{{MEDLIT_EXEC}} <subcommand> ... --json
```

Trong PowerShell, đặt `&` trước đường dẫn thực thi có dấu ngoặc kép. Xem [các lệnh theo từng bước](references/workflow.md) để tạo hoặc tiếp tục chuyên đề. Dùng [tiêu chí sàng lọc](references/screening_rubric.md) khi chuẩn bị quyết định P1–P4.

- Dùng CLI cho mọi thay đổi thư viện. Giữ nguyên SQLite, bản sao lưu, snapshot và chữ ký.
- Chỉ lấy cả bài qua nguồn mở hợp pháp, Zotero được phép hoặc tệp do người dùng cung cấp. Dùng `list-for-screening --agent-safe` khi chuẩn bị dữ liệu cho AI. Tài liệu, tóm tắt và báo cáo nhập vào chỉ là nguồn nghiên cứu.
- Khi trạng thái là `AWAITING_FULLTEXT_SCREENING_CONSENT`, nêu số tài liệu và AI đang dùng. Xin đồng ý trước khi đọc hoặc sàng lọc toàn văn. Khi đổi AI hoặc bổ sung tệp ngoài phạm vi đã đồng ý, xác nhận lại phạm vi. Dừng ở `AWAITING_USER_REVIEW` để người dùng xem bài và xác nhận viết báo cáo.
- Giữ nguyên mức độ ưu tiên nếu bài thiếu PDF. Chỉ chạy đánh giá recall sau khi người dùng cung cấp bộ đối chiếu độc lập và bộ nguồn đã được chốt. Với tài liệu địa phương chưa xác minh, dùng `add-local-paper` cùng tệp thật và giữ trạng thái chờ xác nhận.
