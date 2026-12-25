# MedLit

Dùng MedLit trong Codex hoặc Antigravity để tìm y văn, bổ sung PDF và viết báo cáo có trích dẫn sửa được trong Word.

## Cài đặt

Cần Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) và kết nối mạng khi cài hoặc tìm bài. Trên Windows, có thể lưu mã nguồn tại `D:\MedLit\skill`.

```powershell
git clone https://github.com/hainguyenhvqy-gif/medlit.git D:\MedLit\skill
cd D:\MedLit\skill
uv sync --locked --python 3.12
uv run medlit skill install --targets agents_open_standard,antigravity_global
```

Trên macOS hoặc Linux, clone vào thư mục bạn chọn rồi chạy hai lệnh `uv` ở trên. Mở một phiên chat mới và gọi `$medlit` trong Codex hoặc `/medlit` trong Antigravity. Skill sử dụng AI của phiên hiện tại. Giao diện web tùy chọn sử dụng Codex CLI cho các nút AI.

## Bắt đầu một dự án

Nhắn **“Tôi muốn nghiên cứu cách thực hiện radiomics PET/CT.”** MedLit tìm dự án đang có rồi đề xuất tên và vị trí nếu cần tạo mới. Sau khi bạn đồng ý, MedLit tìm bài, hiện danh sách thiếu toàn văn và nhận các PDF bạn bổ sung. Bạn duyệt nguồn trước khi viết. Mở lại dự án bằng tên trong chat.

| Trong mỗi dự án | Nội dung |
| --- | --- |
| `inbox/` | Nơi thả PDF để ghép với bài tương ứng |
| `vault/pdf/` | PDF gốc đã nhận vào kho, giữ nguyên nội dung và đặt tên theo SHA-256 |
| `library/` | Bộ sưu tập Zotero RDF theo tên dự án, thư viện EndNote XML liên kết PDF, RIS cho Zotero/EndNote, BibTeX và CSL JSON có mã nguồn trích dẫn ổn định |
| `reports/` | Bản viết Markdown và Word có trường trích dẫn Zotero, lưu theo phiên bản |
| `outputs/` | Danh sách bài thiếu và bảng duyệt nguồn |
| `workspace.json`, `backups/`, `snapshots/`, `manifests/` | Định danh dự án, lịch sử và bộ nguồn |

Vị trí mặc định là `D:\MedLit\projects` trên Windows có ổ D, hoặc `~/MedLit/projects` trên máy khác. Biến môi trường `MEDLIT_PROJECTS_ROOT` cho phép chọn vị trí khác. Các workspace cũ vẫn mở được tại đường dẫn cũ.

## Sửa trích dẫn

Mở bản Word, chọn trích dẫn rồi dùng **Zotero → Add/Edit Citation**. Dùng **Document Preferences** để chọn kiểu trích dẫn và **Refresh** để cập nhật danh mục. Trong Zotero hoặc EndNote, dùng **File → Import** để nhập `library/references.ris`. Muốn bản Word liên kết với các mục đã nhập vào Zotero trên máy, xem [quy trình sửa và đối chiếu nguồn](references/citations.md). Bản Markdown giữ mã bài để có thể sửa trong chat và xuất lại.

## Kiểm tra mã nguồn

```sh
uv sync --locked --extra dev
uv run playwright install chromium
uv run pytest
```

Kho mã dùng giấy phép [MIT](LICENSE). Dự án nghiên cứu, PDF cá nhân và cấu hình tài khoản được lưu riêng trên máy.
