# Từ bài gốc đến trích dẫn sửa được

## Khi viết trong chat

1. Sau khi người dùng duyệt bộ nguồn và yêu cầu viết, đối chiếu từng nhận định với đúng bài, đoạn và trang PDF hoặc mục XML. Ghi “chỉ từ tóm tắt” khi đó là mức truy cập đã dùng. Tách số trang in của bài và số trang trong tệp PDF.
2. Chạy `medlit export-bib --workspace "<WS>" --json`. Thư mục `library` có bộ sưu tập `zotero.rdf` mang tên dự án, EndNote XML kèm đường dẫn PDF cục bộ, RIS, BibTeX và CSL JSON. Các tệp xuất được tạo lại từ hồ sơ MedLit. Dùng bản sao có tên riêng nếu chỉnh metadata thủ công.
3. Dùng `citation-management` nếu đã cài để đối chiếu DOI, tác giả, năm, tập, số, trang hoặc mã bài với Crossref, PubMed và trang nhà xuất bản. Ở máy chỉ cài MedLit, dùng `verify-metadata` và đối chiếu những mục còn thiếu với nhà xuất bản. Ghi trường đã sửa, nguồn và ngày đối chiếu trong dự án. Giữ nguyên mã `id` của bài giữa các lần sửa. Một DOI đúng vẫn cần kiểm tra xem bài có hỗ trợ nhận định hay không.
4. Lưu bản viết UTF-8 dưới `reports/`, đặt tên theo phiên bản. Dùng tiêu đề Markdown và đoạn văn. Gắn mã `id` trong `library/references.json` cho mỗi nhận định, ví dụ `[@pap_a; @pap_b]`. Có thể dùng `[@pap_a, p. 12]` cho số trang đã đối chiếu. Khi số này là trang của tệp PDF, ghi rõ trong câu. MedLit chặn mã lạ, bài chưa duyệt, bài bị rút hoặc có cảnh báo nghiêm trọng. Ghi tác giả tập thể đúng như công bố.
5. Chạy lệnh dưới đây rồi trả cho người dùng đường dẫn tới Word, Markdown và thư viện. Ghi số nguồn đã liên kết với Zotero và số nguồn có metadata nhúng.

```text
medlit write-word --workspace "<WS>" --source "<WS>/reports/ban-viet-v1.md" --json
```

## Khi sửa

- **Đổi bài, thêm bài hoặc bỏ trích dẫn trong Word.** Đặt con trỏ vào trường trích dẫn, chọn Zotero → Add/Edit Citation. Chọn nguồn hoặc chỉnh trang, rồi Refresh. Đổi kiểu trình bày bằng Document Preferences. [Hướng dẫn Word của Zotero](https://www.zotero.org/support/word_processor_plugin_usage/)
- **Liên kết với bộ sưu tập Zotero trên máy.** Nhập `library/zotero.rdf` để mở bộ sưu tập mang tên dự án, hoặc nhập `references.ris` bằng File → Import. Sau đó thêm `--zotero-data "<thư mục chứa zotero.sqlite>"` vào lệnh xuất Word. MedLit tìm DOI duy nhất trong bản sao chỉ đọc của thư viện. Nếu có nhiều mục cùng DOI, chọn đúng mục trong Word hoặc gộp các mục trùng trong Zotero. Mục chưa liên kết dùng metadata nhúng. Nhập RIS xong thì cần xuất lại hoặc chọn lại mục trong Word để liên kết. [Nhập thư viện vào Zotero](https://www.zotero.org/support/kb/importing_standardized_formats)
- **Dùng EndNote.** Mở thư viện dự án trong EndNote, chọn File → Import → File, chọn `endnote.xml` và bộ lọc EndNote generated XML. EndNote quản lý bản `.enl` cùng thư mục `.Data` của nó. Đường dẫn PDF trong XML trỏ tới kho tài liệu trên máy tạo tệp. Sau khi chuyển dự án sang máy khác, chạy lại `export-bib`.
- **Sửa metadata rồi xuất Word từ chat.** Sao chép `references.json` thành `library/da-doi-chieu.json`, chỉnh trường đã đối chiếu, rồi truyền `--bibliography "<WS>/library/da-doi-chieu.json"`. CLI kiểm tra mã bài và DOI với hồ sơ dự án. Khi cần sửa một DOI thực sự sai, xử lý hồ sơ nguồn trước. Mỗi lần xuất tạo một bản Word mới. Nếu đã biên tập trong Word, tiếp tục sửa trực tiếp trên bản đó để giữ thay đổi.
- **Đối chiếu trước khi gửi.** Mở các trường Word và kiểm tra đúng bài, trang, loại nguồn. Trong danh mục, kiểm tra lại tác giả, thứ tự xuất hiện và DOI. Bản Word mẫu dùng kiểu Vancouver và bất kỳ thay đổi kiểu nào được Zotero xử lý qua Refresh.
