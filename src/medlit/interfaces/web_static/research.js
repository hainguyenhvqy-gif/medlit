(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c]);
  const params = new URLSearchParams(location.search);
  const full = p => p.evidence_access_level === "L4_FULLTEXT_VALIDATED";
  const paperTitle = value => esc(String(value || "")
    .replace(/(?:&lt;|<)\/?(?:sup|sub|b|i|em|strong)(?:&gt;|>)/gi, "")
    .replace(/&amp;/g, "&").replace(/&nbsp;/g, " "));
  const date = t => new Date(t).toLocaleString("vi-VN");
  const tok = window.__MEDLIT_TOKEN__;
  let projectsRoot = "";
  let ws, path = "", busy = false, active = "", version = "", request = 0;
  const draftKey = "medlit.query";
  const heading = $("stage");
  const content = $("content");
  const alert = msg => {
    $("message").textContent = msg;
    $("message").hidden = !msg;
    if(msg) $("message").scrollIntoView({block:"nearest"});
  };
  async function api(url, body) {
    const opts = {cache:"no-store",headers:{"X-MedLit-UI-Token":tok}};
    if(body) {
      opts.method="POST";
      if(body instanceof FormData) opts.body = body;
      else {
        opts.headers["Content-Type"]="application/json";
        opts.body=JSON.stringify(body);
      }
    }
    const response = await fetch(url,opts);
    const result = await response.json().catch(()=>({}));
    if(!response.ok) throw new Error(typeof result.detail === "string" ? result.detail :
      "MedLit chưa xử lý được yêu cầu. Hãy tải lại trang và thử tiếp.");
    return result;
  }
  const errorText = e => e instanceof TypeError ? "Không kết nối được với MedLit. Hãy mở lại MedLit và tải lại trang." : e.message;
  async function action(fn) {
    if(busy) return;
    busy=true;
    alert("");
    $("start").disabled=true;
    $("history").disabled=true;
    content.inert=true;
    content.classList.add("busy");
    try { await fn(); }
    catch(e) { alert(errorText(e)); }
    finally {
      busy=false;
      $("start").disabled=false;
      $("history").disabled=false;
      content.inert=false;
      content.classList.remove("busy");
    }
  }
  function href(uid) { return "/?id="+encodeURIComponent(uid); }
  function list(rows) {
    $("history").replaceChildren(new Option("Câu hỏi đã lưu",""));
    for(const item of rows) $("history").add(new Option(item.title, item.workspace_uuid));
    $("history").disabled=!rows.length;
    $("recent").hidden=!rows.length;
    $("recent-list").innerHTML=rows.slice(0,4).map(w =>
      '<a href="'+href(w.workspace_uuid)+'"><span>'+esc(w.title)+'</span></a>').join("");
  }
  async function init() {
    $("question").value=sessionStorage.getItem(draftKey)||"";
    const data=await api("/api/workspaces");
    list(data.workspaces);
    projectsRoot=data.default_parent_dir;
    if(params.has("new")) return;
    const fallback = params.has("current") ? sessionStorage.getItem("medlit.path") : window.__MEDLIT_INITIAL_WORKSPACE__;
    const match = data.workspaces.find(w=>params.has("id") ? w.workspace_uuid===params.get("id") :
      fallback && w.path.toLowerCase()===fallback.toLowerCase());
    if(match) await open(match);
    else if(params.has("id")) alert("Không tìm thấy câu hỏi đã lưu. Bạn có thể chọn lại trong danh sách.");
  }
  async function open(item) {
    path=item.path;
    sessionStorage.setItem("medlit.path",path);
    history.replaceState(null,"",href(item.workspace_uuid));
    $("new").hidden=false;
    $("home").hidden=true;
    $("workspace").hidden=false;
    $("history").value="";
    $("title").textContent=item.title;
    heading.textContent="ĐANG MỞ CÂU HỎI";
    await refresh();
  }
  $("history").onchange=e=>{ if(e.target.value) location.assign(href(e.target.value)); };
  $("question").oninput=()=>sessionStorage.setItem(draftKey,$("question").value);
  $("ask").onsubmit=e=>{
    e.preventDefault();
    const question=$("question").value.trim();
    if(question.length<3) return alert("Hãy nhập câu hỏi ít nhất 3 ký tự.");
    action(async()=>{
      const name=question.toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g,"").replace(/đ/g,"d")
        .replace(/[^a-z0-9]+/g,"-").slice(0,49).replace(/^-+|-+$/g,"");
      const slug=(name||"nghien-cuu")+"-"+crypto.randomUUID().slice(0,8);
      const title=question.slice(0,290);
      if (!window.confirm("Tạo thư mục dự án tại " + projectsRoot + "/" + slug + " và bắt đầu tìm bài?")) return;
      const item=await api("/api/workspaces/create",{slug,title,research_question:question});
      sessionStorage.removeItem(draftKey);
      $("history").add(new Option(title,item.workspace_uuid),1);
      await open({...item,title});
      await start("discover");
    });
  };
  async function refresh(watch=true) {
    const seq=++request;
    const snapshot = await api("/api/ai/research?"+new URLSearchParams({path,version}));
    if(seq!==request) return;
    ws=snapshot;
    $("title").textContent=ws.question;
    const last = sessionStorage.getItem("medlit.job."+ws.workspace_uuid);
    if(watch && (ws.active || last)) { watchJob(ws.active || last); return; }
    render();
  }
  async function start(task,fulltext=false) {
    const data = await api("/api/ai/start",{task,workspace:ws.workspace,workspace_uuid:ws.workspace_uuid,
      revision_id:ws.revision_id,approve_draft:task==="draft",approve_fulltext:task==="draft" && fulltext});
    watchJob(data.job_id);
  }
  function watchJob(id) {
    if(active===id) return;
    active=id;
    sessionStorage.setItem("medlit.job."+ws.workspace_uuid,id);
    heading.textContent="ĐANG NGHIÊN CỨU";
    content.innerHTML='<div class="card"><h2 role="status" id="progress">Đang kết nối với Codex…</h2><progress aria-label="Tiến độ"></progress><div class="row"><span class="small">Bạn có thể rời trang. Hãy giữ MedLit chạy trên máy.</span><button id="stop">Dừng</button></div></div>';
    $("stop").onclick=async()=>{
      $("stop").disabled=true;
      try {await api("/api/ai/jobs/"+id+"/stop",{}); $("stop").textContent="Đang dừng…";}
      catch(e){alert(errorText(e));}
    };
    async function poll() {
      if(id!==active) return;
      try {
        const j=await api("/api/ai/jobs/"+id);
        if(j.status==="running") {
          heading.textContent=j.task==="draft"?"ĐANG VIẾT BÁO CÁO":"ĐANG NGHIÊN CỨU";
          $("progress").textContent=j.message+(j.total && !j.message.includes("/")?" · "+j.done+"/"+j.total:"");
          const bar=content.querySelector("progress");
          if(j.total) {bar.max=j.total;bar.value=j.done;}
          else bar.removeAttribute("value");
          setTimeout(poll,1500);
        } else {
          sessionStorage.removeItem("medlit.job."+ws.workspace_uuid);
          active="";
          version="";
          await refresh();
          if(j.status!=="completed") alert(j.message);
        }
      } catch(e) {
        active="";
        sessionStorage.removeItem("medlit.job."+ws.workspace_uuid);
        alert(errorText(e));
        content.innerHTML='<button onclick="location.reload()">Tải lại tiến độ</button>';
      }
    }
    poll();
  }
  function links(p) {
    const doi=/^10\.\d{4,9}\/\S+$/i.test(p.doi||"") ?
      '<a target="_blank" rel="noopener noreferrer" href="https://doi.org/'+esc(encodeURI(p.doi))+'">DOI '+esc(p.doi)+' ↗</a>':"";
    const pm=/^\d+$/.test(p.pmid||"")?'<a target="_blank" rel="noopener noreferrer" href="https://pubmed.ncbi.nlm.nih.gov/'+p.pmid+'/">PubMed ↗</a>':"";
    const search='<a target="_blank" rel="noopener noreferrer" href="https://scholar.google.com/scholar?q='+esc(encodeURIComponent(p.title))+'">Tìm theo tiêu đề ↗</a>';
    return '<div class="links">'+(doi+pm||search)+'</div>';
  }
  function paper(p) {
    const tag=full(p)?(p.download_status==="IMPORTED_MANUALLY"?"PDF của bạn":"Có toàn văn"):
      p.priority==="P1"?"Ưu tiên bổ sung":p.has_abstract?"Có tóm tắt":"Chỉ có tiêu đề";
    return '<div class="entry"><span class="tag">'+tag+'</span><strong>'+paperTitle(p.title)+'</strong>'
      +'<p class="small">'+esc([p.journal,p.year].filter(Boolean).join(" · "))+'</p>'
      +links(p)+(!full(p)&&p.priority_rationale?'<details><summary>Vì sao chọn bài này?</summary><p class="small">'+esc(p.priority_rationale)+'</p></details>':"")+'</div>';
  }
  function staged(s,i) {
    const available=s.suggested.map(id=>ws.papers.find(p=>p.paper_id===id && !full(p))).filter(Boolean);
    return '<div class="warning"><strong>'+esc(s.file)+'</strong><p>'+esc(s.reason)+'</p><blockquote>'+esc(s.snippet)
      +'</blockquote><select class="pick" aria-label="Ghép PDF với bài" id="target'+i+'"><option value="">Chọn bài tương ứng…</option>'
      +available.map(p=>'<option value="'+esc(p.paper_id)+'">'+paperTitle(p.title)+'</option>').join("")
      +'</select><div class="row"><button data-skip="'+i+'">Bỏ qua tệp</button><button data-attach="'+i+'">Xác nhận đúng bài</button></div></div>';
  }
  function fold(title,items,show=false) {
    return items.length?'<details '+(show?"open":"")+'><summary>'+esc(title)+' ('+items.length+')</summary>'+items.map(paper).join("")+'</details>':"";
  }
  function materials() {
    const missing=ws.papers.filter(p=>!full(p)), have=ws.papers.filter(full);
    const top=missing.filter(p=>["P1","P2"].includes(p.priority)).slice(0,5);
    const other=missing.filter(p=>!top.includes(p));
    const n=have.length;
    const canRead=n>0 && !ws.declined;
    const abstracts=ws.papers.filter(p=>p.has_abstract).length;
    const hasReport=!!ws.report;
    const stale=hasReport && ws.report.revision!==ws.revision_id;
    const consentText = canRead ? "Cho phép Codex đọc toàn văn "+n+" bài và các tóm tắt liên quan để sàng lọc và viết bản nháp."
      :"Cho phép Codex dùng "+abstracts+" tóm tắt để viết bản nháp.";
    return '<div id="materials" class="card"><h2>'+(missing.length?"Bổ sung PDF nếu bạn có":"Đã có toàn văn cho các bài phù hợp")+'</h2>'
      +'<p class="small">Đã tìm '+ws.total+' bài · '+ws.papers.length+' bài phù hợp để gửi AI · '+n+' có toàn văn</p>'
      +(ws.warning?'<div class="warning">Chưa kết nối được với '+esc(ws.warning)+'. Kết quả chỉ bao gồm các nguồn đã truy cập được.</div>':"")
      +(stale?'<div class="warning">Nguồn đã thay đổi. Hãy cập nhật bản nháp để dùng tài liệu mới.</div>':"")
      +(ws.declined?'<div class="warning">Chuyên đề này đã từ chối AI đọc toàn văn. Bản nháp chỉ dùng tóm tắt.</div>':"")
      +(missing.length?'<button id="drop"><svg aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" viewBox="0 0 24 24"><path d="M12 16V3m-5 5 5-5 5 5M4 14v5q0 2 2 2h12q2 0 2-2v-5"/></svg>Thả PDF vào đây hoặc chọn tệp<small>Nhiều bài cùng lúc · Tối đa 40 MB mỗi tệp</small></button><input id="files" hidden type="file" accept=".pdf,application/pdf" multiple>':"")
      +'<div id="upload-status" role="status"></div>'+ws.staged.map(staged).join("")
      +(missing.length?'<p class="small">Có thể viết ngay với tài liệu hiện có. Nếu muốn bổ sung, mở danh sách bên dưới để lấy bài qua DOI hoặc PubMed.</p>':"")
      +fold("Bài ưu tiên · Xem liên kết lấy PDF",top)
      +fold("Các bài khác còn thiếu toàn văn",other)
      +fold("Đã có toàn văn",have)
      +'<div class="approve"><label><input type="checkbox" id="consent"><span>'+consentText
      +' Chỉ gửi tài liệu bạn được phép chia sẻ.</span></label>'
      +'<button class="primary" disabled id="write">'+(hasReport?"Cập nhật báo cáo":"Tạo báo cáo nháp")+'</button>'
      +(ws.staged.length?'<p class="small">Hãy ghép hoặc bỏ qua PDF còn chờ trước khi tạo báo cáo.</p>':"")
      +(!canRead&&!abstracts?'<p class="small">Chưa có nội dung AI được phép đọc.</p>':"")
      +'</div></div>';
  }

  function report() {
    const r=ws.report;
    const nfull=new Set(r.citations.filter(c=>c.sha256).map(c=>c.paper_id)).size;
    const nabs=new Set(r.citations.filter(c=>!c.sha256).map(c=>c.paper_id)).size;
    const versions=ws.versions.map((item,i)=>'<option value="'+esc(item.version)+'" '+(item.version===r.version?"selected":"")+'>Bản '+(ws.versions.length-i)+' · '+esc(date(item.created))+'</option>').join("");
    return '<div class="card"><div class="row controls"><select id="versions" aria-label="Phiên bản báo cáo">'+versions+'</select><div class="row">'+(r.word_file?'<a href="/api/report-word?'+esc(new URLSearchParams({path,version:r.version}).toString())+'">Tải Word · Zotero</a>':'')+'<button id="print">In / Lưu PDF</button><button id="save">Tải văn bản</button></div></div>'
      +'<article id="article"><h2>Bản nháp AI · Chưa duyệt</h2><p class="small">'+esc(date(r.created))+' · Trích dẫn từ '+nfull+' toàn văn và '+nabs+' tóm tắt · '+r.missing+' bài thiếu toàn văn khi viết</p>'
      +(r.revision!==ws.revision_id?'<p class="warning">Bản này dùng bộ tài liệu trước khi thay đổi.</p>':"")
      +(r.warning?'<p class="warning">Chưa truy cập được '+esc(r.warning)+'.</p>':"")
      +r.sections.map(section=>'<h2>'+esc(section.heading)+'</h2>'+section.points.map(p=>'<p>'+esc(p.text)+' '+p.sources.map(i=>'<a href="#cite-'+i+'">['+i+']</a>').join(" ")
        +(p.sources.every(i=>!r.citations[i-1].sha256)?' <span class="tag">Chỉ từ tóm tắt</span>':"")+'</p>').join("")).join("")
      +'<h2>Nguồn và trích đoạn</h2><p class="small">MedLit đã tìm thấy các trích đoạn sau trong tài liệu. Hãy đối chiếu cách diễn giải, số liệu và bối cảnh trước khi dùng. Đây là tìm kiếm giới hạn, chưa phải tổng quan hệ thống.</p>'
      +(r.dropped?'<p class="small">Đã ẩn '+r.dropped+' ý không đối chiếu được nguồn hoặc số liệu.</p>':"")
      +r.citations.map((c,i)=>'<div id="cite-'+(i+1)+'" class="entry"><strong>['+(i+1)+'] '+paperTitle(c.title)+'</strong><p class="small">'+esc([c.journal,c.year].filter(Boolean).join(" · "))+'</p><span class="tag">'+esc(c.locator)+'</span><blockquote>'+esc(c.excerpt)+'</blockquote>'+links(c)+'</div>').join("")
      +(r.uncited.length?'<details><summary>'+r.uncited.length+' bài phù hợp chưa được dẫn trong bản này</summary><ul>'+r.uncited.map(t=>'<li>'+paperTitle(t)+'</li>').join("")+'</ul></details>':"")
      +'</article></div>';
  }
  function bindReport() {
    $("versions").onchange=e=>action(async()=>{version=e.target.value;await refresh();});
    $("print").onclick=()=>window.print();
    $("save").onclick=()=>{
      const txt=ws.report.question+"\n\n"+$("article").innerText+"\n\n"+
        ws.report.citations.map((c,i)=>"["+(i+1)+"] "+[c.doi?"https://doi.org/"+c.doi:"",c.pmid?"https://pubmed.ncbi.nlm.nih.gov/"+c.pmid+"/":""].filter(Boolean).join(" ")).join("\n");
      const link=document.createElement("a");
      link.download="MedLit-"+ws.report.version+".txt";
      link.href=URL.createObjectURL(new Blob(["\uFEFF"+txt],{type:"text/plain;charset=utf-8"}));
      link.click();
      setTimeout(()=>URL.revokeObjectURL(link.href),2000);
    };
  }
  function receive(files) {
    if(!files.length || busy) return;
    const body = new FormData();
    body.append("workspace",path);
    body.append("quick","true");
    for(const f of files) body.append("files",f);
    action(async()=>{
      $("upload-status").textContent="Đang kiểm tra DOI, tiêu đề và nội dung PDF…";
      const res=await api("/api/workspace/upload-pdfs",body);
      await refresh();
      const output=$("upload-status");
      if(output) output.innerHTML=res.attached.map(item=>'<div class="success">Đã ghép '+esc(item.file)+' với '+paperTitle(item.title)+'</div>').join("")
        +res.rejected.map(item=>'<div class="warning">'+esc(item.file)+' · '+esc(item.reason)+'</div>').join("");
    });
  }
  function confirmPDF(index,attach) {
    const id=$("target"+index).value;
    if(attach&&!id) return alert("Hãy chọn đúng bài tương ứng với PDF.");
    action(async()=>{
      await api("/api/workspace/confirm-staged-pdf",{workspace:path,staged_id:ws.staged[index].staged_id,
        action:attach?"attach_primary":"discard",paper_id:id});
      await refresh();
    });
  }
  function bindMaterials() {
    const zone=$("drop");
    if(zone) {
      const fileInput=$("files");
      zone.onclick=()=>fileInput.click();
      fileInput.onchange=()=>receive(fileInput.files);
      zone.ondragover=e=>{e.preventDefault();zone.classList.add("drag");};
      zone.ondragleave=()=>zone.classList.remove("drag");
      zone.ondrop=e=>{e.preventDefault();zone.classList.remove("drag");receive(e.dataTransfer.files);};
    }
    document.querySelectorAll("[data-skip]").forEach(b=>b.onclick=()=>confirmPDF(b.dataset.skip,false));
    document.querySelectorAll("[data-attach]").forEach(b=>b.onclick=()=>confirmPDF(b.dataset.attach,true));
    const allow=ws.papers.some(full) && !ws.declined;
    $("consent").onchange=()=>{
      $("write").disabled=!$("consent").checked || !!ws.staged.length || !(allow || ws.papers.some(p=>p.has_abstract));
    };
    $("write").onclick=()=>action(async()=>{if($("consent").checked) await start("draft",allow);});
  }
  function render() {
    const early=["DRAFT","PROTOCOL_READY","SEARCHING","TITLE_ABSTRACT_SCREENING","DOWNLOADING"].includes(ws.state);
    const review=["AWAITING_FULLTEXT_SCREENING_CONSENT","AWAITING_USER_REVIEW","FULLTEXT_SCREENING"].includes(ws.state);
    heading.textContent=ws.report?"BÁO CÁO Y VĂN":early?"CÂU HỎI ĐÃ LƯU":"TÀI LIỆU NGHIÊN CỨU";
    let body="";
    if(early) body='<div class="card"><h2>'+(ws.total?"Đã tìm thấy "+ws.total+" bài":"Tìm tài liệu cho câu hỏi này")+'</h2><p class="small">MedLit sẽ tìm bài, đọc tóm tắt và kiểm tra bản toàn văn có thể truy cập.</p><br><button class="primary" id="resume">'+(ws.state==="DRAFT"?"Bắt đầu nghiên cứu":"Tiếp tục nghiên cứu")+'</button></div>';
    else if(review && ws.papers.length) body=materials();
    else body='<div class="card">Chưa có nguồn phù hợp để tạo bản nháp. <a href="/advanced">Xem thư viện nâng cao</a></div>';
    const stale=ws.report && ws.report.revision!==ws.revision_id;
    if(ws.report) {
      const fold=review && ws.papers.length && !stale && !ws.staged.length;
      body=fold ? '<details><summary>Bổ sung PDF hoặc cập nhật báo cáo</summary>'+body+'</details>'+report() : body+report();
    }
    content.innerHTML=body;
    if($("resume")) $("resume").onclick=()=>action(()=>start("discover"));
    if($("consent")) bindMaterials();
    if(ws.report) bindReport();
  }
  window.addEventListener("dragover",e=>e.preventDefault());
  window.addEventListener("drop",e=>e.preventDefault());
  init().catch(e=>alert(errorText(e)));
})();
