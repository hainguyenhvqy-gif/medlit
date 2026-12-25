"use strict";

function guideFor(s) {
  const papers = s.papers || [];
  const preview = s.corpus_preview;
  const blocking = new Set(preview.blocking_p1_papers.map((p) => p.paper_id));
  const usable = (p) => p.screening_decision !== "EXCLUDED";
  const full = (p) => p.evidence_access_level === "L4_FULLTEXT_VALIDATED";
  const pending = (p) =>
    usable(p) && full(p) && (p.screening_stage !== "FULLTEXT" || p.screening_decision === "PENDING");
  const fresh = (p) => p.screening_stage === "UNSCREENED" && usable(p);
  const have = papers.filter((p) => usable(p) && full(p)).length;
  const missing = papers.filter((p) => usable(p) && !full(p)).length;
  const todo = papers.filter(fresh).length;
  const waiting = papers.filter(pending).length;
  const n = blocking.size;
  const shareable = (p) =>
    p.ai_cloud_permitted === true &&
    !["PENDING_HUMAN_CONFIRMATION", "MANUALLY_VERIFIED_LOCAL"].includes(p.metadata_verification_status);
  const permitted = papers.filter(
    (p) => shareable(p) && pending(p) && p.screening_stage === "TITLE_ABSTRACT",
  ).length;
  const abstracts = papers.filter((p) => shareable(p) && fresh(p)).length;
  const stage = s.discovery_state;
  const consent = s.ai_fulltext_screening_consent;
  const reviewing = ["AWAITING_USER_REVIEW", "READY_FOR_LOCK"].includes(stage);
  const canChoose = stage === "AWAITING_FULLTEXT_SCREENING_CONSENT" && waiting > 0 && consent == null;
  const manual = reviewing && (consent === false || s.manual_review_supported);
  const canSign = reviewing && !todo && !waiting && !n && preview.can_lock;
  const canSave = [
    "DRAFT",
    "PROTOCOL_READY",
    "AWAITING_USER_REVIEW",
    "READY_FOR_LOCK",
    "AWAITING_FULLTEXT_SCREENING_CONSENT",
  ].includes(stage);
  const canFind = canSave || stage === "SEARCHING";
  const canDownload =
    !todo &&
    ((stage === "TITLE_ABSTRACT_SCREENING" && missing + have > 0) ||
      stage === "DOWNLOADING" ||
      (reviewing && !waiting && missing > 0));
  const origin = {
    permitted,
    abstracts,
    blocking,
    pending,
    fresh,
    have,
    missing,
    waiting,
    todo,
    canSign,
    canChoose,
    manual,
    canSave,
    canFind,
    canDownload,
  };
  const show = (step, title, description, label, go, link, other) => ({
    ...origin,
    step,
    title,
    description,
    label,
    go,
    link,
    other,
  });
  if (stage === "FAILED_RETRYABLE")
    return show(
      0,
      "Cần kiểm tra lại lần chạy trước",
      "Cập nhật trạng thái chuyên đề. Nếu vẫn gặp lỗi, nhờ AI kiểm tra trước khi chạy lại.",
      "Cập nhật",
      "refresh",
      "Nhờ AI kiểm tra",
      "support",
    );
  if (!s.protocol)
    return show(
      0,
      "Bạn muốn tìm những bài nào?",
      "Kiểm tra câu hỏi nghiên cứu, thêm từ khóa hoặc nhập danh sách tài liệu bạn đã có.",
      "Bắt đầu tìm bài",
      "search",
      "Nhập từ tệp",
      "import",
    );
  if (todo && !abstracts && s.direct_ai && ["PROTOCOL_READY", "SEARCHING", "TITLE_ABSTRACT_SCREENING"].includes(stage))
    return show(1, `${todo} bài cần bạn kiểm tra`, "Những bài này chưa được phép chia sẻ với AI. Hãy kiểm tra nguồn và quyền sử dụng của từng bài trong thư viện.", "Xem bài cần kiểm tra", "unscreened");
  if (todo && ["PROTOCOL_READY", "SEARCHING", "TITLE_ABSTRACT_SCREENING"].includes(stage))
    return show(
      1,
      `${todo} bài cần lọc tóm tắt`,
      s.direct_ai
        ? `Codex sẽ nhận tiêu chí và thông tin tóm tắt của ${abstracts} bài được phép chia sẻ. Không gửi toàn văn. Kết quả sẽ được lưu vào thư viện.`
        : "Mở lại MedLit.cmd để chạy AI trực tiếp. Phiên này hỗ trợ chép yêu cầu.",
      s.direct_ai ? "Lọc tóm tắt bằng AI" : "Chép lời nhắn gửi AI",
      "abstract",
      "Xem danh sách",
      "unscreened",
    );
  if (canChoose && s.direct_ai && permitted)
    return show(
      3,
      `${waiting} bài chờ duyệt toàn văn`,
      `Khi bạn cho phép, MedLit sẽ gửi nội dung của tối đa ${permitted} bài đủ quyền chia sẻ cho Codex để sàng lọc và lưu kết quả. Bạn vẫn có thể tự duyệt.`,
      "Cho phép AI đọc và sàng lọc ngay",
      "consent-run",
      "Xem lựa chọn khác",
      "review",
    );
  if (canChoose)
    return show(
      3,
      `${waiting} bài chờ duyệt toàn văn`,
      "Bạn muốn tự duyệt hay cho phép AI đọc để sàng lọc? Bạn có thể chọn ngay cả khi vẫn còn bài thiếu.",
      "Chọn cách duyệt",
      "review",
      "Xem danh sách",
      "pending_ft",
    );
  if (waiting && consent === true && stage === "FULLTEXT_SCREENING")
    return show(
      3,
      `${waiting} bài chờ AI sàng lọc`,
      s.direct_ai
        ? `Bạn đã cấp quyền. Codex sẽ sàng lọc tối đa ${permitted} bài được phép chia sẻ và lưu kết quả theo từng lô.`
        : "Mở lại MedLit.cmd để chạy AI trực tiếp. Phiên này hỗ trợ chép yêu cầu.",
      s.direct_ai ? "Sàng lọc bằng AI" : "Chép lời nhắn gửi AI",
      "fulltext",
      "Xem danh sách",
      "pending_ft",
    );
  if (
    waiting &&
    reviewing &&
    !s.manual_review_supported &&
    papers.some((p) => pending(p) && p.screening_stage !== "FULLTEXT")
  )
    return show(
      3,
      "Có toàn văn mới cần duyệt",
      "Mở lại MedLit.cmd để dùng phiên bản hỗ trợ duyệt bài được bổ sung sau vòng tải.",
      "Xem bài bổ sung",
      "pending_ft",
    );
  if (waiting && manual)
    return show(
      3,
      `Bạn còn ${waiting} bài cần tự duyệt`,
      "Mở danh sách, đối chiếu bản toàn văn với tiêu chí và chọn giữ hoặc loại từng bài.",
      "Duyệt từng bài",
      "pending_ft",
    );
  if (waiting && reviewing && consent === true)
    return show(
      3,
      `${waiting} bài cần xem lại`,
      "Kiểm tra các bài chưa có kết luận sau vòng sàng lọc trước khi chốt.",
      "Xem danh sách",
      "pending_ft",
      "Nhờ AI kiểm tra",
      "support",
    );
  if (stage === "DOWNLOADING")
    return show(
      2,
      "Kiểm tra tiến độ tải toàn văn",
      "Cập nhật để xem số bài đã tải. Nếu lần tải trước bị gián đoạn, bạn có thể tiếp tục trong mục Tìm bài.",
      "Cập nhật",
      "refresh",
      "Tìm toàn văn",
      "download",
    );
  if (!papers.length)
    return show(
      0,
      "Tìm tài liệu cho chuyên đề",
      "Kiểm tra từ khóa trước khi tìm hoặc nhập danh sách tài liệu đã có.",
      "Tìm bài",
      "search",
      "Nhập từ tệp",
      "import",
    );
  if (stage === "TITLE_ABSTRACT_SCREENING" && have && !missing)
    return show(
      2,
      "Kiểm tra toàn văn đã thu thập",
      "Hoàn tất bước kiểm tra nguồn để chuyển sang duyệt bài.",
      "Tới bước kiểm tra",
      "download",
    );
  if (stage === "TITLE_ABSTRACT_SCREENING" && missing)
    return show(
      2,
      `Tìm toàn văn cho ${missing} bài`,
      "MedLit sẽ kiểm tra thư viện Zotero và các nguồn truy cập mở. Bạn sẽ được hỏi trước khi AI đọc toàn văn.",
      "Tới bước tải toàn văn",
      "download",
    );
  if (stage === "TITLE_ABSTRACT_SCREENING" && !missing && !have)
    return show(
      1,
      "Chưa có bài nào được giữ lại",
      "Kiểm tra các bài đã loại hoặc trao đổi với AI về tiêu chí sàng lọc.",
      "Xem bài đã loại",
      "excluded",
      s.direct_ai ? "Hỏi AI về bước tiếp theo" : "Chép lời nhắn gửi AI",
      "support",
    );
  if (reviewing && n)
    return show(
      4,
      `${n} bài ưu tiên cao cần xử lý`,
      "Bổ sung toàn văn hoặc ghi nhận quyết định cho từng bài P1 trước khi chốt bộ tài liệu.",
      `Xử lý ${n} bài P1`,
      "blocking",
    );
  if (canSign && s.corpus_versions.length && stage === "READY_FOR_LOCK")
    return show(
      5,
      "Đã có phiên bản được ký",
      "Bạn có thể kiểm tra các phiên bản đã ký hoặc xuất danh mục hiện tại.",
      "Xem phiên bản",
      "history",
      "Xuất tệp",
      "export",
    );
  if (canSign)
    return show(
      4,
      `Xem lại ${preview.selected_total} bài trước khi ký`,
      "Kiểm tra danh sách và các quyền sử dụng trước khi chốt bộ tài liệu.",
      "Xem và ký",
      "sign",
      "Mở thư viện",
      "library",
    );
  if (reviewing && missing)
    return show(
      2,
      `${missing} bài còn thiếu toàn văn`,
      "Thêm PDF từ máy hoặc thử tìm bản truy cập mở.",
      "Xem bài thiếu",
      "missing_all",
      canDownload ? "Tìm toàn văn" : null,
      "download",
    );
  if (stage === "SEARCHING" && !todo)
    return show(
      0,
      "Kiểm tra kết quả tìm kiếm",
      "Cập nhật khi tìm kiếm hoàn tất hoặc kiểm tra lại từ khóa.",
      "Cập nhật",
      "refresh",
      "Xem từ khóa",
      "search",
    );
  return show(
    3,
    "Xem lại danh sách bài",
    "Kiểm tra các bài đã chọn và những bài còn chờ xử lý trước khi tiếp tục.",
    "Mở thư viện",
    "library",
    "Nhờ AI kiểm tra",
    "support",
  );
}
