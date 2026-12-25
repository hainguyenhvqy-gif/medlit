(function () {
  "use strict";

  const UI_TOKEN = window.__MEDLIT_TOKEN__ || "";
  const state = {
    workspaces: [],
    currentPath: sessionStorage.getItem("medlit.path") || window.__MEDLIT_INITIAL_WORKSPACE__ || "",
    summary: null,
    filter: "all",
    seq: 0,
    page: 0,
    job: "",
    starting: false,
    search: "",
    activeJobTimer: null,
    pendingSinglePaperId: "",
    stagedQueue: [],
  };

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s ?? "").replace(
      /[&<>"']/g,
      (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
    );
  const cleanTitle = (s) =>
    String(s ?? "")
      .replace(/&lt;\/?(?:sup|sub|i|b|em|strong)&gt;/gi, "")
      .replace(/<\/?(?:sup|sub|i|b|em|strong)>/gi, "")
      .replace(/\s+/g, " ")
      .trim();

  function toast(msg, isError = false) {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast show" + (isError ? " error" : "");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => {
      el.className = "toast";
    }, 4200);
  }

  async function api(url, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (url.startsWith("/api/ai/") || (opts.method && opts.method.toUpperCase() !== "GET")) {
      headers["X-MedLit-UI-Token"] = UI_TOKEN;
    }
    const resp = await fetch(url, { ...opts, headers });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `HTTP ${resp.status}`);
    }
    return data;
  }

  const icons = {
    home: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
    search: "M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0zm-2 6 6 6",
    books: "M4 4v16M8 4v16m4-16v16m3-15 5 15M3 8h6m2 9h2",
    folder: "M3 5a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
    review: "M9 5H5v16h14V5h-4M9 3h6v4H9zm-1 11 3 3 5-6",
    download: "M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
    upload: "M12 16V3m-5 5 5-5 5 5M4 15v5h16v-5",
    plus: "M12 5v14M5 12h14",
    check: "m5 12 4 4 10-10",
    arrow: "M4 12h16m-6-6 6 6-6 6",
    settings: "M3 7h5m4 0h9M3 17h10m4 0h4M8 5h4v4H8zm5 10h4v4h-4z",
    refresh: "M20 10a8 8 0 1 0-1 7m1-13v6h-6",
    right: "m9 6 6 6-6 6",
    copy: "M9 9h11v12H9zM4 15V3h11v2",
  };
  const icon = (k) =>
    `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[k]}"/></svg>`;
  document.querySelectorAll("[data-icon]").forEach((el) => (el.innerHTML = icon(el.dataset.icon)));
  const actions = (label, go, link, other) =>
    `<button class="btn primary" data-go="${go}">${esc(label)} ${icon("arrow")}</button>` +
    (link ? `<button class="link" data-go="${other}">${esc(link)}</button>` : "");

  function switchTab(tabId, focusId) {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabId);
      if (b.dataset.tab === tabId) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === tabId));
    if (tabId === "tab-library" && state.summary) renderPaperTable();
    if (focusId) {
      const el = $(focusId);
      if (el.tagName === "DETAILS") el.open = true;
      el.scrollIntoView({ block: "center" });
      if (el.matches("input, textarea")) el.focus({ preventScroll: true });
    } else window.scrollTo(0, 0);
  }

  function openFilter(filter) {
    state.filter = filter;
    state.page = 0;
    $("paper-search").value = state.search = "";
    syncFilterPills();
    switchTab("tab-library");
  }

  const taskLabel = {
    plan: "Đề xuất chiến lược",
    abstract: "Lọc tóm tắt",
    fulltext: "Duyệt toàn văn",
    support: "Gợi ý bước tiếp theo",
    discover: "Tìm và lọc tài liệu",
    draft: "Viết báo cáo nháp",
  };
  const aiStorage = () => "medlit.ai." + state.summary.workspace_uuid;
  const lines = (id) =>
    $(id)
      .value.split(/\r?\n/)
      .map((t) => t.trim())
      .filter(Boolean);
  const aiRunning = () => state.job?.startsWith("ai_");
  function freezeAI(busy) {
    $("workspace-select").disabled = $("btn-new-ws-jump").disabled = $("btn-refresh").disabled = busy;
    $("main-nav").inert = busy;
    document.querySelectorAll(".tab-panel,.brand").forEach((el) => (el.inert = busy));
    $("ai-cancel").hidden = !busy;
    $("ai-close").hidden = busy;
    $("ai-progress").hidden = !busy;
    $("ai-panel").classList.toggle("ai-busy", busy);
  }
  function startAI(task) {
    if (state.job || state.starting || state.savingConsent) return;
    const s = state.summary;
    if (!s.direct_ai) return writeToAgent(task);
    const question = $("prot-question").value.trim();
    if (task === "plan" && (question.length < 3 || question.length > 3500)) {
      $("prot-question").focus();
      return toast("Câu hỏi cần có từ 3 đến 3.500 ký tự.", true);
    }
    const req = {
      workspace: state.currentPath,
      workspace_uuid: s.workspace_uuid,
      revision_id: s.revision_id,
      task,
    };
    if (task === "plan") Object.assign(req, { question, framework: $("prot-framework").value });
    return watchAI(req);
  }
  function panelButton(text, handler, primary = false) {
    const b = document.createElement("button");
    b.className = primary ? "btn teal" : "btn";
    b.textContent = text;
    b.onclick = handler;
    $("ai-actions").append(b);
  }
  function showDraft(data, revision, question, framework) {
    if (!data || revision !== state.summary.revision_id) {
      $("ai-message").textContent = "Chuyên đề đã thay đổi. Hãy tạo đề xuất mới.";
      return;
    }
    $("ai-message").textContent =
      "Bản nháp chưa thay đổi chiến lược đã lưu. Áp dụng vào biểu mẫu để chỉnh sửa trước khi tìm.";
    const parts = [
      ["Câu hỏi", question],
      ["Từ khóa", data.keywords],
      ["PubMed", data.pubmed],
      ["Tiêu chí chọn", data.inclusion.join("\n")],
      ["Tiêu chí loại", data.exclusion.join("\n")],
    ];
    for (const [name, v] of parts) {
      const section = document.createElement("div");
      const head = document.createElement("strong");
      head.textContent = name;
      const p = document.createElement("p");
      p.textContent = v;
      section.append(head, p);
      $("ai-output").append(section);
    }
    panelButton(
      "Áp dụng vào biểu mẫu",
      () => {
        if (revision !== state.summary.revision_id)
          return toast("Chuyên đề đã thay đổi. Hãy tạo lại bản nháp.", true);
        $("prot-question").value = question;
        $("prot-framework").value = framework;
        $("prot-pubmed-query").value = data.pubmed;
        $("prot-mcp-query").value = data.keywords;
        $("include-rules").value = data.inclusion.join("\n");
        $("exclude-rules").value = data.exclusion.join("\n");
        $("advanced-search").open = true;
        $("ai-panel").hidden = true;
        switchTab("tab-search");
        toast("Đã điền bản nháp. Chọn Tìm bài hoặc Lưu khi bạn đã xem xong.");
      },
      true,
    );
  }

  async function watchAI(req, existingId = "") {
    if (state.job || !state.summary) return;
    const key = aiStorage();
    const panel = $("ai-panel");
    state.job = existingId || "ai_starting";
    panel.hidden = false;
    panel.classList.remove("ai-error");
    $("ai-title").textContent = "Codex · " + (taskLabel[req.task] || "Đang lấy tiến độ");
    $("ai-message").textContent = "Đang kết nối với Codex…";
    $("ai-output").replaceChildren();
    $("ai-actions").replaceChildren();
    $("ai-progress").removeAttribute("value");
    $("ai-cancel").textContent = "Dừng";
    $("ai-cancel").disabled = true;
    freezeAI(true);
    window.scrollTo(0, 0);
    let job,
      id = existingId;
    try {
      if (!id) {
        const started = await api("/api/ai/start", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(req),
        });
        id = started.job_id;
        if (!id) throw Error("Chưa tạo được tác vụ.");
      }
      state.job = id;
      sessionStorage.setItem(key, id);
      $("ai-cancel").disabled = false;
      let misses = 0;
      while (state.job === id) {
        try {
          job = await api("/api/ai/jobs/" + encodeURIComponent(id));
          misses = 0;
        } catch (err) {
          if (++misses >= 3) throw err;
          $("ai-message").textContent = "Đang kết nối lại để kiểm tra tiến độ…";
          await new Promise((resolve) => setTimeout(resolve, 1200));
          continue;
        }
        $("ai-title").textContent = "Codex · " + taskLabel[job.task];
        $("ai-message").textContent = job.message;
        if (job.total > 1) {
          $("ai-progress").max = job.total;
          $("ai-progress").value = job.done + (job.skipped || 0);
        }
        if (job.status !== "running") break;
        await new Promise((resolve) => setTimeout(resolve, 900));
      }
    } catch (err) {
      job = { status: "failed", task: job?.task || req.task, message: err.message };
    } finally {
      sessionStorage.removeItem(key);
      state.job = "";
      freezeAI(false);
    }
    if (!state.summary || key !== aiStorage()) return;
    if (job.processed_ids?.length) {
      state.lastResults = new Set(job.processed_ids);
      $("ai-recent").hidden = false;
    }
    const quickTask = ["discover", "draft"].includes(job.task);
    if (["abstract", "fulltext"].includes(job.task) || quickTask) {
      await loadSummary();
      if (!state.summary || key !== aiStorage()) return;
    }
    $("ai-message").textContent = job.message;
    if (quickTask) {
      if (job.status === "failed") panel.classList.add("ai-error");
      panelButton("Mở Nghiên cứu nhanh", () => location.assign("/?current=1"), true);
      return;
    }
    if (job.status === "failed") {
      panel.classList.add("ai-error");
      if (job.task) panelButton("Chép yêu cầu dự phòng", () => writeToAgent(job.task));
    } else if (job.status === "completed" && job.task === "plan") {
      showDraft(job.result, job.revision_id, req.question || job.question, req.framework || job.framework);
    } else if (job.status === "completed" && job.task === "support") {
      $("ai-message").textContent = job.result.advice;
    } else if (job.status === "completed") {
      panelButton(
        "Xem kết quả",
        () => {
          panel.hidden = true;
          openFilter(job.done ? "ai_recent" : job.task === "fulltext" ? "pending_ft" : "unscreened");
        },
        true,
      );
      panelButton("Xem bước tiếp theo", () => {
        panel.hidden = true;
        switchTab("tab-home");
      });
    }
    if (job.status === "cancelled" || job.status === "failed") {
      if (job.task && (job.task === "plan" || state.guide.go === job.task)) {
        panelButton(job.done ? "Chạy tiếp" : "Thử lại", () => startAI(job.task), true);
      }
    }
  }
  $("ai-close").onclick = () => {
    $("ai-panel").hidden = true;
  };
  $("ai-cancel").onclick = async () => {
    if (!aiRunning() || state.job === "ai_starting") return;
    $("ai-cancel").disabled = true;
    $("ai-cancel").textContent = "Đang dừng…";
    try {
      await api("/api/ai/jobs/" + encodeURIComponent(state.job) + "/stop", { method: "POST" });
    } catch (err) {
      toast(err.message, true);
      $("ai-cancel").disabled = false;
    }
  };

  function writeToAgent(task) {
    const s = state.summary;
    const scripts = {
      abstract:
        "Hãy sàng lọc những tiêu đề và tóm tắt chưa được duyệt theo tiêu chí đã lưu, xếp ưu tiên và ghi kết quả theo quy trình MedLit. Nếu thiếu tiêu chí, hỏi tôi trước. Chỉ làm vòng tóm tắt, không đọc toàn văn.",
      fulltext:
        "Kiểm tra trạng thái và quyền đọc toàn văn trong MedLit trước. Chỉ khi đã có quyền và đúng giai đoạn, hãy sàng lọc các bài toàn văn còn chờ theo tiêu chí đã lưu, ghi kết quả và dừng để tôi xem lại. Không phân tích sâu hoặc ký thay tôi.",
      plan: "Giúp tôi đề xuất tiêu chí chọn bài và từ khóa tiếng Anh cho PubMed cùng các nguồn khác dựa trên câu hỏi nghiên cứu đã lưu. Đưa bản nháp để tôi xem trước, chưa thay đổi dữ liệu.",
      support:
        "Kiểm tra trạng thái chuyên đề và giải thích bước tiếp theo. Không thay đổi dữ liệu, không đọc toàn văn.",
    };
    $("copy-text").value =
      `Dùng kỹ năng MedLit cho chuyên đề ${s.slug} tại "${s.workspace_path}". ${scripts[task]}`;
    $("copy-result").textContent = "";
    return copyText($("copy-text").value, true);
  }
  async function copyText(text, forAgent = false) {
    if (!text) return toast("Chưa có nội dung để sao chép.", true);
    try {
      await navigator.clipboard.writeText(text);
      toast(
        forAgent
          ? "Đã chép. Dán nguyên lời nhắn vào Codex hoặc Antigravity, không cần sửa đường dẫn."
          : "Đã sao chép. Bạn có thể dán vào cửa sổ chat.",
      );
    } catch {
      $("copy-heading").textContent = forAgent ? "Lời nhắn cho AI" : "Sao chép nội dung";
      $("copy-help").textContent =
        "Trình duyệt chưa cho phép sao chép tự động. Bạn có thể sao chép thủ công bên dưới.";
      if (!$("copy-dialog").open) $("copy-dialog").showModal();
      $("copy-text").value = text;
      $("copy-text").select();
      $("copy-result").textContent = "Hãy nhấn Ctrl+C hoặc chọn Sao chép trên thiết bị.";
    }
  }
  $("copy-confirm").onclick = async () => {
    $("copy-result").textContent = "";
    await copyText($("copy-text").value);
    if (!$("copy-result").textContent) $("copy-dialog").close();
  };
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("button");
    if (!b || b.disabled) return;
    if (b.hasAttribute("data-close")) return b.closest("dialog").close();
    if (b.dataset.tab) return switchTab(b.dataset.tab);
    const go = b.dataset.go;
    if (!go) return;
    if (go === "new") return $("btn-new-ws-jump").click();
    if (go === "refresh") return loadWorkspaces();
    if (!state.summary) return;
    if (go === "consent-run") return setConsent(true, true);
    if (["abstract", "fulltext", "plan", "support"].includes(go)) return startAI(go);
    if (go === "review") return switchTab("tab-lock");
    if (go === "sign" || go === "history")
      return switchTab("tab-lock", go === "sign" ? "sign-options" : "history");
    if (go === "import" || go === "download") return switchTab("tab-search", go + "-card");
    if (["search", "home", "export"].includes(go)) return switchTab("tab-" + go);
    openFilter(go === "library" ? "all" : go);
  });

  function displayMode(mode, message = "") {
    $("empty").hidden = mode !== "empty";
    $("workspace-body").hidden = $("main-nav").hidden = mode !== "ready";
    $("loading").hidden = mode !== "loading";
    $("loading").textContent = message;
    $("workspace-select").disabled = !state.workspaces.length;
  }
  function workspaceError(err) {
    state.summary = null;
    displayMode("loading", "Không mở được chuyên đề. " + err.message);
    const retry = document.createElement("button");
    retry.className = "btn";
    retry.textContent = "Thử lại";
    retry.dataset.go = "refresh";
    $("loading").append(" ", retry);
  }

  async function loadWorkspaces(selectPath) {
    const seq = ++state.seq;
    try {
      const data = await api("/api/workspaces");
      if (seq !== state.seq) return;
      state.workspaces = data.workspaces || [];
      const sel = $("workspace-select");
      sel.replaceChildren();
      if (!state.workspaces.length) {
        state.currentPath = "";
        state.summary = null;
        sel.add(new Option("Chưa có chuyên đề", ""));
        displayMode("empty");
        return;
      }
      for (const w of state.workspaces) sel.add(new Option(w.title || w.slug, w.path));
      const target = selectPath || state.currentPath || sessionStorage.getItem("medlit.path") || "";
      const match = state.workspaces.find((w) => w.path.toLowerCase() === target.toLowerCase());
      state.currentPath = sel.value = (match || state.workspaces[0]).path;
      await loadSummary();
    } catch (err) {
      if (seq === state.seq) workspaceError(err);
    }
  }
  async function loadSummary() {
    const path = state.currentPath;
    if (!path) return;
    const seq = ++state.seq;
    const changed = state.summary?.workspace_path !== path;
    if (changed) {
      displayMode("loading", "Đang mở chuyên đề…");
      state.summary = null;
      state.filter = "all";
      state.page = 0;
      $("paper-search").value = state.search = "";
      $("sig-strip").open = $("history").open = $("sign-options").open = $("advanced-search").open = false;
      $("verify-sigs-result").style.display = $("recall-result-box").style.display = "none";
      $("gold-file-input").value = $("verify-expected-fp").value = "";
      $("copy-text").value = "";
      $("staged-list").replaceChildren();
      $("sign-local-passphrase").value = "";
      $("sign-local-paper-id").value = "";
      $("loc-file").value = "";
      ["loc-title", "loc-journal", "loc-year", "loc-authors", "loc-notes"].forEach(
        (id) => ($(id).value = ""),
      );
      state.stagedQueue = [];
      state.lastResults = null;
      $("ai-recent").hidden = true;
      $("ai-panel").hidden = true;
      $("ai-output").replaceChildren();
      state.pendingSinglePaperId = "";
    }
    $("btn-refresh").classList.add("busy");
    try {
      const data = await api("/api/workspace/summary?path=" + encodeURIComponent(path));
      if (seq !== state.seq || path !== state.currentPath) return;
      if (changed || data.revision_id !== state.summary?.revision_id) {
        for (const k of ["chk-approve-corpus", "chk-allow-ai", "chk-allow-nlm"]) $(k).checked = false;
        $("lock-passphrase").value = "";
      }
      state.summary = data;
      state.guide = guideFor(data);
      sessionStorage.setItem("medlit.path", path);
      $("workspace-select").title = data.title;
      $("workspace-select").value = path;
      if (changed) switchTab("tab-home");
      displayMode("ready");
      renderAll();
      const active = data.active_ai_job || (changed && sessionStorage.getItem(aiStorage()));
      if (data.direct_ai && active && !state.job) watchAI({}, active);
    } catch (err) {
      if (seq === state.seq) workspaceError(err);
    } finally {
      if (seq === state.seq) $("btn-refresh").classList.remove("busy");
    }
  }

  function renderHome() {
    const s = state.summary,
      g = state.guide;
    const n = g.blocking.size;
    $("topic-title").textContent = s.title.replace(/([A-Za-z0-9])-(?=[A-Za-z0-9])/g, "$1\u2011");
    $("sig-status").textContent = s.corpus_versions.length
      ? `${s.corpus_versions.length} phiên bản đã ký`
      : "Bản nháp";
    $("sig-banner-text").textContent = s.signature_banner;
    $("ws-meta-right").textContent = `${s.slug} · ${s.discovery_state} · ${s.revision_id}`;
    $("next-title").textContent = g.title;
    $("next-description").textContent = g.description;
    $("next-actions").innerHTML = actions(g.label, g.go, g.link, g.other);
    const total = g.have + g.missing;
    const num = s.papers.length;
    const row = (v, text, key, color) =>
      `<button class="stat" data-go="${key}"><span class="dot ${color}"></span>${text}<strong>${v}</strong>${icon("right")}</button>`;
    $("stats").innerHTML = num
      ? `<div class="total"><strong>${num}</strong> bài sau khi loại trùng</div>
       <div class="meter" aria-hidden="true"><span style="width:${num ? (100 * g.have) / num : 0}%"></span><span style="width:${num ? (100 * g.missing) / num : 0}%"></span></div>` +
        row(g.have, "Đã có toàn văn", "l4_ready", "green") +
        row(g.missing, "Chưa có toàn văn", "missing_all", "gold") +
        row(num - total, "Đã loại", "excluded", "grey") +
        (n
          ? `<button class="priority" data-go="blocking"><span><b>${n} bài ưu tiên cao (P1)</b> cần xử lý trước khi chốt</span>${icon("arrow")}</button>`
          : "")
      : `<p class="muted">Chưa có tài liệu. Sau khi tìm hoặc nhập bài, bạn có thể theo dõi số bài đã có toàn văn tại đây.</p><button class="link" data-go="import">Nhập danh sách có sẵn ${icon("arrow")}</button>`;
    const steps = [
      ["Tìm và nhập tài liệu", "search"],
      ["Lọc tiêu đề, tóm tắt", "library"],
      ["Thu thập toàn văn", "download"],
      ["Duyệt toàn văn", "review"],
      ["Chốt bộ tài liệu", "review"],
      ["Xuất tài liệu", "export"],
    ];
    $("steps").innerHTML = steps
      .map(([title, key], i) => {
        const destination = i === 1 && g.todo ? "unscreened" : i === 4 && n ? "blocking" : key;
        return `<li class="${i === g.step ? "current" : i < g.step ? "done" : ""}"><button data-go="${destination}"><span>${i < g.step ? icon("check") : i + 1}</span>${title}${icon("right")}</button></li>`;
      })
      .join("");
  }
  function renderAll() {
    const s = state.summary;
    if (!s) return;
    renderHome();
    const prot = s.protocol || {};
    $("include-rules").value = (prot.inclusion_criteria || []).join("\n");
    $("exclude-rules").value = (prot.exclusion_criteria || []).join("\n");
    $("ai-settings").textContent = s.direct_ai
      ? "Đã bật kết nối trực tiếp với Codex. Bấm nút AI trong từng bước để bắt đầu."
      : "Mở lại MedLit.cmd để dùng kết nối trực tiếp.";
    $("ai-plan").textContent = s.direct_ai ? "AI đề xuất chiến lược" : "Chép yêu cầu lập chiến lược";
    $("ai-plan-note").hidden = !s.direct_ai;
    $("prot-question").value = prot.research_question || s.research_question || "";
    $("prot-framework").value = prot.framework_type || "CHARMS-PF";
    const q = prot.search_strategies || {};
    $("prot-pubmed-query").value = q.pubmed && q.pubmed !== q.paper_search_mcp ? q.pubmed : "";
    $("prot-mcp-query").value = q.paper_search_mcp || "";
    state.initialForm = JSON.stringify(protocolForm());
    refreshSearchControls();
    syncFilterPills();
    if ($("tab-library").classList.contains("active")) renderPaperTable();
    renderProvenanceAndPrisma();
    renderLockTab();
  }

  function hasWarning(p) {
    const badFlags = (p.integrity_flags || []).some((f) => f !== "CLEAN");
    const badVer = ["METADATA_DRIFT", "UNVERIFIED_GHOST", "PENDING_HUMAN_CONFIRMATION", "AMBIGUOUS"].includes(
      p.metadata_verification_status,
    );
    return badFlags || badVer;
  }

  function syncFilterPills() {
    let basic = false;
    document.querySelectorAll("#filter-pills .pill").forEach((el) => {
      const on = el.dataset.filter === state.filter;
      el.classList.toggle("active", on);
      el.setAttribute("aria-pressed", String(on));
      basic ||= on;
    });
    $("more-filter").value = basic ? "" : state.filter;
    $("more-filter").classList.toggle("chosen", !basic);
  }
  function changeFilter(key) {
    state.filter = key || "all";
    state.page = 0;
    syncFilterPills();
    renderPaperTable();
  }
  document
    .querySelectorAll("#filter-pills .pill")
    .forEach((b) => (b.onclick = () => changeFilter(b.dataset.filter)));
  $("more-filter").onchange = (e) => changeFilter(e.target.value);
  $("paper-search").oninput = (e) => {
    state.search = e.target.value.trim().toLowerCase();
    state.page = 0;
    renderPaperTable();
  };
  function turnPage(by) {
    state.page += by;
    renderPaperTable();
    $("filter-pills").scrollIntoView({ block: "start" });
  }
  $("prev-page").onclick = () => turnPage(-1);
  $("next-page").onclick = () => turnPage(1);
  function renderPaperTable() {
    const g = state.guide;
    const papers = (state.summary && state.summary.papers) || [];
    const prioRank = { P1: 0, P2: 1, P3: 2, P4: 3 };

    let filtered = papers.filter((p) => {
      const isExcl = p.screening_decision === "EXCLUDED";
      const isL4 = p.evidence_access_level === "L4_FULLTEXT_VALIDATED";
      switch (state.filter) {
        case "ai_recent":
          return state.lastResults?.has(p.paper_id);
        case "unscreened":
          return g.fresh(p);
        case "pending_ft":
          return g.pending(p);
        case "blocking":
          return g.blocking.has(p.paper_id);
        case "missing_all":
          return !isExcl && !isL4;
        case "p1_missing":
          return !isExcl && !isL4 && p.effective_priority === "P1";
        case "p2_missing":
          return !isExcl && !isL4 && p.effective_priority === "P2";
        case "l4_ready":
          return !isExcl && isL4;
        case "warnings":
          return hasWarning(p);
        case "audit_sample":
          return Boolean(p.is_exclusion_audit_sample);
        case "included_all":
          return !isExcl;
        case "excluded":
          return isExcl;
        default:
          return true;
      }
    });

    if (state.search) {
      const q = state.search;
      filtered = filtered.filter(
        (p) =>
          (p.title || "").toLowerCase().includes(q) ||
          (p.doi || "").toLowerCase().includes(q) ||
          (p.pmid || "").toLowerCase().includes(q) ||
          (p.journal || "").toLowerCase().includes(q) ||
          (p.authors || []).join(" ").toLowerCase().includes(q),
      );
    }

    filtered.sort((a, b) => {
      const aMiss = a.evidence_access_level !== "L4_FULLTEXT_VALIDATED" ? 0 : 1;
      const bMiss = b.evidence_access_level !== "L4_FULLTEXT_VALIDATED" ? 0 : 1;
      if (aMiss !== bMiss && state.filter === "included_all") return aMiss - bMiss;
      const pa = prioRank[a.effective_priority] ?? 9;
      const pb = prioRank[b.effective_priority] ?? 9;
      if (pa !== pb) return pa - pb;
      return (b.year || 0) - (a.year || 0);
    });

    const tbody = $("paper-list");
    const size = 12;
    const np = Math.max(1, Math.ceil(filtered.length / size));
    state.page = Math.min(np - 1, Math.max(0, state.page));
    $("result-count").textContent = `${filtered.length} bài`;
    $("pager").hidden = np === 1;
    $("page-count").textContent = `${state.page + 1} / ${np}`;
    $("prev-page").disabled = !state.page;
    $("next-page").disabled = state.page + 1 === np;
    const tips = {
      ai_recent:
        "Chỉ hiện các bài đã lưu trong lần chạy AI gần nhất trên trang này. Hãy kiểm tra lý do giữ hoặc loại từng bài.",
      blocking:
        "P1 là nhóm ưu tiên cao nhất. Hãy bổ sung toàn văn. Trong Chi tiết, bạn có thể chấp nhận giới hạn của bản tóm tắt hoặc điều chỉnh ưu tiên, loại bài nếu có căn cứ.",
      pending_ft: g.manual
        ? "Đối chiếu toàn văn rồi chọn Giữ bài hoặc Loại bài cho từng tài liệu."
        : "Các bài có toàn văn đang chờ sàng lọc.",
      l4_ready: "Toàn văn có thể ở dạng PDF hoặc XML. Các bài đã loại được lọc riêng.",
      unscreened: "Các bài chưa được sàng lọc qua tiêu đề và tóm tắt.",
    };
    $("filter-help").textContent = tips[state.filter] || "";
    if (!filtered.length) {
      tbody.innerHTML = `<div class="empty-list">${!papers.length ? 'Chưa có tài liệu. <button class="link" data-go="search">Tìm bài</button>' : state.search ? "Không tìm thấy bài phù hợp." : state.filter === "blocking" ? 'Đã xử lý hết bài P1. <button class="link" data-go="home">Xem bước tiếp theo</button>' : 'Không có bài nào trong nhóm này. <button class="link" data-go="home">Về tổng quan</button>'}</div>`;
      return;
    }
    tbody.innerHTML = filtered
      .slice(state.page * size, (state.page + 1) * size)
      .map((p) => {
        const pid = esc(p.paper_id);
        const full = p.evidence_access_level === "L4_FULLTEXT_VALIDATED";
        const excluded = p.screening_decision === "EXCLUDED";
        const manual =
          g.manual &&
          g.pending(p) &&
          (p.screening_stage === "FULLTEXT" ||
            (state.summary.manual_review_supported && p.screening_stage === "TITLE_ABSTRACT"));
        const local = (p.assets || [])
          .filter((a) => ["PRIMARY_FULLTEXT_PDF", "JATS_FULLTEXT_XML"].includes(a.asset_role))
          .map(
            (a) =>
              `<button class="link file-path" data-file="${esc(a.relative_path)}">Chép đường dẫn ${a.asset_role === "PRIMARY_FULLTEXT_PDF" ? "PDF" : "XML"}</button>`,
          )
          .join("");
        const resolved = p.p1_missing_resolution === "ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION";
        const flags = (p.integrity_flags || []).filter((f) => f !== "CLEAN");
        const links = [
          ["DOI", p.doi && "https://doi.org/" + encodeURI(p.doi)],
          ["PubMed", p.pubmed_url],
          ["PMC", p.pmc_url],
          ["Bản mở", p.open_access_url],
        ]
          .filter(([, u]) => /^https?:\/\//i.test(u))
          .map(
            ([name, u]) =>
              `<a class="link" href="${esc(u)}" target="_blank" rel="noopener noreferrer">${name} ↗</a>`,
          )
          .join(" ");
        const exclude = `<button class="btn sm act-toggle-excl" data-pid="${pid}" data-manual="${manual}" data-excl="${excluded ? "1" : "0"}">${excluded ? "Khôi phục" : "Loại bài"}</button>`;
        const upload = `<button class="btn sm act-upload-one" data-pid="${pid}">Thêm PDF</button>`;
        const badges = [p.has_primary_pdf && "PDF", p.has_jats_xml && "XML"].filter(Boolean).join(" + ");
        const descr = excluded
          ? "Đã loại"
          : full
            ? badges || "Có toàn văn"
            : resolved
              ? "Giữ tóm tắt"
              : "Thiếu toàn văn";
        return `<article class="paper" data-pid="${pid}">
        <div class="paper-row">
          <div>
            <div class="tags"><span class="badge ${esc(p.effective_priority)}">${esc(p.effective_priority)}</span><span class="badge ${excluded ? "" : full ? "l4" : "warn"}">${descr}</span>
            ${hasWarning(p) ? '<span class="badge miss">Cần kiểm tra</span>' : ""}${p.cohort_cluster_id ? '<span class="badge warn">Có thể trùng quần thể</span>' : ""}</div>
            <h3>${esc(cleanTitle(p.title) || "Chưa có tiêu đề")}</h3>
            <p class="muted">${esc([p.authors?.slice(0, 2).join(", "), p.journal, p.year].filter(Boolean).join(" · "))}</p>
            ${p.notes ? `<p class="note">${esc(p.notes)}</p>` : ""}
            <div class="row-actions">${links} ${local}</div>
            ${p.screening_reason ? `<p class="screen-reason"><strong>${p.screening_decision === "EXCLUDED" ? "Đã loại" : p.screening_decision === "PENDING" ? "Chờ duyệt" : "Giữ lại"}</strong> · ${esc(p.screening_reason)}</p>` : ""}
          </div>
          <div class="row-actions">
            ${manual ? `<button class="btn sm teal act-keep" data-pid="${pid}">Giữ bài</button>${exclude}` : excluded ? exclude : !full ? upload : ""}
            ${!full && !excluded ? `<button class="btn sm act-retry-dl" data-pid="${pid}">Tìm bản mở</button>` : ""}
          </div>
        </div>
        <details><summary>Chi tiết và thao tác</summary>
          <p class="muted">${pid} · DOI ${esc(p.doi || "—")} · PMID ${esc(p.pmid || "—")}</p>
          <p class="muted">${[p.priority_rationale, p.missing_reason, p.metadata_verification_status, ...flags, p.has_jats_xml && p.jats_table_status, p.cohort_cluster_id].filter(Boolean).map(esc).join(" · ")}</p>
          <div class="row-actions"><label>Ưu tiên <select class="inline-select act-priority" data-prior="${esc(p.effective_priority)}" data-pid="${pid}">
            ${["P1", "P2", "P3", "P4"].map((v) => `<option ${p.effective_priority === v ? "selected" : ""}>${v}</option>`).join("")}
          </select></label>
          ${full || excluded ? upload : ""}
          ${g.blocking.has(p.paper_id) ? `<button class="btn sm act-accept-abs" data-pid="${pid}">Chỉ dùng tóm tắt</button>` : ""}
          ${p.metadata_verification_status === "PENDING_HUMAN_CONFIRMATION" ? `<button class="btn sm teal act-sign-local" data-pid="${pid}" data-title="${esc(p.title)}">Ký xác minh</button>` : ""}
          <button class="btn sm act-note" data-pid="${pid}" data-note="${esc(p.notes || "")}">Ghi chú</button>
          ${!excluded && !manual ? exclude : ""}
          </div>
        </details>
      </article>`;
      })
      .join("");

    tbody.querySelectorAll(".file-path").forEach(
      (b) =>
        (b.onclick = async () => {
          const root = state.summary.workspace_path;
          const path = [root, b.dataset.file].join("/").replaceAll("/", root.includes("\\") ? "\\" : "/");
          try {
            await navigator.clipboard.writeText(path);
            toast("Đã chép đường dẫn. Dán vào thanh địa chỉ của trình quản lý tệp để mở.");
          } catch {
            prompt("Sao chép đường dẫn để mở tệp trên máy", path);
          }
        }),
    );
    tbody.querySelectorAll(".act-keep").forEach(
      (b) =>
        (b.onclick = async () => {
          try {
            await api(`/api/workspace/paper/${encodeURIComponent(b.dataset.pid)}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                workspace: state.currentPath,
                screening_decision: "INCLUDED",
                manual_fulltext: true,
              }),
            });
            await loadSummary();
            toast("Đã giữ bài.");
          } catch (err) {
            toast(err.message, true);
          }
        }),
    );

    // Bind inline row actions
    tbody.querySelectorAll(".act-priority").forEach((sel) => {
      sel.addEventListener("change", async () => {
        try {
          await api(`/api/workspace/paper/${sel.dataset.pid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              workspace: state.currentPath,
              priority: sel.value,
              ...(sel.value === "P1" &&
              sel.dataset.prior !== "P1" &&
              state.guide.missing &&
              state.summary.papers.some(
                (p) =>
                  p.paper_id === sel.dataset.pid &&
                  p.evidence_access_level !== "L4_FULLTEXT_VALIDATED" &&
                  p.screening_decision !== "EXCLUDED",
              )
                ? { p1_missing_resolution: "UNRESOLVED" }
                : {}),
            }),
          });
          toast(`Đã đổi mức ưu tiên sang ${sel.value}.`);
          await loadSummary();
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    tbody.querySelectorAll(".act-upload-one").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.pendingSinglePaperId = btn.dataset.pid;
        $("single-pdf-input").value = "";
        $("single-pdf-input").click();
      });
    });

    tbody.querySelectorAll(".act-retry-dl").forEach((btn) => {
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        btn.textContent = "Đang thử...";
        try {
          const res = await api(
            `/api/workspace/paper/${btn.dataset.pid}/retry-download?workspace=${encodeURIComponent(state.currentPath)}`,
            { method: "POST" },
          );
          toast(
            res.got_pdf || res.got_jats_xml
              ? "Đã tải được toàn văn L4!"
              : "Chưa có bản Open Access hợp pháp mới.",
          );
          await loadSummary();
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    tbody.querySelectorAll(".act-accept-abs").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (
          !confirm(
            "Giữ bài P1 này chỉ với tóm tắt? Giới hạn này sẽ được ghi trong bộ tài liệu và bài sẽ không được đánh giá nguy cơ sai lệch.",
          )
        )
          return;
        try {
          await api(`/api/workspace/paper/${btn.dataset.pid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              workspace: state.currentPath,
              p1_missing_resolution: "ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION",
            }),
          });
          toast("Đã lưu quyết định chỉ dùng tóm tắt.");
          await loadSummary();
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    tbody.querySelectorAll(".act-toggle-excl").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const isCurrentlyExcl = btn.dataset.excl === "1";
        if (
          !isCurrentlyExcl &&
          !confirm("Loại bài này khỏi danh sách? Bạn có thể khôi phục trong bộ lọc Bài đã loại.")
        )
          return;
        try {
          await api(`/api/workspace/paper/${btn.dataset.pid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              workspace: state.currentPath,
              screening_decision: isCurrentlyExcl ? "INCLUDED" : "EXCLUDED",
              manual_fulltext: btn.dataset.manual === "true",
              exclusion_reason_code: isCurrentlyExcl ? null : "OTHER",
            }),
          });
          toast(isCurrentlyExcl ? "Đã khôi phục bài vào danh sách giữ lại." : "Đã loại bài khỏi danh sách.");
          await loadSummary();
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    tbody.querySelectorAll(".act-note").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const nextNote = prompt("Nhập ghi chú của bạn cho tài liệu này:", btn.dataset.note || "");
        if (nextNote === null) return;
        try {
          await api(`/api/workspace/paper/${btn.dataset.pid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ workspace: state.currentPath, notes: nextNote }),
          });
          toast("Đã lưu ghi chú.");
          await loadSummary();
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    tbody.querySelectorAll(".act-sign-local").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("sign-local-paper-id").value = btn.dataset.pid;
        $("sign-local-paper-title").textContent = btn.dataset.title;
        $("sign-local-passphrase").value = "";
        $("modal-sign-local").classList.add("open");
      });
    });
  }

  function renderProvenanceAndPrisma() {
    const s = state.summary;
    const prov = s.provider_provenance || {};
    $("prov-tbody").innerHTML =
      Object.entries(prov)
        .map(
          ([k, v]) =>
            `<tr><td><strong>${esc(k)}</strong></td><td>${v.unique_papers_found}</td><td>${v.exclusive_papers}</td><td>${v.exclusive_p1}</td><td>${v.fulltext_l4_available}</td><td>${v.unverified_or_drift}</td></tr>`,
        )
        .join("") || '<tr><td colspan="6" class="muted">Chưa có dữ liệu nguồn.</td></tr>';

    const pr = s.prisma_counts;
    $("prisma-summary-box").innerHTML = `
      <strong>Số đếm PRISMA 2020 hiện tại</strong>
      <ul style="margin:8px 0 0; padding-left:18px; font-size:13px;">
        <li>Bản ghi phát hiện ban đầu: <strong>${pr.records_identified}</strong> (loại trùng: <strong>${pr.duplicates_removed}</strong>)</li>
        <li>Sàng lọc Tiêu đề/Tóm tắt: <strong>${pr.records_screened_title_abstract}</strong> (loại: <strong>${pr.records_excluded_title_abstract}</strong> · mẫu kiểm toán 10%: <strong>${pr.exclusion_audit_sample_count}</strong>)</li>
        <li>Tìm toàn văn: <strong>${pr.reports_sought_for_retrieval}</strong> · Chưa lấy được: <strong>${pr.reports_not_retrieved}</strong> · Chờ sàng lọc toàn văn L4: <strong>${pr.reports_awaiting_fulltext_screening}</strong></li>
        <li>Đánh giá toàn văn: <strong>${pr.reports_assessed_fulltext}</strong> (loại toàn văn: <strong>${pr.reports_excluded_fulltext}</strong>)</li>
      </ul>`;
  }

  function renderLockTab() {
    const s = state.summary;

    const g = state.guide;
    let explanation = "Mở Tổng quan để xem bước tiếp theo của chuyên đề.";
    let heading = "Duyệt toàn văn";
    let nav = actions("Xem bước tiếp theo", "home");
    $("btn-consent-run").hidden = !s.direct_ai || !g.permitted;
    if (g.canChoose) {
      heading = `Bạn muốn duyệt ${g.waiting} bài toàn văn bằng cách nào?`;
      explanation = s.direct_ai
        ? `Bấm cho phép và chạy để gửi nội dung tối đa ${g.permitted} bài đủ quyền chia sẻ cho Codex. MedLit lưu kết quả theo lô. Bạn có thể dừng hoặc tự duyệt.`
        : "Bạn có thể tự duyệt hoặc cấp quyền. Mở lại MedLit.cmd để chạy AI trực tiếp.";
      nav = `<button class="link" data-go="pending_ft">Xem ${g.waiting} bài trước khi chọn ${icon("arrow")}</button>`;
    } else if (g.waiting && (g.manual || s.ai_fulltext_screening_consent === true || g.go === "pending_ft")) {
      heading = g.title;
      explanation = g.description;
      nav = actions(g.label, g.go, g.link, g.other);
    } else if (g.canSign || (g.blocking.size && g.step === 4)) {
      heading = "Xem lại danh sách đã chọn";
      explanation = "Kiểm tra các bài được giữ lại và các cảnh báo trước khi ký.";
      nav = actions("Xem bài chưa loại", "included_all", "Xem cảnh báo", "warnings");
    }
    $("review-heading").textContent = heading;
    $("consent-status-box").textContent = explanation;
    $("consent-choices").hidden = !g.canChoose;
    $("review-actions").innerHTML = nav;
    for (const id of ["btn-consent-yes", "btn-consent-no"]) $(id).disabled = !g.canChoose;

    // Ed25519 Key Info
    const k = s.key_info || {};
    if (k.configured) {
      $("key-info-panel").innerHTML = `
        <div class="callout success"><strong>✅ Đã có khóa ký trên máy</strong></div>
        <div class="field">
          <label>Mã định danh khóa công khai (key_fingerprint — hãy lưu ra điện thoại/sổ tay ngoài máy)</label>
          <div class="fp-box">${esc(k.fingerprint_display)}</div>
        </div>
        <button type="button" class="btn sm" id="btn-copy-fp">📋 Sao chép Fingerprint</button>`;
      $("btn-copy-fp").addEventListener("click", () => {
        navigator.clipboard.writeText(k.fingerprint);
        toast("Đã sao chép key_fingerprint!");
      });
    } else {
      $("key-info-panel").innerHTML = `
        <div class="callout warn">Bạn chưa tạo khóa ký.</div>
        <div class="field">
          <label>Đặt Mật khẩu dài (tối thiểu 12 ký tự, không lưu trên đĩa)</label>
          <input id="keygen-pass1" type="password" placeholder="Ít nhất 12 ký tự">
        </div>
        <div class="field">
          <label>Nhập lại Mật khẩu</label>
          <input id="keygen-pass2" type="password">
        </div>
        <button type="button" class="btn teal" id="btn-run-keygen">Tạo khóa ký</button>`;
      $("btn-run-keygen").addEventListener("click", async () => {
        const p1 = $("keygen-pass1").value;
        const p2 = $("keygen-pass2").value;
        if (p1 !== p2) {
          toast("Hai lần nhập passphrase không khớp.", true);
          return;
        }
        if (p1.length < 12) {
          toast("Mật khẩu phải dài tối thiểu 12 ký tự.", true);
          return;
        }
        try {
          const res = await api("/api/security/keygen", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ passphrase: p1 }),
          });
          toast("Đã tạo khóa Ed25519! Hãy lưu key_fingerprint ra ngoài máy.");
          await loadSummary();
        } catch (err) {
          toast(err.message, true);
        }
      });
    }

    const prev = s.corpus_preview;
    const n = g.blocking.size;
    const rBox = $("lock-readiness-box");
    if (n) {
      rBox.innerHTML = `<p>Còn <strong>${n} bài ưu tiên cao (P1)</strong> cần xử lý trước khi chốt. Bạn vẫn có thể duyệt những bài đã có toàn văn.</p>
        <button class="btn" data-go="blocking">Xử lý ${n} bài P1 ${icon("arrow")}</button>`;
    } else if (!g.canSign) {
      rBox.innerHTML =
        '<p class="muted">Bạn có thể ký sau khi sàng lọc xong và có tài liệu đủ điều kiện.</p>';
    } else {
      rBox.innerHTML = `<p>${prev.selected_total} bài được chọn, trong đó ${prev.selected_fulltext_l4} bài có toàn văn và ${prev.selected_abstract_only_p1} bài chỉ dùng tóm tắt. Có ${prev.warning_count} cảnh báo.</p>
      <button class="btn" data-go="sign">${k.configured ? "Xem quyền và ký" : "Thiết lập chữ ký"}</button>`;
    }
    $("btn-lock-corpus").disabled = !g.canSign || !k.configured || !$("chk-approve-corpus").checked;
    $("chk-approve-corpus").onchange = () => {
      $("btn-lock-corpus").disabled = !g.canSign || !k.configured || !$("chk-approve-corpus").checked;
    };

    // Corpus Versions history
    const cvs = s.corpus_versions || [];
    $("corpus-versions-tbody").innerHTML =
      cvs
        .map(
          (v) => `<tr>
            <td><strong>v${v.manifest_version}</strong></td>
            <td><span class="badge l4">${esc(v.status)}</span></td>
            <td><span class="badge ok">${esc(v.signature_status)}</span></td>
            <td>${v.item_count} bài (${v.missing_count} thiếu)</td>
            <td><small>Duyệt: ${v.consents.approve_corpus_selection ? "✅" : "❌"} · AI: ${v.consents.allow_ai_deep_analysis ? "✅" : "❌"} · NLM: ${v.consents.allow_notebooklm_upload ? "✅" : "❌"}</small></td>
            <td><code>${esc((v.key_fingerprint || "").slice(0, 16))}…</code></td>
            <td><small>${esc(v.created_at)}</small></td>
          </tr>`,
        )
        .join("") || '<tr><td colspan="7" class="muted">Chưa có phiên bản Corpus nào được ký khóa.</td></tr>';
  }

  // ------------------------------------------------------------
  // Upload PDFs & Staged Confirmation Modal
  // ------------------------------------------------------------

  async function uploadPdfFiles(fileList, targetPaperId = "") {
    if (!fileList || !fileList.length) return;
    const fd = new FormData();
    fd.append("workspace", state.currentPath);
    fd.append("target_paper_id", targetPaperId);
    let pdfCount = 0;
    for (const f of fileList) {
      if (f.name.toLowerCase().endsWith(".pdf")) {
        fd.append("files", f);
        pdfCount++;
      }
    }
    if (!pdfCount) {
      toast("Không tìm thấy tệp .pdf nào trong lựa chọn.", true);
      return;
    }
    toast(`Đang kiểm định và khớp ${pdfCount} tệp PDF...`);
    try {
      const res = await api("/api/workspace/upload-pdfs", { method: "POST", body: fd });
      const msg = `Đã tự động ghép ${res.attached.length} PDF · Cần xác nhận: ${res.needs_confirmation.length} · Từ chối: ${res.rejected.length}`;
      toast(msg, res.rejected.length > 0 && res.attached.length === 0);
      await loadSummary();
      if (res.needs_confirmation.length > 0) {
        state.stagedQueue = res.needs_confirmation;
        openStagedModal();
      }
    } catch (err) {
      toast(err.message, true);
    }
  }

  function openStagedModal() {
    const papers = (state.summary && state.summary.papers) || [];
    const listEl = $("staged-list");
    listEl.innerHTML = state.stagedQueue
      .map((item, idx) => {
        const opts = [
          ...(item.suggested_candidates || []).map(
            (c) =>
              `<option value="${esc(c.paper_id)}">[Gợi ý ${Math.round((c.confidence || 0) * 100)}%] (${esc(c.priority)}) ${esc(c.title.slice(0, 85))}</option>`,
          ),
          ...papers
            .filter((p) => !(item.suggested_candidates || []).some((c) => c.paper_id === p.paper_id))
            .slice(0, 120)
            .map(
              (p) =>
                `<option value="${esc(p.paper_id)}">(${esc(p.effective_priority)}) ${esc(p.title.slice(0, 85))}</option>`,
            ),
        ].join("");
        return `<div class="callout warn" id="stg-card-${idx}">
          <div><strong>📄 ${esc(item.file)}</strong> (${item.page_count} trang · DOI đọc được: <code>${esc(item.extracted_doi || "không rõ")}</code>)</div>
          <div style="font-size:12px; margin:4px 0;"><strong>Lý do cảnh báo:</strong> ${esc(item.reason)}</div>
          <div style="font-size:11.5px; color:#475569; background:#fff; padding:6px 8px; border-radius:4px; margin:6px 0;">${esc(item.snippet || "(Không có lớp chữ trang đầu)")}</div>
          <div class="field" style="margin-top:8px;">
            <label>Chọn bài báo tương ứng để ghép:</label>
            <select id="stg-sel-${idx}">${opts}</select>
          </div>
          <div class="row-actions">
            <button class="btn sm teal stg-act" data-idx="${idx}" data-act="attach_primary">Gắn làm Toàn văn chính</button>
            <button class="btn sm stg-act" data-idx="${idx}" data-act="attach_supplement">Gắn làm Phụ lục (Supplement)</button>
            <button class="btn sm danger stg-act" data-idx="${idx}" data-act="discard">Hủy bỏ tệp này</button>
          </div>
        </div>`;
      })
      .join("");

    listEl.querySelectorAll(".stg-act").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const idx = Number(btn.dataset.idx);
        const item = state.stagedQueue[idx];
        const paperId = $(`stg-sel-${idx}`).value;
        try {
          await api("/api/workspace/confirm-staged-pdf", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              workspace: state.currentPath,
              staged_id: item.staged_id,
              action: btn.dataset.act,
              paper_id: paperId,
            }),
          });
          $(`stg-card-${idx}`).remove();
          toast("Đã xử lý tệp " + item.file);
          await loadSummary();
          if (!listEl.children.length) $("modal-staged").classList.remove("open");
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    $("modal-staged").classList.add("open");
  }

  // ------------------------------------------------------------
  // Background Job Polling
  // ------------------------------------------------------------

  function protocolForm() {
    const keywords = $("prot-mcp-query").value.trim();
    return {
      research_question: $("prot-question").value.trim(),
      inclusion_criteria: lines("include-rules"),
      exclusion_criteria: lines("exclude-rules"),
      framework_type: $("prot-framework").value,
      search_strategies: {
        ...state.summary?.protocol?.search_strategies,
        pubmed: $("prot-pubmed-query").value.trim() || keywords,
        paper_search_mcp: keywords,
      },
    };
  }
  function refreshSearchControls() {
    const g = state.guide,
      s = state.summary;
    const busy = Boolean(state.job || state.starting);
    $("btn-run-search").disabled = busy || !g.canFind;
    $("btn-save-protocol").disabled = busy || !g.canSave;
    $("btn-pick-report").disabled = busy || !g.canFind;
    $("btn-run-download").disabled = busy || !g.canDownload;
    $("ai-plan").disabled = busy;
    $("workspace-select").disabled = busy;
    $("btn-new-ws-jump").disabled = busy;
    $("search-hint").textContent = !g.canFind
      ? "Hãy hoàn tất bước hiện tại ở Tổng quan trước khi tìm thêm bài."
      : !s.protocol
        ? "Khi tìm hoặc nhập tệp, MedLit sẽ lưu câu hỏi và chiến lược này."
        : !g.canSave
          ? "Bạn có thể tìm thêm theo chiến lược đã lưu."
          : s.papers.length
            ? "Thay đổi chiến lược sẽ đưa các bài về danh sách cần lọc lại."
            : "Câu hỏi đã được lưu.";
    if ($("prot-pubmed-query").value)
      $("search-hint").textContent += " PubMed dùng câu tìm kiếm riêng trong mục nâng cao.";
    $("download-hint").textContent = g.canDownload
      ? "Tìm trên Zotero và các nguồn mở, tối đa 140 bài mỗi lượt."
      : g.waiting
        ? "Hãy duyệt các bài có sẵn trong mục Duyệt bài."
        : !g.missing && s.papers.length
          ? "Không còn bài nào cần tải."
          : "Hoàn tất lọc tiêu đề và tóm tắt trước khi tải toàn văn.";
    $("workspace-body").classList.toggle("running", busy);
    if (busy) {
      $("next-title").textContent = "MedLit đang xử lý";
      $("next-description").textContent = "Bạn có thể theo dõi tiến độ ở phía trên. Kết quả sẽ tự cập nhật.";
      $("next-actions").innerHTML = "";
    }
  }
  async function ensureProtocol() {
    const s = state.summary;
    if (s.protocol && JSON.stringify(protocolForm()) === state.initialForm) return true;
    if (!state.guide.canSave)
      throw Error("Giai đoạn hiện tại chưa cho phép thay đổi chiến lược. Hãy dùng lại nội dung đã lưu.");
    const proto = protocolForm();
    if (proto.research_question.length < 3) throw Error("Hãy nhập câu hỏi nghiên cứu đầy đủ.");
    if (
      s.protocol &&
      s.papers.length &&
      !confirm("Lưu chiến lược mới sẽ đưa các bài đã lọc về trạng thái chờ lọc lại. Bạn muốn tiếp tục?")
    )
      return false;
    await api("/api/workspace/protocol", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workspace: state.currentPath, protocol: { ...s.protocol, ...proto } }),
    });
    await loadSummary();
    if (!state.summary) throw Error("Hãy cập nhật chuyên đề trước khi tiếp tục.");
    return true;
  }
  async function runTask(task) {
    if (state.job || state.starting) return;
    state.starting = true;
    refreshSearchControls();
    try {
      await task();
    } catch (err) {
      toast(err.message, true);
    } finally {
      state.starting = false;
      if (state.summary) {
        renderHome();
        refreshSearchControls();
      }
    }
  }
  $("btn-save-protocol").onclick = () =>
    runTask(async () => {
      if (await ensureProtocol()) toast("Đã lưu câu hỏi và chiến lược.");
    });
  $("btn-run-search").onclick = () =>
    runTask(async () => {
      const queries = protocolForm().search_strategies;
      if (!queries.pubmed && !queries.paper_search_mcp) {
        $("prot-mcp-query").focus();
        throw Error("Nhập từ khóa tìm kiếm hoặc câu tìm kiếm riêng cho PubMed.");
      }
      if (!(await ensureProtocol())) return;
      const res = await api("/api/workspace/search-job", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workspace: state.currentPath,
          pubmed_query: queries.pubmed,
          mcp_query: queries.paper_search_mcp,
          verify_metadata: true,
        }),
      });
      pollJob(res.job_id);
    });
  $("btn-run-download").onclick = () =>
    runTask(async () => {
      const res = await api("/api/workspace/download-job", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workspace: state.currentPath, max_papers: 140 }),
      });
      pollJob(res.job_id);
    });
  function pollJob(id) {
    state.job = id;
    sessionStorage.setItem("medlit.job." + state.currentPath, id);
    $("job-banner").classList.add("show");
    $("job-message").textContent = "Đang cập nhật…";
    $("job-status-badge").textContent = "Đang chạy";
    switchTab("tab-home");
    refreshSearchControls();
    async function check() {
      if (state.job !== id) return;
      try {
        const j = await api(`/api/jobs/${encodeURIComponent(id)}`);
        $("job-message").textContent = j.message;
        if (!["completed", "failed"].includes(j.status)) {
          state.activeJobTimer = setTimeout(check, 2000);
          return;
        }
        toast(j.message, j.status === "failed");
      } catch (err) {
        toast("Không theo dõi được tác vụ. " + err.message, true);
      }
      sessionStorage.removeItem("medlit.job." + state.currentPath);
      state.job = "";
      $("job-banner").classList.remove("show");
      await loadSummary();
    }
    state.activeJobTimer = setTimeout(check, 1000);
  }

  $("workspace-select").onchange = (e) => {
    state.currentPath = e.target.value;
    loadSummary();
  };
  $("btn-refresh").onclick = () => loadWorkspaces();
  $("btn-new-ws-jump").onclick = () => {
    $("create-error").textContent = "";
    $("new-dialog").showModal();
    $("new-title").focus();
  };
  $("new-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const title = $("new-title").value.trim();
    const slug = $("new-slug")
      .value.trim()
      .toLowerCase()
      .replace(/[^a-z0-9-]+/g, "-")
      .replace(/^-+|-+$/g, "");
    const question = $("new-question").value.trim() || title;
    const alert = $("create-error");
    if (title.length < 3 || question.length < 3) return (alert.textContent = "Hãy nhập ít nhất 3 ký tự.");
    if (slug.length < 2 || state.workspaces.some((w) => w.slug === slug)) {
      $("new-more").open = true;
      $("new-slug").focus();
      return (alert.textContent =
        slug.length < 2
          ? "Nhập tên thư mục bằng chữ không dấu và số."
          : "Chuyên đề này đã có. Hãy đổi tên thư mục để tạo bản riêng.");
    }
    $("btn-create-ws").disabled = true;
    try {
      const res = await api("/api/workspaces/create", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slug, title, research_question: question }),
      });
      $("new-dialog").close();
      $("new-form").reset();
      $("new-more").open = false;
      delete $("new-slug").dataset.edited;
      await loadWorkspaces(res.path);
      if (state.summary) switchTab("tab-search", "prot-mcp-query");
    } catch (err) {
      alert.textContent = err.message;
    } finally {
      $("btn-create-ws").disabled = false;
    }
  };
  $("btn-copy-chatgpt").onclick = () => copyText(state.summary.prompt_pack.chatgpt_deep_research_prompt);
  $("btn-copy-gemini").onclick = () => copyText(state.summary.prompt_pack.gemini_deep_research_prompt);

  $("new-title").addEventListener("input", () => {
    if ($("new-slug").dataset.edited) return;
    const slug = $("new-title")
      .value.normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .replace(/đ/gi, "d")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "")
      .slice(0, 48);
    $("new-slug").value = slug;
  });
  $("new-slug").addEventListener("input", () => {
    $("new-slug").dataset.edited = "1";
  });

  async function importReportFile(file) {
    if (!file || !state.guide.canFind || state.job || state.starting) return;
    return runTask(async () => {
      if (!(await ensureProtocol())) return;
      const fd = new FormData();
      fd.append("workspace", state.currentPath);
      fd.append("source_tool", $("report-source-tool").value);
      fd.append("file", file);
      try {
        const res = await api("/api/workspace/import-source-file", { method: "POST", body: fd });
        toast(
          `Đã nhập ${res.filename}: thêm ${res.merge_stats.inserted} bài mới, gộp ${res.merge_stats.merged_duplicates} bản trùng.`,
        );
        await loadSummary();
        switchTab("tab-home");
      } catch (err) {
        toast(err.message, true);
      }
    });
  }
  $("btn-pick-report").addEventListener("click", () => $("report-file-input").click());
  $("report-file-input").addEventListener("change", (e) => {
    if (e.target.files[0]) importReportFile(e.target.files[0]);
    e.target.value = "";
  });
  ["dragover", "dragleave", "drop"].forEach((ev) => {
    $("report-dropzone").addEventListener(ev, (e) => {
      e.preventDefault();
      $("report-dropzone").classList.toggle("dragover", ev === "dragover");
      if (ev === "drop" && e.dataTransfer.files[0]) importReportFile(e.dataTransfer.files[0]);
    });
  });

  // PDF Dropzone + Pickers
  $("btn-pick-pdfs").addEventListener("click", () => {
    $("pdf-multi-input").value = "";
    $("pdf-multi-input").click();
  });
  $("pdf-multi-input").addEventListener("change", (e) => uploadPdfFiles(e.target.files));
  $("btn-pick-pdf-folder").addEventListener("click", () => {
    $("pdf-folder-input").value = "";
    $("pdf-folder-input").click();
  });
  $("pdf-folder-input").addEventListener("change", (e) => uploadPdfFiles(e.target.files));
  $("single-pdf-input").addEventListener("change", (e) => {
    if (e.target.files.length) uploadPdfFiles(e.target.files, state.pendingSinglePaperId);
  });
  ["dragover", "dragleave", "drop"].forEach((ev) => {
    $("pdf-dropzone").addEventListener(ev, (e) => {
      e.preventDefault();
      $("pdf-dropzone").classList.toggle("dragover", ev === "dragover");
      if (ev === "drop" && e.dataTransfer.files.length) uploadPdfFiles(e.dataTransfer.files);
    });
  });

  // Modals
  $("btn-close-staged").addEventListener("click", () => $("modal-staged").classList.remove("open"));
  $("btn-open-local-modal").addEventListener("click", () => $("modal-local").classList.add("open"));
  $("btn-close-local").addEventListener("click", () => $("modal-local").classList.remove("open"));
  $("btn-close-sign-local").addEventListener("click", () => $("modal-sign-local").classList.remove("open"));

  $("btn-submit-local").addEventListener("click", async () => {
    const f = $("loc-file").files[0];
    const t = $("loc-title").value.trim();
    if (!t || !f) {
      toast("Bắt buộc nhập tiêu đề và chọn tệp nguồn gốc.", true);
      return;
    }
    const fd = new FormData();
    fd.append("workspace", state.currentPath);
    fd.append("title", t);
    fd.append("authors", $("loc-authors").value.trim());
    fd.append("year", $("loc-year").value.trim());
    fd.append("journal", $("loc-journal").value.trim());
    fd.append("priority", $("loc-priority").value);
    fd.append("notes", $("loc-notes").value.trim());
    fd.append("file", f);
    try {
      await api("/api/workspace/add-local-paper", { method: "POST", body: fd });
      toast("Đã lưu tài liệu. Vui lòng kiểm tra và ký xác nhận.");
      $("modal-local").classList.remove("open");
      $("loc-title").value = "";
      $("loc-file").value = "";
      await loadSummary();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-confirm-sign-local").addEventListener("click", async () => {
    try {
      await api("/api/workspace/sign-local-paper", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workspace: state.currentPath,
          paper_id: $("sign-local-paper-id").value,
          passphrase: $("sign-local-passphrase").value,
          verifier_note: $("sign-local-note").value.trim(),
        }),
      });
      toast("Đã ký Ed25519 xác minh MANUALLY_VERIFIED_LOCAL!");
      $("modal-sign-local").classList.remove("open");
      await loadSummary();
    } catch (err) {
      toast(err.message, true);
    }
  });

  // Consent & Lock Corpus

  async function setConsent(allow, run = false) {
    if (!state.guide.canChoose || state.savingConsent || state.job || state.starting) return;
    const path = state.currentPath;
    const current = state.summary;
    let saved = false;
    state.savingConsent = true;
    $("btn-consent-yes").disabled = $("btn-consent-no").disabled = true;
    $("workspace-select").disabled = true;
    try {
      const confirmation = await api("/api/workspace/consent-fulltext", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workspace: path,
          allow_ai_read_fulltext: allow,
          revision_id: current.revision_id,
          workspace_uuid: current.workspace_uuid,
        }),
      });
      await loadSummary();
      saved =
        state.summary?.workspace_uuid === current.workspace_uuid &&
        confirmation.revision_id === state.summary?.revision_id;
      if (!run)
        toast(allow ? "Đã cấp quyền. Bạn có thể bắt đầu sàng lọc khi sẵn sàng." : "Bạn đã chọn tự duyệt.");
      else if (!saved) toast("Dữ liệu đã thay đổi. Hãy kiểm tra lại trước khi chạy.", true);
    } catch (err) {
      toast(err.message, true);
      await loadSummary();
    } finally {
      state.savingConsent = false;
      $("workspace-select").disabled = !!state.job;
    }
    if (allow && run && saved && state.guide.go === "fulltext") startAI("fulltext");
  }

  $("btn-consent-yes").addEventListener("click", () => setConsent(true));
  $("btn-consent-no").addEventListener("click", () => setConsent(false));

  $("btn-lock-corpus").addEventListener("click", async () => {
    const prev = state.summary?.corpus_preview;
    if (!prev || !state.guide.canSign || !$("chk-approve-corpus").checked) return;
    try {
      const res = await api("/api/workspace/lock-corpus", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workspace: state.currentPath,
          corpus_preview_hash: prev.corpus_preview_hash,
          approve_corpus_selection: $("chk-approve-corpus").checked,
          allow_ai_deep_analysis: $("chk-allow-ai").checked,
          allow_notebooklm_upload: $("chk-allow-nlm").checked,
          passphrase: $("lock-passphrase").value,
        }),
      });
      $("lock-passphrase").value = "";
      toast(`Đã ký Ed25519 và khóa thành công CorpusManifest v${res.manifest.manifest_version}!`);
      await loadSummary();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("btn-verify-sigs").addEventListener("click", async () => {
    try {
      const res = await api("/api/workspace/verify-signatures", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workspace: state.currentPath,
          expected_fingerprint: $("verify-expected-fp").value.trim(),
        }),
      });
      const box = $("verify-sigs-result");
      box.style.display = "block";
      box.className =
        "callout " +
        (res.all_signatures_cryptographically_valid
          ? res.expected_fingerprint_supplied
            ? res.all_fingerprints_match_expected
              ? "success"
              : "danger"
            : "warn"
          : "danger");
      box.innerHTML =
        `<strong>Đã kiểm định ${res.manifest_files_checked} tệp chữ ký:</strong><ul style="margin:6px 0 0;">` +
        res.results
          .map(
            (r) =>
              `<li><code>${esc(r.file)}</code> — <strong>${esc(r.status)}</strong>: ${esc(r.reason)}</li>`,
          )
          .join("") +
        "</ul>";
    } catch (err) {
      toast(err.message, true);
    }
  });

  // Exports & Gold Recall
  function downloadExport(fmt) {
    window.location.href = `/api/workspace/export/${fmt}?workspace=${encodeURIComponent(state.currentPath)}`;
  }
  document.querySelectorAll("[data-export]").forEach((b) => {
    b.addEventListener("click", () => downloadExport(b.dataset.export));
  });
  $("btn-quick-xlsx").addEventListener("click", () => downloadExport("xlsx"));

  $("btn-run-recall").addEventListener("click", async () => {
    const f = $("gold-file-input").files[0];
    if (!f) {
      toast("Chọn tệp danh sách chuẩn bên ngoài trước.", true);
      return;
    }
    const fd = new FormData();
    fd.append("workspace", state.currentPath);
    fd.append("file", f);
    try {
      const res = await api("/api/workspace/evaluate-recall", { method: "POST", body: fd });
      const m = res.recall_evaluation;
      const box = $("recall-result-box");
      box.style.display = "block";
      box.className = "callout " + (m.meets_95_percent_threshold ? "success" : "warn");
      box.innerHTML = `
        <strong>Kết quả Đối chiếu Độc lập (${m.total_gold_studies} nghiên cứu chuẩn):</strong><br>
        • Post-Search Recall: <strong>${(m.post_search_recall * 100).toFixed(1)}%</strong> (${m.found_in_search_count}/${m.total_gold_studies})<br>
        • Post-Screening Recall: <strong>${(m.post_screening_recall * 100).toFixed(1)}%</strong> (${m.retained_after_screening_count}/${m.total_gold_studies}) — Ngưỡng ≥ 95%: <strong>${m.meets_95_percent_threshold ? "ĐẠT" : "CHƯA ĐẠT"}</strong><br>
        • Bỏ sót ở tìm kiếm: ${m.missed_in_search_count} · Bị loại nhầm ở sàng lọc: ${m.falsely_excluded_count}`;
    } catch (err) {
      toast(err.message, true);
    }
  });

  // Settings & Doctor
  async function loadSettings() {
    try {
      const cfg = await api("/api/settings");
      $("cfg-unpaywall").value = cfg.unpaywall_email || "";
      $("cfg-zotero").value = cfg.zotero_data_dir || "";
    } catch {}
  }

  $("btn-save-settings").addEventListener("click", async () => {
    try {
      const res = await api("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          unpaywall_email: $("cfg-unpaywall").value.trim(),
          openalex_api_key: $("cfg-openalex").value.trim(),
          ncbi_api_key: $("cfg-ncbi").value.trim(),
          semantic_scholar_api_key: $("cfg-s2").value.trim(),
          zotero_data_dir: $("cfg-zotero").value.trim(),
        }),
      });
      $("cfg-openalex").value = "";
      $("cfg-ncbi").value = "";
      $("cfg-s2").value = "";
      toast("Đã lưu cấu hình cá nhân ngoài repo!");
      renderDoctor(res.doctor);
    } catch (err) {
      toast(err.message, true);
    }
  });

  function renderDoctor(d) {
    const el = $("doctor-output");
    el.style.display = "block";
    el.innerHTML = `
      <strong>Chẩn đoán Hệ thống MedLit</strong><br>
      • Cầu dao khóa cứng Sci-Hub: <strong>${d.scihub_kill_switch_active ? "✅ ĐANG KHÓA" : "❌ LỖI"}</strong><br>
      • Zotero cục bộ (chỉ đọc bản sao): <strong>${d.zotero_local_library_detected ? "✅ Đã phát hiện" : "Chưa thấy"}</strong><br>
      • Unpaywall Email: <strong>${d.unpaywall_email_configured ? "✅ Đã cấu hình" : "⚠️ Chưa cấu hình"}</strong> ·
        OpenAlex Key: <strong>${d.openalex_api_key_configured ? "✅" : "⚠️ Chưa có"}</strong> ·
        Semantic Scholar Key: <strong>${d.semantic_scholar_api_key_configured ? "✅" : "⚠️ Chưa có"}</strong><br>
      • Global Skill nhận diện: <strong>${d.all_installed_targets_discoverable ? "✅ Sẵn sàng (Antigravity, Codex, Claude Code)" : "Cần cài lại"}</strong>`;
  }

  $("btn-check-doctor").addEventListener("click", async () => {
    const cfg = await api("/api/settings");
    renderDoctor(cfg.doctor);
  });

  // Boot
  // Check for new decisions when the researcher comes back from the AI chat.
  // Never replace an open form, a local edit or an in-progress signature.
  window.addEventListener("focus", () => {
    if (
      !state.summary ||
      state.job ||
      state.starting ||
      state.savingConsent ||
      !["abstract", "fulltext"].includes(state.guide.go) ||
      !$("tab-home").classList.contains("active") ||
      document.querySelector("dialog[open],.modal-backdrop.open") ||
      JSON.stringify(protocolForm()) !== state.initialForm ||
      $("lock-passphrase").value ||
      $("keygen-pass1")?.value ||
      $("keygen-pass2")?.value ||
      $("btn-refresh").classList.contains("busy")
    )
      return;
    loadSummary();
  });
  loadSettings();
  loadWorkspaces().then(() => {
    const id = sessionStorage.getItem("medlit.job." + state.currentPath);
    if (id && state.summary && !state.job) pollJob(id);
  });
})();
