/* 小米 OCR 本地客户端 —— 前端（零依赖、零外部请求） */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  // 列不是写死的：服务端按单据自己的标签给出 state.columns = [{name, tag}]
  let COLUMNS = [{ name: "图片", tag: "text" }];
  const SPECIAL = { "图片": "file" };
  const AMOUNT_HINT = /金额|合计|总额|费用|补助|支付|单价|税额|余额/;

  function columnTag(name) {
    const hit = COLUMNS.find((c) => c.name === name);
    if (hit) return hit.tag;
    return AMOUNT_HINT.test(name || "") ? "amount" : "text";
  }
  const isAmount = (key) => key && columnTag(key) === "amount";
  const isCenter = (key) => ["name", "date", "no"].includes(columnTag(key)) || key === "__index";

  const state = {
    files: [],        // {name,size,path,status,error,row,seconds,regions}
    rows: [],         // 票据行
    mode: "voucher",
    running: false,
    polling: null,
    signature: "",
    modelReady: false,
    renderedTables: false,
    header: [],       // 用户自定义表头
    mapping: [],      // [{header,key,score}]
    selected: -1,     // 当前预览的文件下标
    selectedRow: -1,  // 表格里选中的行
    selectedKey: "",  // 选中的列（字段）
    forceFull: false, // 用户手动要求看整图
    zoom: 1.6,        // 局部放大倍数（看清小字）
    cropArea: null,   // 当前裁剪区域
    cropCell: null,   // 当前高亮的格子
    stopping: false,  // 已请求停止，等服务端收尾
  };

  /* ---------------------------------------------------------------- 工具 */

  const fmtMoney = (v) => {
    if (v === "" || v === null || v === undefined) return "";
    const n = Number(String(v).replace(/,/g, ""));
    if (!isFinite(n)) return String(v);
    return n.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };
  const num = (v) => {
    const n = Number(String(v ?? "").replace(/,/g, ""));
    return isFinite(n) ? n : null;
  };
  const humanSize = (n) => (!n ? "" : n > 1048576 ? (n / 1048576).toFixed(1) + " MB"
    : n > 1024 ? Math.round(n / 1024) + " KB" : n + " B");
  const today = () => {
    const d = new Date();
    const p = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}`;
  };

  function toast(msg) {
    $("hint").hidden = false;
    $("hint").textContent = msg;
  }

  /* ---------------------------------------------------------------- 模型状态 */

  async function refreshStatus() {
    try {
      const res = await fetch("/api/status");
      const data = await res.json();
      const chip = $("modelChip");
      const btn = $("startModelBtn");
      state.modelReady = !!(data.ollama && data.ollama.ready);
      if (state.modelReady) {
        chip.className = "chip chip-ok";
        chip.textContent = "本地模型已就绪";
        btn.hidden = true;
      } else {
        chip.className = "chip chip-err";
        chip.textContent = "本地模型未启动";
        btn.hidden = false;
      }
      if (data.job && data.job.files && data.job.files.length) {
        state.running = !!data.job.running;
        applyJob(data.job);
      }
      updateRunBtn();
    } catch (err) {
      const chip = $("modelChip");
      chip.className = "chip chip-err";
      chip.textContent = "无法连接本地服务";
    }
  }

  $("startModelBtn").addEventListener("click", async () => {
    const btn = $("startModelBtn");
    btn.disabled = true;
    btn.textContent = "正在启动…";
    try {
      const res = await fetch("/api/startup", { method: "POST" });
      const data = await res.json();
      if (!data.result.ok) toast("启动失败：" + data.result.detail);
    } catch (err) {
      toast("启动失败：" + err);
    }
    btn.disabled = false;
    btn.textContent = "启动本地模型";
    refreshStatus();
  });

  /* ---------------------------------------------------------------- 文件 */

  function renderFiles() {
    const list = $("fileList");
    list.innerHTML = "";
    $("fileCount").textContent = state.files.length;
    for (const [index, file] of state.files.entries()) {
      const li = document.createElement("li");
      const dot = document.createElement("span");
      dot.className = "fstate st-" + file.status;
      dot.textContent = {
        pending: "待识别", uploading: "上传中", running: "识别中",
        done: "完成", error: "失败", empty: "无数据",
      }[file.status] || file.status;
      const name = document.createElement("span");
      name.className = "fname";
      name.textContent = file.name;
      name.title = file.name + (file.error ? "\n" + file.error : "");
      const size = document.createElement("span");
      size.className = "fsize";
      size.textContent = file.status === "done" && file.seconds
        ? `${file.seconds}s` : humanSize(file.size);
      const rm = document.createElement("button");
      rm.className = "rm";
      rm.textContent = "×";
      rm.title = "移除";
      rm.addEventListener("click", () => {
        if (state.running) return;
        state.files.splice(index, 1);
        state.rows = state.rows.filter((r) => state.files.some((f) => f.name === r.file));
        renderFiles();
        renderTable();
        updateRunBtn();
      });
      li.append(dot, name, size, rm);
      li.classList.toggle("active", index === state.selected);
      li.addEventListener("click", (e) => {
        if (e.target === rm) return;
        showPreview(index);
      });
      list.appendChild(li);
    }
    updateRunBtn();
  }

  async function addFiles(fileList) {
    const accepted = [];
    for (const f of fileList) {
      const ok = /\.(jpe?g|png|webp|bmp|tiff?|pdf)$/i.test(f.name);
      if (!ok) continue;
      if (state.files.some((x) => x.name === f.name)) continue;
      accepted.push(f);
    }
    for (const f of accepted) {
      const entry = { name: f.name, size: f.size, status: "uploading", path: "", error: "" };
      state.files.push(entry);
      renderFiles();
      try {
        const res = await fetch("/api/upload", {
          method: "POST",
          headers: { "X-File-Name": encodeURIComponent(f.name) },
          body: f,
        });
        const data = await res.json();
        if (!data.ok) throw new Error(data.detail || "上传失败");
        entry.path = data.path;
        entry.status = "pending";
      } catch (err) {
        entry.status = "error";
        entry.error = String(err);
      }
      renderFiles();
    }
    if (accepted.length) {
      $("hint").hidden = false;
      $("hint").textContent = `已加入 ${accepted.length} 个文件，点「开始识别」。`;
    }
  }

  function bindUpload() {
    const dz = $("dropzone");
    const input = $("fileInput");
    dz.addEventListener("click", (e) => {
      if (e.target.tagName === "A") return;
      input.click();
    });
    $("pickFiles").addEventListener("click", (e) => { e.preventDefault(); input.click(); });
    $("pickDir").addEventListener("click", (e) => { e.preventDefault(); $("dirInput").click(); });
    input.addEventListener("change", () => { addFiles(input.files); input.value = ""; });
    $("dirInput").addEventListener("change", () => {
      addFiles($("dirInput").files);
      $("dirInput").value = "";
    });
    ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => {
      e.preventDefault();
      dz.classList.add("over");
    }));
    ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => {
      e.preventDefault();
      dz.classList.remove("over");
    }));
    dz.addEventListener("drop", (e) => {
      if (e.dataTransfer && e.dataTransfer.files) addFiles(e.dataTransfer.files);
    });
  }

  /* ---------------------------------------------------------------- 识别 */

  function updateRunBtn() {
    const ready = state.files.some((f) => f.path && f.status !== "running");
    $("runBtn").classList.toggle("stop", !!state.running);
    $("runBtn").classList.toggle("btn-stop", !!state.running);
    $("runBtn").disabled = !state.running && !ready;
    $("runBtn").textContent = state.running ? (state.stopping ? "正在停止…" : "停止识别") : "开始识别";
  }

  async function stopJob() {
    if (state.stopping) return;
    state.stopping = true;
    updateRunBtn();
    try {
      const res = await fetch("/api/stop", { method: "POST" });
      const data = await res.json();
      if (!data.ok) toast(data.detail || "停止失败");
    } catch (err) {
      toast("停止失败：" + err);
    }
  }

  async function startJob() {
    const paths = state.files.filter((f) => f.path).map((f) => f.path);
    if (!paths.length) return;
    if (!state.modelReady) {
      toast("本地模型还没启动，请先点右上角「启动本地模型」。");
      return;
    }
    state.mode = document.querySelector('input[name="mode"]:checked').value;
    state.stopping = false;
    state.rows = [];
    state.signature = "";
    state.renderedTables = false;
    $("grid").innerHTML = "";
    $("rawTables").innerHTML = "";
    $("tableWrap").hidden = true;
    $("rawWrap").hidden = true;
    $("hint").hidden = false;
    $("hint").textContent = "正在加载版面模型（首次约需十几秒）…";
    $("progressWrap").hidden = false;
    setProgress(0, "准备中…");

    const res = await fetch("/api/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ files: paths, mode: state.mode }),
    });
    const data = await res.json();
    if (!data.ok) {
      toast("无法开始：" + (data.detail || res.status));
      $("progressWrap").hidden = true;
      return;
    }
    state.running = true;
    updateRunBtn();
    poll();
  }

  function setProgress(done, text) {
    const total = state.files.length || 1;
    const pct = Math.round((done / total) * 100);
    $("progressBar").style.width = pct + "%";
    $("progressPct").textContent = pct + "%";
    $("progressText").textContent = text;
  }

  function poll() {
    clearTimeout(state.polling);
    fetch("/api/state").then((r) => r.json()).then((job) => {
      applyJob(job);
      if (job.running) {
        state.polling = setTimeout(poll, 800);
      } else {
        state.running = false;
        updateRunBtn();
        finishJob(job);
      }
    }).catch(() => {
      state.polling = setTimeout(poll, 1500);
    });
  }

  function applyJob(job) {
    if (!job || !job.files) return;
    let done = 0;
    for (const file of job.files) {
      const local = state.files.find((f) => f.name === file.name);
      if (!local) continue;
      local.status = file.status;
      local.error = file.error || "";
      if (file.row) local.row = file.row;
      if (file.regions) local.regions = file.regions;
      if (file.grid) local.grid = file.grid;
      if (file.seconds) local.seconds = file.seconds;
      if (file.status !== "pending" && file.status !== "running") done += 1;
    }
    state.running = !!job.running;
    if (!job.running) state.stopping = false;
    if (job.columns && job.columns.length) COLUMNS = job.columns;
    renderFiles();
    if (job.mode === "voucher" && job.running) {
      state.rows = state.files.filter((f) => f.row).map((f) => f.row);
      renderTable();
    }
    setProgress(done, job.message || (job.running ? "识别中…" : "已完成"));
    updateRunBtn();
  }

  function finishJob(job) {
    if (!job || !job.files) return;
    if (job.mode === "voucher") {
      if (job.columns && job.columns.length) COLUMNS = job.columns;
      // 刷新页面后把服务端记着的表头/映射还原（别把用户设的表头丢掉）
      if (job.header && job.header.length && !state.header.length) {
        state.header = job.header;
        state.mapping = job.mapping || [];
        $("headerInput").value = job.header.join("\n");
        renderHeaderMap();
        $("headerClear").hidden = false;
      }
      state.rows = state.files.filter((f) => f.row).map((f) => f.row);
      state.signature = "";
      renderTable();
      $("addRowBtn").hidden = state.rows.length === 0;
      const bad = state.rows.filter((r) => r._check === "mismatch").length;
      if (state.rows.length) {
        $("hint").hidden = true;
      }
      updateCheckSummary();
      if (bad) toast(`有 ${bad} 行金额勾稽不平，已在表中标黄，请核对原始单据。`);
      // 默认停在第 1 行，右边直接显示这张票的凭证表格，省得用户找不到预览
      if (state.rows.length && (state.selectedRow < 0 || state.selectedRow >= state.rows.length)) {
        selectRow(0);
      }
    } else {
      renderRawTables();
    }
    $("exportBtn").disabled = false;
    $("exportCsvBtn").disabled = job.mode !== "voucher";
    $("progressWrap").hidden = false;
  }

  /* ---------------------------------------------------------------- 原图预览 */

  function showPreview(index, fromRow) {
    const file = state.files[index];
    if (!file) return;
    if (!fromRow) { state.selectedRow = -1; state.selectedKey = ""; }
    const sameFile = state.selected === index;
    if (!sameFile) state.zoom = 1.6;
    state.selected = index;
    renderFiles();
    markSelectedRow();
    $("preview").hidden = false;
    $("previewName").textContent = file.name + (file.seconds ? ` · ${file.seconds}s` : "");
    if (!sameFile) $("previewImg").src = `/api/image?i=${index}&t=${Date.now()}`;

    const regions = file.regions || [];
    const tableBox = focusBBox(regions);
    const cell = fromRow ? cellRectFor(file, state.selectedKey) : null;
    const mark = cell || (fromRow ? tableBox : null);   // 要高亮的区域：优先格子，其次整张表
    const area = tableBox || (cell ? padBox(cell) : null);
    const crop = !!area && !state.forceFull;

    state.cropArea = area;
    state.cropCell = cell;
    $("preview").classList.toggle("crop-mode", crop);
    drawBoxes(regions, mark);
    updateBadge();
    if (crop) {
      renderCrop(index, area, cell, state.zoom);
      $("previewCrop").hidden = false;
      $("previewCanvas").hidden = true;
      $("previewTip").textContent = cell
        ? `${state.zoom > 1 ? `${state.zoom}x · ` : ""}已框出字段所在格子（点图片继续放大，点「整图」看区域框）`
        : "局部放大，点图片可继续放大，点「整图」查看区域框";
    } else {
      $("previewCrop").hidden = true;
      $("previewCanvas").hidden = false;
    }
    $("viewToggle").hidden = !area;
    $("viewToggle").textContent = state.forceFull ? "局部放大" : "整图";
  }

  const padBox = (b) => {
    const dx = (b[2] - b[0]) * 0.06;
    const dy = (b[3] - b[1]) * 0.35;
    return [Math.max(0, b[0] - dx), Math.max(0, b[1] - dy), Math.min(1000, b[2] + dx), Math.min(1000, b[3] + dy)];
  };

  // 字段落在表格的第几行第几列 → 换算成图片上的格子坐标（0–1000）
  function cellRectFor(file, key) {
    const grid = file && file.grid;
    const row = state.rows[state.selectedRow];
    const pos = row && row._pos && key ? row._pos[key] : null;
    if (!grid || !pos) return null;
    const [ri, ci] = pos;
    const ys = grid.ys || [];
    const xs = grid.xs || [];
    if (!(ri + 1 < ys.length) || !(ci + 1 < xs.length)) return null;
    return [xs[ci], ys[ri], xs[ci + 1], ys[ri + 1]];
  }

  // 把凭证表格裁出来单独画；有格子坐标时顺便把那个格子框红
  function renderCrop(index, area, cell, zoom) {
    const canvas = $("previewCrop");
    const [ax1, ay1, ax2, ay2] = area;
    const img = new Image();
    img.onload = () => {
      const sx = img.naturalWidth * ax1 / 1000;
      const sy = img.naturalHeight * ay1 / 1000;
      const sw = Math.max(1, img.naturalWidth * (ax2 - ax1) / 1000);
      const sh = Math.max(1, img.naturalHeight * (ay2 - ay1) / 1000);
      const wide = Math.max(260, ($("previewStage").clientWidth - 16) * (zoom || 1));
      const high = wide * sh / sw;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      canvas.width = Math.round(wide * dpr);
      canvas.height = Math.round(high * dpr);
      canvas.style.width = wide + "px";
      canvas.style.height = high + "px";
      const ctx = canvas.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(img, sx, sy, sw, sh, 0, 0, wide, high);

      if (cell) {
        const fx = (cell[0] - ax1) / (ax2 - ax1);
        const fy = (cell[1] - ay1) / (ay2 - ay1);
        const fw = (cell[2] - cell[0]) / (ax2 - ax1);
        const fh = (cell[3] - cell[1]) / (ay2 - ay1);
        const x = fx * wide, y = fy * high, w = fw * wide, h = fh * high;
        ctx.fillStyle = "rgba(225, 29, 72, .16)";
        ctx.fillRect(x, y, w, h);
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = "#e11d48";
        ctx.strokeRect(x + 1.25, y + 1.25, Math.max(2, w - 2.5), Math.max(2, h - 2.5));
      }
      // 放大后把框住的格子滚到视野中间
      if (zoom > 1 && cell) {
        const stage = $("previewStage");
        const fx = ((cell[0] + cell[2]) / 2 - ax1) / (ax2 - ax1);
        const fy = ((cell[1] + cell[3]) / 2 - ay1) / (ay2 - ay1);
        stage.scrollLeft = Math.max(0, fx * wide - stage.clientWidth / 2);
        stage.scrollTop = Math.max(0, fy * high - stage.clientHeight / 2);
      }
    };
    img.src = `/api/image?i=${index}`;
  }

  // 表格里选中一行 / 一个格子 → 右边预览跟着走
  function selectRow(rowIndex, key) {
    state.selectedRow = rowIndex;
    if (key !== undefined) state.selectedKey = key || "";
    markSelectedRow();
    const row = state.rows[rowIndex];
    if (!row) { updateBadge(); return; }
    const fileIndex = state.files.findIndex((f) => f.name === row.file);
    if (fileIndex >= 0) {
      showPreview(fileIndex, true);
    } else {
      updateBadge();
    }
  }

  function markSelectedRow() {
    const body = $("grid").querySelector("tbody");
    if (!body) return;
    for (const tr of body.querySelectorAll("tr")) {
      tr.classList.toggle("sel", Number(tr.dataset.idx) === state.selectedRow);
    }
  }

  function updateBadge() {
    const badge = $("previewBadge");
    const row = state.rows[state.selectedRow];
    if (!row) { badge.hidden = true; badge.textContent = ""; return; }
    const col = activeCols().find((c) => c.key && c.key === state.selectedKey);
    const raw = col ? (col.key === "file" ? row.file : row[col.key]) : "";
    const value = col ? (isAmount(col.key) ? fmtMoney(raw) : (raw ?? "")) : "";
    const file = state.files[state.selected];
    const cell = cellRectFor(file, col ? col.key : "");
    badge.hidden = false;
    if (col) {
      badge.innerHTML = `第 ${state.selectedRow + 1} 行 · <b>${esc(col.label)}</b>：<span class="v">${esc(value || "（空）")}</span>`
        + (cell ? " <span class=\"hintmini\">已框出</span>" : "");
    } else {
      badge.innerHTML = `第 ${state.selectedRow + 1} 行 · <b>${esc(row["姓名"] || row.file || "")}</b> 的单据，点任意单元格定位字段`;
    }
  }

  const areaOf = (b) => Math.max(0, b[2] - b[0]) * Math.max(0, b[3] - b[1]);

  function focusBBox(regions) {
    // 凭证正文在右边那张表；多张表时取最靠右的（左侧是查询结果列表）
    const tables = regions.filter((r) => r.bucket === "table" && Array.isArray(r.bbox));
    if (!tables.length) return null;
    const best = tables.slice().sort(
      (a, b) => (b.bbox[0] - a.bbox[0]) || (areaOf(b.bbox) - areaOf(a.bbox)),
    )[0];
    return best.bbox;
  }

  function drawBoxes(regions, mark) {
    const holder = $("previewBoxes");
    holder.innerHTML = "";
    const show = $("showBoxes").checked;
    const nameOf = (b) => (b === "table" ? "表格" : b === "text" ? "文字" : "区域");
    for (const r of show ? regions : []) {
      const [x1, y1, x2, y2] = r.bbox || [];
      if ([x1, y1, x2, y2].some((v) => !isFinite(v))) continue;
      const box = document.createElement("div");
      box.className = "box " + (r.bucket === "table" ? "table" : r.bucket === "text" ? "text" : "other");
      box.style.left = x1 / 10 + "%";
      box.style.top = y1 / 10 + "%";
      box.style.width = (x2 - x1) / 10 + "%";
      box.style.height = (y2 - y1) / 10 + "%";
      box.title = `${nameOf(r.bucket)} ${r.label || ""}`;
      holder.appendChild(box);
    }
    const focus = show ? mark : null;
    holder.classList.toggle("has-focus", !!focus);
    if (focus) {
      const [x1, y1, x2, y2] = focus;
      const spot = document.createElement("div");
      spot.className = "spot";
      spot.style.left = x1 / 10 + "%";
      spot.style.top = y1 / 10 + "%";
      spot.style.width = Math.max(0.8, (x2 - x1) / 10) + "%";
      spot.style.height = Math.max(0.8, (y2 - y1) / 10) + "%";
      const tag = document.createElement("span");
      tag.className = "spot-tag";
      tag.textContent = `第 ${state.selectedRow + 1} 行`;
      spot.appendChild(tag);
      holder.appendChild(spot);
    }
    if (!regions.length) {
      $("previewTip").textContent = "没拿到区域坐标";
    } else if (!show) {
      $("previewTip").textContent = `${regions.length} 个区域（已隐藏，勾选「区域」可显示）`;
    } else if (focus && state.cropCell) {
      $("previewTip").textContent = `${state.zoom > 1 ? `${state.zoom}x · ` : ""}已框出字段所在格子`;
    } else if (focus) {
      $("previewTip").textContent = "已高亮第 " + (state.selectedRow + 1) + " 行所在表格（点表格里的格子可精确定位）";
    } else {
      $("previewTip").textContent = `${regions.length} 个区域`;
    }
  }

  $("showBoxes").addEventListener("change", () => {
    if (!state.files[state.selected]) return;
    // 局部放大模式下没有区域框可开关——点它就切回整图，让点击一定有反馈
    if (state.cropArea && !state.forceFull) state.forceFull = true;
    showPreview(state.selected, state.selectedRow >= 0);
  });

  $("viewToggle").addEventListener("click", () => {
    state.forceFull = !state.forceFull;
    if (state.files[state.selected]) showPreview(state.selected, state.selectedRow >= 0);
  });

  const ZOOM_STEPS = [1.6, 2.4, 3.2, 1];
  $("previewCrop").addEventListener("click", () => {
    if (!state.cropArea) return;
    const i = ZOOM_STEPS.indexOf(state.zoom);
    state.zoom = ZOOM_STEPS[(i + 1) % ZOOM_STEPS.length];
    renderCrop(state.selected, state.cropArea, state.cropCell, state.zoom);
    if (state.zoom === 1) { $("previewStage").scrollLeft = 0; $("previewStage").scrollTop = 0; }
    $("previewTip").textContent = state.zoom > 1
      ? `${state.zoom}x · 已框出字段所在格子`
      : `${(state.files[state.selected]?.regions || []).length} 个区域`;
  });

  $("previewCanvas").addEventListener("click", () => {
    $("previewCanvas").classList.toggle("zoom");
  });

  $("previewClose").addEventListener("click", () => {
    $("preview").hidden = true;
    state.selected = -1;
    state.selectedRow = -1;
    state.selectedKey = "";
    markSelectedRow();
    renderFiles();
  });

  /* ---------------------------------------------------------------- 表头 */

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  function activeCols() {
    if (state.header.length && state.mapping.length === state.header.length) {
      return state.mapping.map((m) => ({ key: m.key || "", label: m.header, mapped: !!m.key }));
    }
    return COLUMNS.map((c) => ({ key: SPECIAL[c.name] || c.name, label: c.name, mapped: true }));
  }

  function applyHeader(payload) {
    state.header = payload.header || [];
    state.mapping = payload.mapping || [];
    state.signature = "";
    renderHeaderMap();
    renderTable();
    $("headerClear").hidden = !state.header.length;
  }

  function renderHeaderMap() {
    const wrap = $("headerMap");
    wrap.innerHTML = "";
    if (!state.header.length) { wrap.hidden = true; return; }
    wrap.hidden = false;
    for (const m of state.mapping) {
      const chip = document.createElement("span");
      chip.className = "hchip" + (m.key ? "" : " miss");
      const label = m.key === "__index"
        ? "行号（自动编号）"
        : m.key === "file" ? "图片" : (m.key || "未匹配");
      chip.innerHTML = `<b>${esc(m.header)}</b> → ${esc(label || "未匹配")}`;
      chip.title = m.key ? "已对应到识别字段" : "这列没有对应字段，导出后手工填写";
      wrap.appendChild(chip);
    }
  }

  async function postHeader(headers) {
    const res = await fetch("/api/header", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ headers }),
    });
    const data = await res.json();
    if (!data.ok) { toast(data.detail || "表头解析失败"); return; }
    applyHeader(data);
    const miss = (data.mapping || []).filter((m) => !m.key).length;
    toast(miss ? `已套用表头，有 ${miss} 列没有对应字段（导出后手工填）。` : "已套用表头，各列都匹配上了。");
  }

  $("headerApply").addEventListener("click", () => {
    const raw = $("headerInput").value || "";
    const headers = raw.split(/[\n,，、;；\t|]+/).map((s) => s.trim()).filter(Boolean);
    if (!headers.length) { toast("先在输入框里写上表头，或者用「读取表格」选一个文件。"); return; }
    postHeader(headers);
  });

  $("headerClear").addEventListener("click", () => {
    $("headerInput").value = "";
    applyHeader({ header: [], mapping: [] });
    fetch("/api/header", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ headers: [] }),
    });
  });

  $("headerFile").addEventListener("change", async (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (!file) return;
    try {
      const res = await fetch("/api/headerfile", {
        method: "POST",
        headers: { "X-File-Name": encodeURIComponent(file.name) },
        body: file,
      });
      const data = await res.json();
      if (!data.ok) { toast(data.detail || "没读到表头"); return; }
      $("headerInput").value = data.header.join("\n");
      applyHeader(data);
      toast(`从 ${file.name} 读到 ${data.header.length} 列表头。`);
    } catch (err) {
      toast("读取表头失败：" + err);
    }
  });

  /* ---------------------------------------------------------------- 表格 */

  function renderTable() {
    if (state.mode !== "voucher" || !state.rows.length) {
      $("tableWrap").hidden = true;
      return;
    }
    const cols = activeCols();
    const signature = state.rows.map((r) => r.file + "|" + (r._order || []).join(",")).join(";")
      + "#" + cols.map((c) => c.label).join("|");
    if (signature === state.signature) {
      updateCheckSummary();
      return;
    }
    state.signature = signature;

    const table = $("grid");
    table.innerHTML = "";
    const thead = document.createElement("thead");
    const htr = document.createElement("tr");
    for (const col of cols) {
      const th = document.createElement("th");
      th.textContent = col.label;
      if (!col.mapped) { th.classList.add("th-miss"); th.title = "没有对应的识别字段，导出后手工填写"; }
      htr.appendChild(th);
    }
    const thRaw = document.createElement("th");
    thRaw.textContent = "原文";
    htr.appendChild(thRaw);
    thead.appendChild(htr);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");
    for (const [rowIndex, row] of state.rows.entries()) {
      const tr = document.createElement("tr");
      tr.dataset.idx = String(rowIndex);
      tr.addEventListener("click", () => selectRow(rowIndex));
      for (const col of cols) {
        const td = document.createElement("td");
        const key = col.key;
        if (key === "__index") {
          td.className = "num idx-col";
          td.textContent = String(rowIndex + 1);
          tr.appendChild(td);
          continue;
        }
        if (isAmount(key)) td.className = "num";
        if (!key) {
          td.className = "num empty-col";
          td.textContent = "";
        } else if (key === "file") {
          td.className = "file-cell";
          td.textContent = row.file || "";
          td.title = row.file || "";
        } else {
          td.textContent = isAmount(key) ? fmtMoney(row[key]) : (row[key] ?? "");
          td.dataset.key = key;
          if (isCenter(key)) td.style.textAlign = "center";
          if (!isAmount(key) && (row[key] || "").length > 16) {
            td.style.maxWidth = "260px";
            td.style.whiteSpace = "normal";
          }
        }
        if (key) {
          td.contentEditable = "true";
          td.dataset.row = String(rowIndex);
          td.addEventListener("focus", () => selectRow(rowIndex, key));
          td.addEventListener("input", () => {
            row[key] = td.textContent.trim();
            if (key === "费用总额" || key === "基金支付合计") {
              const total = num(row["费用总额"]), fund = num(row["基金支付合计"]);
              if (total !== null && fund !== null) {
                row["个人自付"] = (total - fund).toFixed(2);
                const cell2 = tr.querySelector('[data-key="个人自付"]');
                if (cell2) cell2.textContent = fmtMoney(row["个人自付"]);
              }
            }
            recomputeCheck(row, tr);
            updateCheckSummary();
          });
          td.addEventListener("blur", () => {
            if (isAmount(key)) {
              const v = num(row[key]);
              if (v !== null) {
                row[key] = v.toFixed(2);
                td.textContent = fmtMoney(v);
              }
            }
          });
        }
        tr.appendChild(td);
      }
      const tdRaw = document.createElement("td");
      const btn = document.createElement("button");
      btn.className = "raw-btn";
      btn.textContent = "查看";
      btn.addEventListener("click", () => showRaw(row.file));
      tdRaw.appendChild(btn);
      tr.appendChild(tdRaw);
      tbody.appendChild(tr);
      recomputeCheck(row, tr);
    }
    table.appendChild(tbody);

    const tfoot = document.createElement("tfoot");
    tfoot.appendChild(buildTotalRow(state.rows, cols));
    table.appendChild(tfoot);

    $("tableWrap").hidden = false;
    $("hint").hidden = true;
    markSelectedRow();
    updateCheckSummary();
  }

  function recomputeCheck(row, tr) {
    const reasons = [];
    const warn = (key, ok, why) => {
      const cell = tr.querySelector(`[data-key="${key}"]`);
      if (!cell) return;
      cell.classList.toggle("warn", !ok);
      cell.title = ok ? "" : why;
    };

    // 1) 医保类：统筹 + 公务员 + 大额 + 账户 = 基金支付合计
    const fundKeys = ["统筹支付", "公务员补助", "大额支付", "账户支付"];
    const parts = fundKeys.map((k) => num(row[k]));
    const fund = num(row["基金支付合计"]);
    let ok = true;
    if (parts.every((p) => p !== null) && fund !== null) {
      const sum = parts.reduce((a, b) => a + b, 0);
      ok = Math.abs(sum - fund) <= 0.02;
      if (!ok) reasons.push("分项合计 ≠ 基金支付合计");
      warn("基金支付合计", ok, `四项合计 ${sum.toFixed(2)} ≠ 基金支付合计 ${fund.toFixed(2)}`);
    }

    // 2) 发票类：价税合计 = 金额 + 税额
    const amount = num(row["金额"]);
    const tax = num(row["税额"]);
    const gross = num(row["价税合计"]);
    if (amount !== null && tax !== null && gross !== null) {
      const ok2 = Math.abs(amount + tax - gross) <= 0.02;
      if (!ok2) reasons.push("价税合计 ≠ 金额 + 税额");
      warn("价税合计", ok2, `金额 ${amount.toFixed(2)} + 税额 ${tax.toFixed(2)} ≠ 价税合计 ${gross.toFixed(2)}`);
    }

    row._check = reasons.length ? "mismatch" : "ok";
    row._note = reasons.join("；");
  }

  function buildTotalRow(rows, cols) {
    const columns = cols || activeCols();
    const tr = document.createElement("tr");
    columns.forEach((col, index) => {
      const td = document.createElement("td");
      if (index === 0) {
        td.textContent = `合计（${rows.length} 笔）`;
      } else if (isAmount(col.key)) {
        td.className = "num";
        const sum = rows.reduce((acc, r) => acc + (num(r[col.key]) || 0), 0);
        td.textContent = fmtMoney(sum);
      }
      tr.appendChild(td);
    });
    tr.appendChild(document.createElement("td"));  // 对应“原文”列
    return tr;
  }

  function updateCheckSummary() {
    const rows = state.rows;
    const el = $("checkSummary");
    if (!rows.length) { el.textContent = ""; return; }
    // 按“金额类列”自动汇总，只显示金额不为 0 的前三列
    const sums = activeCols()
      .filter((c) => isAmount(c.key))
      .map((c) => [c.label, rows.reduce((a, r) => a + (num(r[c.key]) || 0), 0)])
      .filter(([, v]) => Math.abs(v) > 0.001)
      .slice(0, 3)
      .map(([label, v]) => `${label} ${fmtMoney(v)} 元`);
    const bad = rows.filter((r) => r._check === "mismatch").length;
    const check = bad
      ? `<span class="bad">${bad} 行金额对不上（已标黄，请核对）</span>`
      : `<span class="ok">勾稽全部通过</span>`;
    el.innerHTML = `${rows.length} 行${sums.length ? " · " + sums.join(" · ") : ""} · ${check}`;
  }

  /* ---------------------------------------------------------------- 通用模式预览 */

  async function renderRawTables() {
    if (state.mode !== "tables" || state.renderedTables) return;
    state.renderedTables = true;
    const wrap = $("rawTables");
    wrap.innerHTML = "";
    for (const [index, file] of state.files.entries()) {
      if (file.status !== "done") continue;
      try {
        const res = await fetch(`/api/text?i=${index}`);
        const data = await res.json();
        const block = document.createElement("div");
        const title = document.createElement("h4");
        title.textContent = data.name || file.name;
        block.appendChild(title);
        if (!data.markdown) {
          block.append("（无文本）");
        } else {
          const holder = document.createElement("div");
          holder.innerHTML = data.markdown;
          // 只保留表格，其余文字丢弃
          const tables = holder.querySelectorAll("table");
          if (tables.length) {
            tables.forEach((t) => block.appendChild(t));
          } else {
            const pre = document.createElement("pre");
            pre.textContent = data.markdown;
            block.appendChild(pre);
          }
        }
        wrap.appendChild(block);
      } catch (err) {
        /* 忽略单文件预览失败 */
      }
    }
    $("rawWrap").hidden = false;
    $("hint").hidden = true;
  }

  async function showRaw(name) {
    const index = state.files.findIndex((f) => f.name === name);
    $("modalTitle").textContent = "识别原文 · " + name;
    $("modalBody").textContent = "加载中…";
    $("modal").hidden = false;
    if (index < 0) { $("modalBody").textContent = "找不到该文件"; return; }
    try {
      const res = await fetch(`/api/text?i=${index}`);
      const data = await res.json();
      $("modalBody").textContent = data.markdown || "（无文本）";
    } catch (err) {
      $("modalBody").textContent = "读取失败：" + err;
    }
  }

  $("modalClose").addEventListener("click", () => { $("modal").hidden = true; });
  $("modal").addEventListener("click", (e) => {
    if (e.target === $("modal")) $("modal").hidden = true;
  });

  /* ---------------------------------------------------------------- 导出 */

  async function exportExcel() {
    const btn = $("exportBtn");
    btn.disabled = true;
    const original = btn.textContent;
    btn.textContent = "生成中…";
    try {
      const payload = state.mode === "voucher"
        ? { mode: "voucher", rows: state.rows, title: "单据汇总_" + today() }
        : { mode: "tables", title: "识别表格_" + today() };
      payload.with_crops = !!($("withCrops") && $("withCrops").checked);
      const res = await fetch("/api/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.detail || "导出失败");
      }
      const blob = await res.blob();
      const disposition = res.headers.get("Content-Disposition") || "";
      const match = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
      const filename = match ? decodeURIComponent(match[1]) : "导出.xlsx";
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      toast("已导出：" + filename);
    } catch (err) {
      toast(String(err.message || err));
    }
    btn.disabled = false;
    btn.textContent = original;
  }

  function exportCsv() {
    if (state.mode !== "voucher" || !state.rows.length) return;
    const cols = activeCols();
    const quote = (v) => {
      const s = String(v ?? "");
      return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
    };
    const lines = [cols.map((c) => quote(c.label)).join(",")];
    for (const [rowIndex, row] of state.rows.entries()) {
      lines.push(cols.map((c) => {
        if (!c.key) return "";
        if (c.key === "__index") return quote(rowIndex + 1);
        const v = row[c.key];
        return quote(isAmount(c.key) ? (num(v) ?? "") : v);
      }).join(","));
    }
    const blob = new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `单据汇总_${today()}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  /* ---------------------------------------------------------------- 绑定 */

  $("runBtn").addEventListener("click", () => (state.running ? stopJob() : startJob()));
  $("exportBtn").addEventListener("click", exportExcel);
  $("exportCsvBtn").addEventListener("click", exportCsv);
  $("clearBtn").addEventListener("click", async () => {
    if (state.running) return;
    state.files = [];
    state.rows = [];
    state.signature = "";
    state.renderedTables = false;
    $("grid").innerHTML = "";
    $("rawTables").innerHTML = "";
    $("tableWrap").hidden = true;
    $("rawWrap").hidden = true;
    $("hint").hidden = false;
    $("hint").textContent = "尚无结果。左侧加入图片后点「开始识别」。";
    $("progressWrap").hidden = true;
    $("exportBtn").disabled = true;
    $("exportCsvBtn").disabled = true;
    $("checkSummary").textContent = "";
    renderFiles();
    await fetch("/api/clear", { method: "POST" });
  });
  $("addRowBtn").addEventListener("click", () => {
    const names = COLUMNS.filter((c) => c.name !== "图片").map((c) => c.name);
    const blank = { file: "手工新增", _order: names.slice(), _tags: {}, _pos: {} };
    for (const name of names) blank[name] = "";
    state.rows.push(blank);
    state.signature = "";
    renderTable();
  });

  document.querySelectorAll('input[name="mode"]').forEach((el) => {
    el.addEventListener("change", () => {
      state.mode = document.querySelector('input[name="mode"]:checked').value;
      $("addRowBtn").hidden = state.mode !== "voucher";
      if (state.mode === "tables" && state.rows.length) {
        $("exportCsvBtn").disabled = true;
      }
    });
  });

  bindUpload();
  refreshStatus();
  setInterval(refreshStatus, 15000);

  // 刷新页面后把服务端还记得的结果接回来，不然一刷新就像丢了
  fetch("/api/state").then((r) => r.json()).then((job) => {
    if (!job || !job.files || !job.files.length) return;
    state.files = job.files.map((f) => ({
      name: f.name, status: f.status, error: f.error || "", row: f.row,
      tables: f.tables, seconds: f.seconds, regions: f.regions || [], grid: f.grid || null, size: f.size,
    }));
    state.mode = job.mode || "voucher";
    const radio = document.querySelector(`input[name="mode"][value="${state.mode}"]`);
    if (radio) radio.checked = true;
    renderFiles();
    if (!job.running) {
      finishJob(job);
      $("hint").hidden = true;
    } else {
      state.running = true;
      poll();
    }
  }).catch(() => {});

  window.addEventListener("beforeunload", (e) => {
    if (state.running) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
})();
